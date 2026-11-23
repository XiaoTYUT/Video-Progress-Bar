# -*- coding: utf-8 -*-
"""视频倍速转换核心: 1 倍速 30fps -> 2 倍速 60fps。

GPU 路径: h264_nvenc NVENC 硬件编码 + 条件 cuvid 硬解, 比 libx264 快 3-5 倍。
CPU 路径: libx264 preset fast 兜底, 兼容性最好。
encoder="auto" 时优先 GPU, ffmpeg 无 NVENC 自动回退 CPU。

音频 atempo 链同步加速; 无音轨的视频自动跳过音频处理。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import ffmpeg_job

DEFAULT_FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
DEFAULT_FFPROBE = shutil.which("ffprobe") or "ffprobe"

# cuvid 硬解支持的视频编码类型 (ffmpeg 里都有 {name}_cuvid 解码器)
CUVID_CODECS = {"h264", "hevc", "av1", "vp9"}


class ProbeError(RuntimeError):
    """ffprobe 探测失败或文件不含视频流。"""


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
        # 编码器列表行形如: " V....D h264_nvenc           NVIDIA H.264 encoder"
        # 行首可能有空格, 故用 \s* 宽松匹配
        _nvenc_cache = bool(re.search(r"^\s*\S+\s+h264_nvenc\b", proc.stdout, re.MULTILINE))
    except OSError:
        _nvenc_cache = False
    return _nvenc_cache


def probe_video(path: str | Path, ffprobe: str = DEFAULT_FFPROBE) -> tuple[float, bool, str]:
    """返回 (时长秒, 是否有音轨, 视频编码名)。"""
    cmd = [ffprobe, "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise ProbeError(f"ffprobe 失败: {proc.stderr.strip()[:200]}")
    info = json.loads(proc.stdout)
    streams = info.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if v_stream is None:
        raise ProbeError("文件不含视频流")
    v_codec = v_stream.get("codec_name", "")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    duration = float(info.get("format", {}).get("duration") or 0)
    if duration <= 0:
        duration = float(v_stream.get("duration") or 0)
    return duration, has_audio, v_codec


def probe_size(path: str | Path, ffprobe: str = DEFAULT_FFPROBE) -> tuple[int, int]:
    """返回视频像素宽高 (width, height); 探测失败返回 (0, 0)。"""
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=width,height", "-print_format", "json",
           str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        return 0, 0
    try:
        info = json.loads(proc.stdout)
        s = (info.get("streams") or [{}])[0]
        return int(s.get("width") or 0), int(s.get("height") or 0)
    except (ValueError, IndexError, TypeError):
        return 0, 0


_GIB = 1024 ** 3

# h264 cq20 / crf18 实测约 0.25 bit/像素 (4K60 约 120 Mbps), 用于预估输出体积
_BITS_PER_PIXEL = 0.25


def estimate_output_bytes(duration: float, speed: float,
                          width: int, height: int, fps: int) -> int:
    """粗估输出文件体积(字节); 参数缺失时返回 0 表示不预估。"""
    if duration <= 0 or width <= 0 or height <= 0:
        return 0
    out_duration = duration / speed
    return int(width * height * fps * _BITS_PER_PIXEL * out_duration / 8)


def _atempo_chain(speed: float) -> str:
    """atempo 单实例取值范围有限, 超过 2 倍时拆成 2.0 连乘。"""
    parts: list[str] = []
    s = speed
    while s > 2.0:
        parts.append("atempo=2.0"); s /= 2.0
    while s < 0.5:
        parts.append("atempo=0.5"); s /= 0.5
    parts.append(f"atempo={s:.6g}")
    return ",".join(parts)


def default_output_name(src: Path, speed: float, fps: int, engine: str) -> str:
    tag = "nvenc" if engine == "nvenc" else "cpu"
    return f"{src.stem}_{speed:.6g}x{fps}fps_{tag}.mp4"


def pick_engine(src_codec: str, encoder: str, ffmpeg: str) -> str:
    """encoder="auto" 时结合 GPU 能力与源 codec 决定实际引擎: nvenc / cpu。"""
    if encoder == "gpu":
        return "nvenc" if supports_nvenc(ffmpeg) else "cpu"
    if encoder == "cpu":
        return "cpu"
    # auto
    return "nvenc" if supports_nvenc(ffmpeg) else "cpu"


def convert_video(src: str | Path, dst: str | Path, *,
                  speed: float = 2.0, fps: int = 60, encoder: str = "auto",
                  ffmpeg: str = DEFAULT_FFMPEG, ffprobe: str = DEFAULT_FFPROBE,
                  progress_cb=None, cancel_cb=None, stall_timeout: float = 90.0) -> str:
    """把 src 按 speed 倍速、fps 帧率重编码到 dst (MP4 + AAC)。

    encoder: "auto" | "gpu" | "cpu"   auto 时优先 NVENC, 无则 libx264 兜底
    返回实际使用的引擎 ("nvenc" / "cpu")。
    """
    src, dst = Path(src), Path(dst)
    duration, has_audio, src_codec = probe_video(src, ffprobe)
    engine = pick_engine(src_codec, encoder, ffmpeg)

    # 预检磁盘空间 —— 4K60 输出可达数 GB/条, 否则要等跑完几十分钟才在收尾报 -28
    w, h = probe_size(src, ffprobe)
    need = estimate_output_bytes(duration, speed, w, h, fps)
    if need and dst.parent.exists():
        free = shutil.disk_usage(dst.parent).free
        if free < need:
            raise RuntimeError(
                f"磁盘空间不足: 预计输出约 {need / _GIB:.1f} GB, "
                f"{dst.parent} 仅剩 {free / _GIB:.1f} GB, 已跳过 (未开始转换)")

    # 硬解: cuvid 只支持 h264/hevc/av1/vp9, 不支持 PNG/ProRes 等
    decode_args: list[str] = []
    if engine == "nvenc" and src_codec in CUVID_CODECS:
        decode_args = ["-hwaccel", "cuda", "-c:v", f"{src_codec}_cuvid"]

    # PTS-STARTPTS: 分块编码时 -ss 会把时间戳整体后移, 先归零保证每块从 0 开始
    vf = f"setpts=(PTS-STARTPTS)/{speed:.6g},fps={fps}"
    if engine == "nvenc":
        # NVENC 白名单参数: preset p1-p7, cq 质量模式, b:v=0 让 cq 决定码率
        # pix_fmt yuv420p 强制 8-bit 输出 —— DJI / iPhone Main 10 档 HEVC 源
        # (yuv420p10le) 直接喂给 h264_nvenc 会报 "10 bit encode not supported"
        video_args = ["-vf", vf,
                      "-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20", "-b:v", "0",
                      "-pix_fmt", "yuv420p"]
    else:
        video_args = ["-vf", vf,
                      "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                      "-pix_fmt", "yuv420p"]

    if has_audio:
        audio_args = ["-af", _atempo_chain(speed), "-c:a", "aac", "-b:a", "192k"]
        map_args = ["-map", "0:v:0", "-map", "0:a:0?"]
    else:
        audio_args = ["-an"]
        map_args = ["-map", "0:v:0"]

    # 分块编码 + 断点续接: 卡死后已算好的分片保留, 重跑只补缺失的块
    ffmpeg_job.render_with_resume(
        src, dst, duration=duration, speed=speed,
        decode_args=decode_args, map_args=map_args,
        video_args=video_args, audio_args=audio_args,
        ffmpeg=ffmpeg, ffprobe=ffprobe,
        progress_cb=progress_cb, cancel_cb=cancel_cb,
        stall_timeout=stall_timeout)
    return engine
