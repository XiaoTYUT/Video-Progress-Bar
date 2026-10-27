# -*- coding: utf-8 -*-
"""后台批量超分线程: 并行处理视频队列, 通过信号回报进度。

Real-ESRGAN ncnn-vulkan (Vulkan GPU 加速), 显存大户, 默认并行 2 路
(6G 显存安全值)。多路并行让 GPU 尽量不闲着。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, Future
from pathlib import Path

from PySide6.QtCore import QThread, Signal

import video_upscale


class UpscaleWorker(QThread):
    """在独立线程中批量 AI 放大, 避免阻塞 GUI。

    信号:
        log(str):                 日志行
        fileState(int, str):      行号, 状态文本(等待/超分中/完成/失败/已取消)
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
                 scale: int = 2, batch_size: int = 1,
                 start: float | None = None, end: float | None = None,
                 gpu_slices: int = 0,
                 keep_original: bool = True, parent=None) -> None:
        super().__init__(parent)
        self._tasks = tasks            # [(源文件, 输出文件)]
        self._scale = scale
        self._batch = max(1, min(batch_size, len(tasks)))
        self._start, self._end = start, end
        self._slices = gpu_slices
        self._keep = keep_original
        self._cancelled = False

    def cancel(self) -> None:
        """请求取消; 所有正在跑的超分在下一进度点检查 cancel_cb 后终止。"""
        self._cancelled = True

    def _run_one(self, i: int, src: Path, dst: Path) -> int:
        last_pct = [-1]

        def on_pct(pct: int) -> None:
            if pct != last_pct[0]:
                last_pct[0] = pct
                self.fileProgress.emit(i, pct)

        video_upscale.upscale_video(
            src, dst, scale=self._scale,
            start=self._start, end=self._end, gpu_slices=self._slices,
            progress_cb=on_pct, cancel_cb=lambda: self._cancelled)
        return i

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
                self.fileState.emit(i, "超分中")
                self.log.emit(f"[{i + 1}/{n}] 开始  {src.name}")
                fut = ex.submit(self._run_one, i, src, dst)
                future_to_idx[fut] = i

            for fut in future_to_idx:
                if self._cancelled:
                    break
                i = future_to_idx[fut]
                src, dst = self._tasks[i]
                try:
                    fut.result()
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
                    self.log.emit(f"超分失败: {src.name}: {msg}")
                    continue

                outputs.append(str(dst))
                self.fileState.emit(i, "完成")
                self.fileProgress.emit(i, 100)
                self.log.emit(f"[{i + 1}/{n}] 完成  {src.name}")
                if not self._keep:
                    try:
                        src.unlink()
                        self.log.emit(f"  已删除原视频")
                    except OSError as exc:
                        self.log.emit(f"  删除原视频失败: {exc}")

        if self._cancelled:
            self.done.emit(False, "已取消", outputs)
        elif failed:
            self.done.emit(False, f"批量超分结束, {failed}/{n} 个失败", outputs)
        else:
            self.overall.emit(100)
            self.done.emit(True, f"全部完成 ({n} 个)", outputs)


def suggest_batch_size() -> int:
    """Real-ESRGAN ncnn-vulkan 显存大户, RTX 3060 6G 安全并行 2 路。"""
    return 2
