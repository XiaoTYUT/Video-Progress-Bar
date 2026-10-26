# -*- coding: utf-8 -*-
"""后台批量超分线程: 串行处理视频队列, 通过信号回报进度。"""

from __future__ import annotations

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
                 scale: int = 2, keep_original: bool = True,
                 parent=None) -> None:
        super().__init__(parent)
        self._tasks = tasks            # [(源文件, 输出文件)]
        self._scale = scale
        self._keep = keep_original
        self._cancelled = False

    def cancel(self) -> None:
        """请求取消; 当前文件超分流程下一进度点生效。"""
        self._cancelled = True

    def run(self) -> None:
        outputs: list[str] = []
        failed = 0
        n = len(self._tasks)
        for i, (src, dst) in enumerate(self._tasks):
            if self._cancelled:
                break
            self.fileState.emit(i, "超分中")
            self.log.emit(f"[{i + 1}/{n}] {src.name}")

            def on_pct(pct: int, i: int = i) -> None:
                self.fileProgress.emit(i, pct)
                self.overall.emit(int((i + pct / 100) / n * 100))

            try:
                video_upscale.upscale_video(
                    src, dst, scale=self._scale,
                    progress_cb=on_pct, cancel_cb=lambda: self._cancelled)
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
                self.log.emit(f"超分失败: {src.name}: {msg}")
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
            self.done.emit(False, f"批量超分结束, {failed}/{n} 个失败", outputs)
        else:
            self.overall.emit(100)
            self.done.emit(True, f"全部完成 ({n} 个)", outputs)
