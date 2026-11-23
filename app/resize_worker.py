# -*- coding: utf-8 -*-
"""后台批量分辨率缩小线程: 并行处理视频队列, 通过信号回报进度。

分辨率缩小是 ffmpeg 轻量操作 —— NVENC 编码 + scale 滤镜, GPU 压力比倍速/超分小得多,
RTX 3060 6G 显存下并行 4 路也不容易 OOM (下采样后像素少了好几倍)。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, Future
from pathlib import Path

from PySide6.QtCore import QThread, Signal

import ffmpeg_job
import video_resize


class ResizeWorker(QThread):
    """在独立线程中批量分辨率缩小, 避免阻塞 GUI。

    信号:
        log(str):                 日志行
        fileState(int, str):      行号, 状态文本(等待/缩小中/完成/失败/已取消)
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
                 preset: str = "1080p",
                 custom_w: int = 0, custom_h: int = 0,
                 encoder: str = "auto",
                 batch_size: int = 1, keep_original: bool = True,
                 parent=None) -> None:
        super().__init__(parent)
        self._tasks = tasks
        self._preset = preset
        self._custom_w = custom_w
        self._custom_h = custom_h
        self._encoder = encoder
        self._batch = max(1, min(batch_size, len(tasks)))
        self._n = len(tasks)
        self._keep = keep_original
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def _apply_parallel_caps(self, batch: int) -> int:
        """按素材分辨率 + 实时空闲显存封顶并行路数, 避免显存打满导致卡死。"""
        if batch <= 1:
            return 1
        max_px = 0
        for src, _ in self._tasks:
            _, _, _, w, h = video_resize.probe_video(src)
            max_px = max(max_px, w * h)
        per_stream = 1200 if max_px >= 7_000_000 else 700
        batch, note = ffmpeg_job.vram_limited_batch(batch, per_stream)
        if note:
            self.log.emit(note + ", 已下调避免显存打满卡死")
        return batch

    def _run_one(self, i: int, src: Path, dst: Path) -> tuple[int, str]:
        last_pct = [-1]

        # 真正拿到线程才开始, 避免排队任务在日志里看起来同时在跑
        self.fileState.emit(i, "缩小中")
        self.log.emit(f"[{i + 1}/{self._n}] 开始  {src.name}")

        def on_pct(pct: int) -> None:
            if pct != last_pct[0]:
                last_pct[0] = pct
                self.fileProgress.emit(i, pct)

        engine = video_resize.resize_video(
            src, dst, preset=self._preset,
            custom_w=self._custom_w, custom_h=self._custom_h,
            encoder=self._encoder,
            progress_cb=on_pct, cancel_cb=lambda: self._cancelled)
        return i, engine

    def run(self) -> None:
        outputs: list[str] = []
        failed = 0
        n = len(self._tasks)

        self._batch = self._apply_parallel_caps(self._batch)

        for i, (src, _) in enumerate(self._tasks):
            self.fileState.emit(i, "等待")
            self.fileProgress.emit(i, 0)
            self.log.emit(f"[{i + 1}/{n}] 排队  {src.name}")

        with ThreadPoolExecutor(max_workers=self._batch) as ex:
            future_to_idx: dict[Future, int] = {}
            for i, (src, dst) in enumerate(self._tasks):
                if self._cancelled:
                    break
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
                    self.log.emit(f"缩小失败: {src.name}: {msg}")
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
            self.done.emit(False, f"批量缩小结束, {failed}/{n} 个失败", outputs)
        else:
            self.overall.emit(100)
            self.done.emit(True, f"全部完成 ({n} 个)", outputs)


def suggest_batch_size(encoder: str) -> int:
    """分辨率缩小比倍速轻 —— NVENC 编码 + scale, 显存压力小, 可 4 路并行。"""
    engine = encoder
    if encoder == "auto":
        engine = "nvenc" if video_resize.supports_nvenc() else "cpu"
    return 4 if engine == "nvenc" else 1
