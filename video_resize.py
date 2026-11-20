# -*- coding: utf-8 -*-
"""视频分辨率缩小核心: 4K/2K -> 1080p/720p。

GPU 路径: h264_nvenc NVENC 硬件编码, 速度快。
CPU 路径: libx264 preset fast 兜底, 兼容性最好。
保持原宽高比, ffmpeg scale 滤镜用 -2 trick 保证输出宽高为偶数。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

DEFAULT_FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
DEFAULT_FFPROBE = shutil.which("ffprobe") or "ffprobe"

CUVID_CODECS = {"h264", "hevc", "av1", "vp9"}

_nvenc_cache: bool | None = None


def supports_nvenc(ffmpeg: str = DEFAULT_FFMPEG) -> bool:
    """缓存探测当前 ffmpeg 是否支持 h264_nvenc 编码器。"""
    global _nvenc_cache
    if _nvenc_cache is not None:
        return _nvenc_cache
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        _nvenc_cache = bool(re.search(r"^\s*\S+\s+h264_nvenc\b", proc.stdout, re.MULTILINE))
    except OSError:
        _nvenc_cache = False
    return _nvenc_cache


def probe_video(path: str | Path, ffprobe: str = DEFAULT_FFPROBE) -> tuple[float, bool, str, int, int]:
    """返回 (时长秒, 是否有音轨, 视频编码名, width, height)。"""
    cmd = [ffprobe, "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe 失败: {proc.stderr.strip()[:200]}")
    info = json.loads(proc.stdout)
    streams = info.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v_stream is None:
        raise RuntimeError("文件不含视频流")
    v_codec = v_stream.get("codec_name", "")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    duration = float(info.get("format", {}).get("duration") or 0)
    if duration <= 0:
        duration = float(v_stream.get("duration") or 0)
    w = int(v_stream.get("width") or 0)
    h = int(v_stream.get("height") or 0)
    return duration, has_audio, v_codec, w, h


def default_output_name(src: Path, target_label: str, engine: str) -> str:
    """按源尺寸 + 目标标签 + 引擎生成输出文件名。"""
    tag = "nvenc" if engine == "nvenc" else "cpu"
    return f"{src.stem}_{target_label}_{tag}.mp4"


def pick_engine(encoder: str, ffmpeg: str) -> str:
    """encoder="auto" 时结合 GPU 能力决定实际引擎: nvenc / cpu。"""
    if encoder == "gpu":
        return "nvenc" if supports_nvenc(ffmpeg) else "cpu"
    if encoder == "cpu":
        return "cpu"
    return "nvenc" if supports_nvenc(ffmpeg) else "cpu"


def _calc_target_size(src_w: int, src_h: int, preset: str,
                      custom_w: int = 0, custom_h: int = 0) -> tuple[int, int, str]:
    """根据预设或自定义计算目标宽高, 返回 (w, h, label)。

    preset: "1080p" | "720p" | "480p" | "custom"
    custom_w/custom_h: 自定义时使用; 只给一个值则按比例缩放另一个。
    """
    # 预设按高度匹配, 保持宽高比
    preset_heights = {
        "1080p": 1080,
        "720p": 720,
        "480p": 480,
    }

    if preset == "custom":
        if custom_w > 0 and custom_h > 0:
            # 两个都给了, 直接用 (允许用户自己决定是否保持比例)
            return custom_w, custom_h, f"{custom_w}x{custom_h}"
        elif custom_w > 0:
            ratio = src_h / src_w
            h = max(2, int(custom_w * ratio))
            # 保证 h 为偶数
            h = h - (h % 2)
            return custom_w - (custom_w % 2), h, f"{custom_w}w"
        elif custom_h > 0:
            ratio = src_w / src_h
            w = max(2, int(custom_h * ratio))
            w = w - (w % 2)
            return w, custom_h - (custom_h % 2), f"{custom_h}h"
        else:
            # 没给自定义值, 保持原样
            return src_w, src_h, "original"

    # 预设模式: 按目标高度, 保持比例; 如果源比目标小就不放大
    target_h = preset_heights.get(preset, 1080)
    if src_h <= target_h:
        # 源已小于目标, 不做任何缩放
        return src_w, src_h, "original"

    ratio = src_w / src_h
    target_w = max(2, int(target_h * ratio))
    target_w = target_w - (target_w % 2)  # 保证偶数
    return target_w, target_h, preset


def resize_video(src: str | Path, dst: str | Path, *,
                 preset: str = "1080p",
                 custom_w: int = 0, custom_h: int = 0,
                 encoder: str = "auto",
                 ffmpeg: str = DEFAULT_FFMPEG,
                 ffprobe: str = DEFAULT_FFPROBE,
                 progress_cb=None, cancel_cb=None,
                 stall_timeout: float = 90.0) -> str:
    """把 src 缩小到目标分辨率后写到 dst (MP4 + AAC, 保留音频)。

    preset: "1080p" | "720p" | "480p" | "custom"
    encoder: "auto" | "gpu" | "cpu"
    返回实际使用的引擎 ("nvenc" / "cpu")。
    """
    src, dst = Path(src), Path(dst)
    duration, has_audio, src_codec, src_w, src_h = probe_video(src, ffprobe)
    engine = pick_engine(encoder, ffmpeg)

    target_w, target_h, label = _calc_target_size(src_w, src_h, preset, custom_w, custom_h)

    # 如果目标和源一样大, 直接用 stream copy 或 libx264 重封装 (更慢但稳妥)
    no_resize = (target_w == src_w and target_h == src_h)

    cmd: list[str] = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1"]

    # 硬解 (仅 NVENC 路径 + 支持的 codec)
    if engine == "nvenc" and src_codec in CUVID_CODECS:
        cmd += ["-hwaccel", "cuda", "-c:v", f"{src_codec}_cuvid"]

    cmd += ["-i", str(src)]

    # 缩放滤镜
    if no_resize:
        vf = "yuv420p"  # 只做像素格式转换
    else:
        # scale=w:h, 用 -2 保证输出为偶数, flags=lanczos 下采样质量好
        vf = f"scale={target_w}:{target_h}:flags=lanczos,format=yuv420p"

    if engine == "nvenc":
        cmd += ["-vf", vf,
                "-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20", "-b:v", "0",
                "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-vf", vf,
                "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                "-pix_fmt", "yuv420p"]

    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    else:
        cmd += ["-an"]

    # 不用 -movflags +faststart: 大文件会触发一遍静默的整文件重写 (moov 前移),
    # 期间无任何进度输出, 既慢又会被看门狗误判为卡死
    cmd += [str(dst)]

    # ---- 跑命令 ----
    import queue as _queue
    log = tempfile.NamedTemporaryFile(mode="wb", suffix=".log",
                                      delete=False, prefix="ffmpeg_resize_")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log,
                            text=True, encoding="utf-8", errors="replace",
                            bufsize=1)
    assert proc.stdout is not None
    last_pct = -1
    lines: _queue.Queue[str] = _queue.Queue()

    def _reader() -> None:
        try:
            for ln in proc.stdout:
                lines.put(ln)
        except Exception:
            pass
        lines.put("__EOF__")

    threading.Thread(target=_reader, daemon=True).start()

    eof = False
    last_activity = time.time()
    last_size = -1
    last_size_check = 0.0
    while not eof or proc.poll() is None:
        if cancel_cb is not None and cancel_cb():
            proc.kill(); proc.wait(); log.close()
            raise RuntimeError("已取消")
        # 编码时每 ~0.5s 有进度输出; 收尾写 moov / 刷盘阶段可能长时间静默,
        # 所以输出文件还在变大也算存活, 避免把正常收尾误判为卡死
        if stall_timeout > 0 and time.time() - last_activity > stall_timeout:
            proc.kill(); proc.wait(); log.close()
            raise RuntimeError(
                f"ffmpeg 已 {int(stall_timeout)} 秒无任何输出且输出文件无增长, "
                "判定为卡死, 已中止; 请检查显存/磁盘或降低并行路数后重试")
        try:
            line = lines.get(timeout=0.25)
        except _queue.Empty:
            now = time.time()
            if now - last_size_check >= 1.0:
                last_size_check = now
                try:
                    size = dst.stat().st_size
                except OSError:
                    size = 0
                if size != last_size:
                    last_size = size
                    last_activity = now
            continue
        last_activity = time.time()
        if line == "__EOF__":
            eof = True; continue
        line = line.strip()
        if not line:
            continue
        if line.startswith("out_time_us=") and duration > 0:
            try:
                us = int(line.split("=", 1)[1])
            except ValueError:
                continue
            pct = min(99, int(us / 1e6 / duration * 100))
            if pct != last_pct:
                last_pct = pct
                if progress_cb is not None:
                    progress_cb(pct)
    proc.wait()
    log.close()
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 编码失败(退出码 {proc.returncode}), 日志: {log.name}")
    if progress_cb is not None:
        progress_cb(100)
    return engine
