# -*- coding: utf-8 -*-
"""QML <-> video_bar 桥接层。

QML 侧通过上下文属性 `bridge` 调用本对象的 Slot / 接收 Signal。
渲染任务委托给 RenderWorker(QThread)。
"""

from __future__ import annotations

import sys
import tempfile
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import video_bar  # noqa: E402
import video_interp  # noqa: E402
import video_resize  # noqa: E402
import video_speed  # noqa: E402
import video_upscale  # noqa: E402
from interp_worker import InterpWorker, suggest_batch_size as interp_batch  # noqa: E402
from render_worker import RenderWorker  # noqa: E402
from resize_worker import ResizeWorker, suggest_batch_size as resize_batch  # noqa: E402
from speed_worker import SpeedWorker, suggest_batch_size  # noqa: E402
from upscale_worker import UpscaleWorker, suggest_batch_size as upscale_batch  # noqa: E402

EXAMPLE_SEGMENTS = ROOT / "examples" / "segments.txt"
DEFAULT_MASCOT = ROOT / "donkey_hiker_16-57.gif"


def _to_local(path_or_url: str) -> str:
    """QML 传过来的可能是 file:/// URL 或普通路径, 统一转成本地路径。"""
    if path_or_url.startswith("file:"):
        return QUrl(path_or_url).toLocalFile()
    return path_or_url


def _parse_time_range(opts: dict) -> tuple[float | None, float | None]:
    """从 opts 解析 start/end(秒); 空/非法按 None (从头/到尾)。返回 (start, end)。"""
    def _num(key: str) -> float | None:
        raw = str(opts.get(key, "") or "").strip()
        if not raw:
            return None
        # 支持 "90" / "1:30" / "00:01:30" 三种写法
        try:
            if ":" in raw:
                parts = [float(p) for p in raw.split(":")]
                sec = 0.0
                for p in parts:
                    sec = sec * 60 + p
                return sec
            return float(raw)
        except ValueError:
            return None
    return _num("start"), _num("end")


class Bridge(QObject):
    """暴露给 QML 的单一入口对象。"""

    fileLoaded = Signal(str, str)              # path, text
    fileSaved = Signal(str)                    # path
    segmentsParsed = Signal(list, float)       # [{start,end,label}], 总时长
    parseFailed = Signal(str)                  # 错误消息
    previewReady = Signal(str)                 # 预览图 file url
    previewFailed = Signal(str)
    renderProgress = Signal(int)               # 0-100
    renderLog = Signal(str)                    # 日志行
    renderFinished = Signal(bool, str, list)   # ok, 消息, 输出文件列表
    speedLog = Signal(str)                     # 倍速转换日志行
    speedFileState = Signal(int, str)          # 行号, 状态
    speedFileProgress = Signal(int, int)       # 行号, 0-100
    speedOverall = Signal(int)                 # 整体 0-100
    speedFinished = Signal(bool, str, list)    # ok, 消息, 输出文件列表
    interpLog = Signal(str)                    # 插帧日志行
    interpFileState = Signal(int, str)         # 行号, 状态
    interpFileProgress = Signal(int, int)      # 行号, 0-100
    interpOverall = Signal(int)                # 整体 0-100
    interpFinished = Signal(bool, str, list)   # ok, 消息, 输出文件列表
    upscaleLog = Signal(str)                   # 超分日志行
    upscaleFileState = Signal(int, str)        # 行号, 状态
    upscaleFileProgress = Signal(int, int)     # 行号, 0-100
    upscaleOverall = Signal(int)               # 整体 0-100
    upscaleFinished = Signal(bool, str, list)  # ok, 消息, 输出文件列表
    resizeLog = Signal(str)                    # 分辨率缩小日志行
    resizeFileState = Signal(int, str)         # 行号, 状态
    resizeFileProgress = Signal(int, int)      # 行号, 0-100
    resizeOverall = Signal(int)                # 整体 0-100
    resizeFinished = Signal(bool, str, list)   # ok, 消息, 输出文件列表

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._worker: RenderWorker | None = None
        self._speed_worker: SpeedWorker | None = None
        self._interp_worker: InterpWorker | None = None
        self._upscale_worker: UpscaleWorker | None = None
        self._resize_worker: ResizeWorker | None = None
        self._current_file: Path | None = None

    # ------------------------------------------------------------------
    # 小工具
    # ------------------------------------------------------------------
    @Slot(str, result=str)
    def urlToPath(self, url: str) -> str:
        return QUrl(url).toLocalFile()

    @Slot(str, result=str)
    def dirOf(self, path: str) -> str:
        return str(Path(path).parent)

    @Slot(result=str)
    def defaultMascot(self) -> str:
        return str(DEFAULT_MASCOT) if DEFAULT_MASCOT.exists() else ""

    @Slot(str)
    def openFolder(self, path: str) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    # ------------------------------------------------------------------
    # 时间段文件读写
    # ------------------------------------------------------------------
    @Slot()
    def loadExample(self) -> None:
        if EXAMPLE_SEGMENTS.exists():
            self._load_path(EXAMPLE_SEGMENTS)

    @Slot(str)
    def loadFile(self, path_or_url: str) -> None:
        self._load_path(Path(_to_local(path_or_url)))

    def _load_path(self, path: Path) -> None:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            self.parseFailed.emit(f"读取失败: {exc}")
            return
        self._current_file = path
        self.fileLoaded.emit(str(path), text)

    @Slot(str, str)
    def saveFile(self, path_or_url: str, text: str) -> None:
        path = Path(_to_local(path_or_url))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError as exc:
            self.parseFailed.emit(f"保存失败: {exc}")
            return
        self._current_file = path
        self.fileSaved.emit(str(path))

    # ------------------------------------------------------------------
    # 解析
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_text(text: str) -> list[video_bar.Segment]:
        tmp = Path(tempfile.gettempdir()) / "video_toolkit_segments.txt"
        tmp.write_text(text, encoding="utf-8")
        return video_bar.parse_segments_file(tmp)

    @Slot(str)
    def parseSegments(self, text: str) -> None:
        if not text.strip():
            self.segmentsParsed.emit([], 0.0)
            return
        try:
            segments = self._parse_text(text)
        except (OSError, ValueError) as exc:
            self.parseFailed.emit(str(exc))
            return
        data = [{"start": s.start, "end": s.end, "label": s.label}
                for s in segments]
        self.segmentsParsed.emit(data, segments[-1].end)

    # ------------------------------------------------------------------
    # 单帧预览
    # ------------------------------------------------------------------
    @Slot(str, str, bool, int, int, bool, str)
    def makePreview(self, text: str, at_text: str, transparent: bool,
                    width: int, height: int, draw_labels: bool,
                    mascot_path: str) -> None:
        try:
            segments = self._parse_text(text)
            at = None if not at_text.strip() else video_bar.parse_time(at_text)
            out = Path(tempfile.gettempdir()) / "video_toolkit_preview.png"
            video_bar.render_preview_frame(
                segments, out, at=at, transparent=transparent,
                width=width, height=height, draw_labels=draw_labels,
                mascot_path=mascot_path or None,
            )
        except (OSError, ValueError) as exc:
            self.previewFailed.emit(str(exc))
            return
        self.previewReady.emit(QUrl.fromLocalFile(str(out)).toString())

    # ------------------------------------------------------------------
    # 视频渲染
    # ------------------------------------------------------------------
    @Slot(str, "QVariantMap")
    def startRender(self, text: str, opts: dict) -> None:
        if self._worker is not None and self._worker.isRunning():
            self.renderLog.emit("已有渲染任务进行中")
            return
        try:
            segments = self._parse_text(text)
        except (OSError, ValueError) as exc:
            self.renderLog.emit(f"时间段解析失败: {exc}")
            self.renderFinished.emit(False, str(exc), [])
            return

        width = int(opts.get("width", 1920))
        height = int(opts.get("height", 1080))
        fps = int(opts.get("fps", 30))

        out_dir = str(opts.get("outDir") or "").strip()
        if out_dir:
            out_path = Path(out_dir)
        elif self._current_file is not None:
            out_path = self._current_file.resolve().parent
        else:
            out_path = ROOT / "out"
        try:
            out_path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.renderFinished.emit(False, f"输出目录不可用: {exc}", [])
            return

        name = "progress_bar_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        mp4 = out_path / f"{name}.mp4" if opts.get("mp4") else None
        mov = out_path / f"{name}.mov" if opts.get("mov") else None
        webm = out_path / f"{name}.webm" if opts.get("webm") else None
        if not any((mp4, mov, webm)):
            self.renderLog.emit("请至少勾选一种输出格式")
            self.renderFinished.emit(False, "未选择输出格式", [])
            return

        worker = RenderWorker(
            segments,
            mp4_path=mp4, mov_path=mov, webm_path=webm,
            width=width, height=height, fps=fps,
            draw_labels=bool(opts.get("drawLabels", True)),
            mascot_path=str(opts.get("mascotPath") or "") or None,
        )
        worker.progress.connect(self.renderProgress)
        worker.log.connect(self.renderLog)
        worker.done.connect(self._on_render_done)
        self._worker = worker

        self.renderLog.emit(
            f"开始渲染: {len(segments)} 个章节, 时长 {segments[-1].end:.2f}s, "
            f"{width}x{height}@{fps}fps -> {out_path}")
        worker.start()

    @Slot()
    def cancelRender(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._worker.cancel()
            self.renderLog.emit("正在取消…")

    def _on_render_done(self, ok: bool, message: str, outputs: list) -> None:
        worker = self._worker
        if worker is not None and not worker.isRunning():
            worker.deleteLater()
        self.renderFinished.emit(ok, message, outputs)

    # ------------------------------------------------------------------
    # 视频倍速批量转换
    # ------------------------------------------------------------------
    @Slot(result=bool)
    def speedEncoderAvailable(self) -> bool:
        """GUI 用来提示 NVENC GPU 编码是否可用。"""
        return video_speed.supports_nvenc()

    @Slot("QVariantList", "QVariantMap")
    def startSpeedConvert(self, files: list, opts: dict) -> None:
        if self._speed_worker is not None and self._speed_worker.isRunning():
            self.speedLog.emit("已有转换任务进行中")
            return
        try:
            speed = float(str(opts.get("speed", "2")).strip())
            fps = int(opts.get("fps", 60))
        except ValueError:
            self.speedFinished.emit(False, "倍速/帧率参数无效", [])
            return
        if not 0.1 <= speed <= 20 or not 1 <= fps <= 240:
            self.speedFinished.emit(False, "倍速/帧率超出范围", [])
            return

        encoder = str(opts.get("encoder", "auto"))
        if encoder not in ("auto", "gpu", "cpu"):
            encoder = "auto"

        out_dir = str(opts.get("outDir") or "").strip()
        if out_dir:
            try:
                Path(out_dir).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self.speedFinished.emit(False, f"输出目录不可用: {exc}", [])
                return

        tasks: list[tuple[Path, Path]] = []
        for f in files:
            src = Path(_to_local(str(f)))
            if not src.exists():
                self.speedLog.emit(f"文件不存在, 跳过: {src}")
                continue
            base = Path(out_dir) if out_dir else src.parent
            # 文件名里的引擎标记按 auto → 探测结果写
            try:
                _, _, v_codec = video_speed.probe_video(src)
                tag_engine = video_speed.pick_engine(v_codec, encoder, video_speed.DEFAULT_FFMPEG)
            except Exception:
                tag_engine = "nvenc" if encoder == "gpu" else "cpu"
            tasks.append((src, base / video_speed.default_output_name(
                src, speed, fps, tag_engine)))
        if not tasks:
            self.speedFinished.emit(False, "没有可转换的视频", [])
            return

        worker = SpeedWorker(
            tasks, speed=speed, fps=fps, encoder=encoder,
            batch_size=int(opts.get("batchSize", 0)) or suggest_batch_size(encoder),
            keep_original=bool(opts.get("keepOriginal", True)),
        )
        worker.log.connect(self.speedLog)
        worker.fileState.connect(self.speedFileState)
        worker.fileProgress.connect(self.speedFileProgress)
        worker.overall.connect(self.speedOverall)
        worker.done.connect(self._on_speed_done)
        self._speed_worker = worker

        self.speedLog.emit(
            f"开始批量转换: {len(tasks)} 个视频, {speed:.6g} 倍速 -> {fps}fps "
            f"(编码器: {encoder}, 并行: {worker._batch})")
        worker.start()

    @Slot()
    def cancelSpeedConvert(self) -> None:
        if self._speed_worker is not None and self._speed_worker.isRunning():
            self._speed_worker.cancel()
            self.speedLog.emit("正在取消…")

    def _on_speed_done(self, ok: bool, message: str, outputs: list) -> None:
        worker = self._speed_worker
        if worker is not None and not worker.isRunning():
            worker.deleteLater()
        self.speedFinished.emit(ok, message, outputs)

    # ------------------------------------------------------------------
    # 视频插帧批量处理
    # ------------------------------------------------------------------
    @Slot(result=bool)
    def rifeAvailable(self) -> bool:
        """GUI 用来决定引擎下拉框是否显示 RIFE 可用。"""
        exe = video_interp.find_rife_exe()
        return exe is not None and video_interp.find_rife_model(exe) is not None

    @Slot("QVariantList", "QVariantMap")
    def startInterp(self, files: list, opts: dict) -> None:
        if self._interp_worker is not None and self._interp_worker.isRunning():
            self.interpLog.emit("已有插帧任务进行中")
            return
        try:
            fps = float(str(opts.get("fps", "60")).strip())
        except ValueError:
            self.interpFinished.emit(False, "目标帧率参数无效", [])
            return
        if not 1 <= fps <= 480:
            self.interpFinished.emit(False, "目标帧率超出范围", [])
            return
        engine = str(opts.get("engine", "auto"))
        if engine not in ("auto", "rife", "minterpolate"):
            engine = "auto"

        t_start, t_end = _parse_time_range(opts)
        if t_start is not None and t_end is not None and t_end <= t_start:
            self.interpFinished.emit(False, "结束时间需大于开始时间", [])
            return

        out_dir = str(opts.get("outDir") or "").strip()
        if out_dir:
            try:
                Path(out_dir).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self.interpFinished.emit(False, f"输出目录不可用: {exc}", [])
                return

        tasks: list[tuple[Path, Path]] = []
        for f in files:
            src = Path(_to_local(str(f)))
            if not src.exists():
                self.interpLog.emit(f"文件不存在, 跳过: {src}")
                continue
            base = Path(out_dir) if out_dir else src.parent
            # 引擎可能因帧率倍率回退, 文件名里的引擎标记按 auto 时的预期引擎写
            try:
                src_fps = video_interp.probe_fps(src)
                actual = video_interp.pick_engine(src_fps, fps, engine)
            except Exception:
                actual = "rife" if engine == "rife" else "minterpolate"
            tasks.append((src, base / video_interp.default_output_name(
                src, fps, actual)))
        if not tasks:
            self.interpFinished.emit(False, "没有可插帧的视频", [])
            return

        worker = InterpWorker(
            tasks, target_fps=fps, engine=engine,
            start=t_start, end=t_end,
            batch_size=int(opts.get("batchSize", 0)) or interp_batch(engine),
            keep_original=bool(opts.get("keepOriginal", True)),
        )
        worker.log.connect(self.interpLog)
        worker.fileState.connect(self.interpFileState)
        worker.fileProgress.connect(self.interpFileProgress)
        worker.overall.connect(self.interpOverall)
        worker.done.connect(self._on_interp_done)
        self._interp_worker = worker

        self.interpLog.emit(
            f"开始批量插帧: {len(tasks)} 个视频 -> {fps:g}fps "
            f"(引擎: {engine}, 并行: {worker._batch})")
        worker.start()

    @Slot()
    def cancelInterp(self) -> None:
        if self._interp_worker is not None and self._interp_worker.isRunning():
            self._interp_worker.cancel()
            self.interpLog.emit("正在取消…")

    def _on_interp_done(self, ok: bool, message: str, outputs: list) -> None:
        worker = self._interp_worker
        if worker is not None and not worker.isRunning():
            worker.deleteLater()
        self.interpFinished.emit(ok, message, outputs)

    # ------------------------------------------------------------------
    # 视频超分批量处理
    # ------------------------------------------------------------------
    @Slot(result=bool)
    def upscaleAvailable(self) -> bool:
        """GUI 用来提示超分工具是否就位。"""
        return video_upscale.upscale_available()

    @Slot("QVariantList", "QVariantMap")
    def startUpscale(self, files: list, opts: dict) -> None:
        if self._upscale_worker is not None and self._upscale_worker.isRunning():
            self.upscaleLog.emit("已有超分任务进行中")
            return
        try:
            scale = int(opts.get("scale", 2))
        except (TypeError, ValueError):
            self.upscaleFinished.emit(False, "放大倍数参数无效", [])
            return
        if scale not in (2, 4):
            self.upscaleFinished.emit(False, "放大倍数只支持 2 或 4", [])
            return

        t_start, t_end = _parse_time_range(opts)
        if t_start is not None and t_end is not None and t_end <= t_start:
            self.upscaleFinished.emit(False, "结束时间需大于开始时间", [])
            return

        out_dir = str(opts.get("outDir") or "").strip()
        if out_dir:
            try:
                Path(out_dir).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self.upscaleFinished.emit(False, f"输出目录不可用: {exc}", [])
                return

        tasks: list[tuple[Path, Path]] = []
        for f in files:
            src = Path(_to_local(str(f)))
            if not src.exists():
                self.upscaleLog.emit(f"文件不存在, 跳过: {src}")
                continue
            base = Path(out_dir) if out_dir else src.parent
            tasks.append((src, base / video_upscale.default_output_name(
                src, scale)))
        if not tasks:
            self.upscaleFinished.emit(False, "没有可超分的视频", [])
            return

        worker = UpscaleWorker(
            tasks, scale=scale,
            batch_size=int(opts.get("batchSize", 0)) or upscale_batch(),
            start=t_start, end=t_end,
            gpu_slices=int(opts.get("gpuSlices", 0)),
            keep_original=bool(opts.get("keepOriginal", True)),
        )
        worker.log.connect(self.upscaleLog)
        worker.fileState.connect(self.upscaleFileState)
        worker.fileProgress.connect(self.upscaleFileProgress)
        worker.overall.connect(self.upscaleOverall)
        worker.done.connect(self._on_upscale_done)
        self._upscale_worker = worker

        self.upscaleLog.emit(
            f"开始批量超分: {len(tasks)} 个视频, {scale} 倍放大 "
            f"(并行: {worker._batch})")
        worker.start()

    @Slot()
    def cancelUpscale(self) -> None:
        if self._upscale_worker is not None and self._upscale_worker.isRunning():
            self._upscale_worker.cancel()
            self.upscaleLog.emit("正在取消…")

    def _on_upscale_done(self, ok: bool, message: str, outputs: list) -> None:
        worker = self._upscale_worker
        if worker is not None and not worker.isRunning():
            worker.deleteLater()
        self.upscaleFinished.emit(ok, message, outputs)

    # ------------------------------------------------------------------
    # 视频分辨率缩小批量处理
    # ------------------------------------------------------------------
    @Slot(result=bool)
    def resizeEncoderAvailable(self) -> bool:
        """GUI 用来提示 NVENC GPU 编码是否可用。"""
        return video_resize.supports_nvenc()

    @Slot("QVariantList", "QVariantMap")
    def startResizeConvert(self, files: list, opts: dict) -> None:
        if self._resize_worker is not None and self._resize_worker.isRunning():
            self.resizeLog.emit("已有缩小任务进行中")
            return

        preset = str(opts.get("preset", "1080p"))
        if preset not in ("1080p", "720p", "480p", "custom"):
            preset = "1080p"

        try:
            custom_w = int(opts.get("customW", 0) or 0)
            custom_h = int(opts.get("customH", 0) or 0)
        except (TypeError, ValueError):
            custom_w, custom_h = 0, 0

        encoder = str(opts.get("encoder", "auto"))
        if encoder not in ("auto", "gpu", "cpu"):
            encoder = "auto"

        out_dir = str(opts.get("outDir") or "").strip()
        if out_dir:
            try:
                Path(out_dir).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self.resizeFinished.emit(False, f"输出目录不可用: {exc}", [])
                return

        tasks: list[tuple[Path, Path]] = []
        for f in files:
            src = Path(_to_local(str(f)))
            if not src.exists():
                self.resizeLog.emit(f"文件不存在, 跳过: {src}")
                continue
            base = Path(out_dir) if out_dir else src.parent
            try:
                _, _, _, sw, sh = video_resize.probe_video(src)
                _, _, label = video_resize._calc_target_size(sw, sh, preset, custom_w, custom_h)
            except Exception:
                label = preset
            engine_tag = video_resize.pick_engine(encoder, video_resize.DEFAULT_FFMPEG)
            tasks.append((src, base / video_resize.default_output_name(src, label, engine_tag)))
        if not tasks:
            self.resizeFinished.emit(False, "没有可处理的视频", [])
            return

        worker = ResizeWorker(
            tasks, preset=preset, custom_w=custom_w, custom_h=custom_h,
            encoder=encoder,
            batch_size=int(opts.get("batchSize", 0)) or resize_batch(encoder),
            keep_original=bool(opts.get("keepOriginal", True)),
        )
        worker.log.connect(self.resizeLog)
        worker.fileState.connect(self.resizeFileState)
        worker.fileProgress.connect(self.resizeFileProgress)
        worker.overall.connect(self.resizeOverall)
        worker.done.connect(self._on_resize_done)
        self._resize_worker = worker

        self.resizeLog.emit(
            f"开始批量缩小: {len(tasks)} 个视频 -> {preset} "
            f"(编码器: {encoder}, 并行: {worker._batch})")
        worker.start()

    @Slot()
    def cancelResizeConvert(self) -> None:
        if self._resize_worker is not None and self._resize_worker.isRunning():
            self._resize_worker.cancel()
            self.resizeLog.emit("正在取消…")

    def _on_resize_done(self, ok: bool, message: str, outputs: list) -> None:
        worker = self._resize_worker
        if worker is not None and not worker.isRunning():
            worker.deleteLater()
        self.resizeFinished.emit(ok, message, outputs)
