# -*- coding: utf-8 -*-
"""后台批量插帧线程: 并行处理视频队列, 通过信号回报进度。

RIFE AI 引擎 (Vulkan GPU) 显存大户, 默认并行 2 路 (6G 显存安全值);
minterpolate 纯 CPU 滤镜, 默认并行 3 路。两路都让 GPU 尽量不闲着。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, Future
from pathlib import Path

from PySide6.QtCore import QThread, Signal

import video_interp


class InterpWorker(QThread):
    """在独立线程中批量插帧, 避免阻塞 GUI。

    信号:
        log(str):                 日志行
        fileState(int, str):      行号, 状态文本(等待/插帧中/完成/失败/已取消)
        fileProgress(int, int):   行号, 0-100
        overall(int):             整体 0-100
        done(bool, str, list):    全部成功标志, 消息, 输出文件路径列表
    """

    log = Signal(str)
    fileState = Signal(int, str)
    fileProgress = Signal(int, int)
    overall = Signal(int)
    done = Signal(bool, str, list)

    def __init__(self, tasks: list[tuple[Path, Path]], *,
                 target_fps: float = 60, engine: str = "auto",
                 start: float | None = None, end: float | None = None,
                 batch_size: int = 1, keep_original: bool = True,
                 parent=None) -> None:
        super().__init__(parent)
        self._tasks = tasks            # [(源文件, 输出文件)]
        self._fps, self._engine = target_fps, engine
        self._start, self._end = start, end
        self._batch = max(1, min(batch_size, len(tasks)))
        self._keep = keep_original
        self._cancelled = False

    def cancel(self) -> None:
        """请求取消; 所有正在跑的插帧在下一进度点检查 cancel_cb 后终止。"""
        self._cancelled = True

    def _run_one(self, i: int, src: Path, dst: Path) -> tuple[int, str]:
        last_pct = [-1]

        def on_pct(pct: int) -> None:
            if pct != last_pct[0]:
                last_pct[0] = pct
                self.fileProgress.emit(i, pct)

        engine = video_interp.interpolate_video(
            src, dst, target_fps=self._fps, engine=self._engine,
            start=self._start, end=self._end,
            progress_cb=on_pct, cancel_cb=lambda: self._cancelled)
        return i, engine

    def run(self) -> None:
        outputs: list[str] = []
        failed = 0
        n = len(self._tasks)

        for i, (src, _) in enumerate(self._tasks):
            self.fileState.emit(i, "等待")
            self.fileProgress.emit(i, 0)
            self.log.emit(f"[{i + 1}/{n}] 排队  {src.name}")

        with ThreadPoolExecutor(max_workers=self._batch) as ex:
            future_to_idx: dict[Future, int] = {}
            for i, (src, dst) in enumerate(self._tasks):
                if self._cancelled:
                    break
                self.fileState.emit(i, "插帧中")
                self.log.emit(f"[{i + 1}/{n}] 开始  {src.name}")
                fut = ex.submit(self._run_one, i, src, dst)
                future_to_idx[fut] = i

            for fut in future_to_idx:
                if self._cancelled:
                    break
                i = future_to_idx[fut]
                src, dst = self._tasks[i]
                try:
                    _, engine = fut.result()
                except Exception as exc:
                    msg = str(exc)
                    try:
                        if dst.exists():
                            dst.unlink()
                    except OSError:
                        pass
                    if "已取消" in msg or self._cancelled:
                        self.fileState.emit(i, "已取消")
                        break
                    failed += 1
                    self.fileState.emit(i, "失败")
                    self.log.emit(f"插帧失败: {src.name}: {msg}")
                    continue

                outputs.append(str(dst))
                self.fileState.emit(i, "完成")
                self.fileProgress.emit(i, 100)
                self.log.emit(f"[{i + 1}/{n}] 完成  {src.name}  引擎: {engine}")
                if not self._keep:
                    try:
                        src.unlink()
                        self.log.emit(f"  已删除原视频")
                    except OSError as exc:
                        self.log.emit(f"  删除原视频失败: {exc}")

        if self._cancelled:
            self.done.emit(False, "已取消", outputs)
        elif failed:
            self.done.emit(False, f"批量插帧结束, {failed}/{n} 个失败", outputs)
        else:
            self.overall.emit(100)
            self.done.emit(True, f"全部完成 ({n} 个)", outputs)


def suggest_batch_size(engine: str) -> int:
    """RIFE (GPU 大户) 默认 2 路, minterpolate (CPU) 默认 3 路, auto 按可用情况选。"""
    actual = engine
    if engine == "auto":
        actual = "rife" if video_interp.find_rife_exe() else "minterpolate"
    return 2 if actual == "rife" else 3
