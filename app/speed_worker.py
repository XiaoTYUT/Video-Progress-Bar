# -*- coding: utf-8 -*-
"""后台批量倍速转换线程: 串行处理视频队列, 通过信号回报进度。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QThread, Signal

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
                 keep_original: bool = True, parent=None) -> None:
        super().__init__(parent)
        self._tasks = tasks            # [(源文件, 输出文件)]
        self._speed, self._fps, self._encoder = speed, fps, encoder
        self._keep = keep_original
        self._cancelled = False

    def cancel(self) -> None:
        """请求取消; 当前文件转换循环下一进度点生效。"""
        self._cancelled = True

    def run(self) -> None:
        outputs: list[str] = []
        failed = 0
        n = len(self._tasks)
        for i, (src, dst) in enumerate(self._tasks):
            if self._cancelled:
                break
            self.fileState.emit(i, "转换中")
            self.log.emit(f"[{i + 1}/{n}] {src.name}")

            def on_pct(pct: int, i: int = i) -> None:
                self.fileProgress.emit(i, pct)
                self.overall.emit(int((i + pct / 100) / n * 100))

            try:
                engine = video_speed.convert_video(
                    src, dst, speed=self._speed, fps=self._fps,
                    encoder=self._encoder,
                    progress_cb=on_pct, cancel_cb=lambda: self._cancelled)
                self.log.emit(f"  引擎: {engine}")
            except Exception as exc:
                msg = str(exc)
                try:
                    if dst.exists():
                        dst.unlink()     # 清掉半成品文件
                except OSError:
                    pass
                if "已取消" in msg:
                    self.fileState.emit(i, "已取消")
                    break
                failed += 1
                self.fileState.emit(i, "失败")
                self.log.emit(f"转换失败: {src.name}: {msg}")
                continue

            outputs.append(str(dst))
            self.fileState.emit(i, "完成")
            self.fileProgress.emit(i, 100)
            if not self._keep:
                try:
                    src.unlink()
                    self.log.emit(f"已删除原视频: {src.name}")
                except OSError as exc:
                    self.log.emit(f"删除原视频失败: {src.name}: {exc}")

        if self._cancelled:
            self.done.emit(False, "已取消", outputs)
        elif failed:
            self.done.emit(False, f"批量转换结束, {failed}/{n} 个失败", outputs)
        else:
            self.overall.emit(100)
            self.done.emit(True, f"全部完成 ({n} 个)", outputs)
