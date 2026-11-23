# -*- coding: utf-8 -*-
"""后台批量倍速转换线程: 并行处理视频队列, 通过信号回报进度。

GPU NVENC 路径默认并行 3 路, 但会按素材分辨率自动封顶 (4K→2 路, 2.7K→3 路),
避免 6G 显存被打满导致 GPU 零吞吐卡死。CPU libx264 路径 batch_size=1。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, Future
from pathlib import Path

from PySide6.QtCore import QThread, Signal

import ffmpeg_job
import video_speed


class SpeedWorker(QThread):
    """在独立线程中批量转换, 避免阻塞 GUI。

    信号:
        log(str):                 日志行
        fileState(int, str):      行号, 状态文本(等待/转换中/完成/失败/已取消)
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
                 speed: float = 2.0, fps: int = 60, encoder: str = "auto",
                 batch_size: int = 1, keep_original: bool = True,
                 parent=None) -> None:
        super().__init__(parent)
        self._tasks = tasks            # [(源文件, 输出文件)]
        self._speed, self._fps, self._encoder = speed, fps, encoder
        self._batch = max(1, min(batch_size, len(tasks)))
        self._n = len(tasks)
        self._keep = keep_original
        self._cancelled = False

    def cancel(self) -> None:
        """请求取消; 所有正在跑的转换在下一进度点检查 cancel_cb 后终止。"""
        self._cancelled = True

    def _apply_parallel_caps(self, batch: int) -> int:
        """按素材分辨率和空闲显存双重封顶并行路数。

        4K 素材单路显存占用约为 2.7K 的 2 倍, 4 路并发会把 6G 显存吃满
        (实测 5649/6144 MiB), 此时 GPU 占用 100% 但零吞吐, ffmpeg 卡死。
        先按分辨率封顶 (4K→2, 2.7K→3), 再按 nvidia-smi 的实时空闲显存封顶,
        避免剪映/浏览器等已占显存时仍按老路数并发。
        """
        if batch <= 1:
            return 1
        max_px = 0
        for src, _ in self._tasks:
            w, h = video_speed.probe_size(src)
            max_px = max(max_px, w * h)
        if max_px >= 7_000_000:      # 4K (3840×2160 ≈ 8.3Mpx)
            cap, tag = 2, "4K"
        elif max_px >= 3_400_000:    # 2.7K / 1440p
            cap, tag = 3, "2.7K"
        else:
            cap, tag = batch, ""
        if batch > cap:
            self.log.emit(f"素材为 {tag}, 显存受限, 并行路数 {batch} → {cap}")
            batch = cap
        if batch <= 1:
            return batch
        per_stream = 1800 if max_px >= 7_000_000 else (1000 if max_px >= 3_400_000 else 600)
        batch, note = ffmpeg_job.vram_limited_batch(batch, per_stream)
        if note:
            self.log.emit(note + ", 已下调避免显存打满卡死")
        return batch

    def _emit_overall(self) -> None:
        """整体进度 = 各文件当前进度的均值, 单调不减。"""
        n = len(self._pcts)
        if n:
            self.overall.emit(sum(self._pcts) // n)

    def _run_one(self, i: int, src: Path, dst: Path) -> tuple[int, str]:
        """单个文件转换, 进度回调带行号方便外层发信号。"""
        last_pct = [-1]

        # 真正拿到线程才开始, 避免排队任务在日志里看起来同时在跑
        self.fileState.emit(i, "转换中")
        self.log.emit(f"[{i + 1}/{self._n}] 开始  {src.name}")

        def on_pct(pct: int) -> None:
            if pct != last_pct[0]:
                last_pct[0] = pct
                self._pcts[i] = pct
                self.fileProgress.emit(i, pct)
                self._emit_overall()

        engine = video_speed.convert_video(
            src, dst, speed=self._speed, fps=self._fps,
            encoder=self._encoder,
            progress_cb=on_pct, cancel_cb=lambda: self._cancelled)
        return i, engine

    def run(self) -> None:
        outputs: list[str] = []
        failed = 0
        n = len(self._tasks)
        self._pcts = [0] * n          # 各文件当前进度, 供整体进度取均值

        self._batch = self._apply_parallel_caps(self._batch)

        # 所有文件先标记 "等待" / 初始化进度, 让 GUI 一次渲染好
        for i, (src, _) in enumerate(self._tasks):
            self.fileState.emit(i, "等待")
            self.fileProgress.emit(i, 0)
            self.log.emit(f"[{i + 1}/{n}] 排队  {src.name}")
        self.overall.emit(0)

        # 并行 dispatch —— 每个 ffmpeg 是独立子进程, 多线程派发无 IO 瓶颈
        with ThreadPoolExecutor(max_workers=self._batch) as ex:
            future_to_idx: dict[Future, int] = {}
            for i, (src, dst) in enumerate(self._tasks):
                if self._cancelled:
                    break
                fut = ex.submit(self._run_one, i, src, dst)
                future_to_idx[fut] = i

            # 收集结果 —— 每个 Future 完成时立即处理, 不阻塞其它并行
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
                    self.log.emit(f"转换失败: {src.name}: {msg}")
                    continue

                outputs.append(str(dst))
                self.fileState.emit(i, "完成")
                self._pcts[i] = 100
                self.fileProgress.emit(i, 100)
                self._emit_overall()
                self.log.emit(f"[{i + 1}/{n}] 完成  {src.name}  引擎: {engine}")
                if not self._keep:
                    try:
                        src.unlink()
                        self.log.emit(f"  已删除原视频")
                    except OSError as exc:
                        self.log.emit(f"  删除原视频失败: {exc}")

        # 等所有子进程都退出 (cancel 路径下 ThreadPoolExecutor 会取消未启动任务)
        if self._cancelled:
            self.done.emit(False, "已取消", outputs)
        elif failed:
            self.done.emit(False, f"批量转换结束, {failed}/{n} 个失败", outputs)
        else:
            self.overall.emit(100)
            self.done.emit(True, f"全部完成 ({n} 个)", outputs)


def suggest_batch_size(encoder: str, ffmpeg: str = video_speed.DEFAULT_FFMPEG) -> int:
    """根据编码器选择并行度。

    RTX 3060 有 3 个 NVENC 单元 + 6G 显存: 3 路时吞吐最高, 4 路 OOM 风险大,
    所以默认 3 路。CPU libx264 单路 24 核已近 5x 实时, 并行收益低。
    """
    engine = encoder
    if encoder == "auto":
        engine = "nvenc" if video_speed.supports_nvenc(ffmpeg) else "cpu"
    return 3 if engine == "nvenc" else 1
