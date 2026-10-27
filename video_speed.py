# -*- coding: utf-8 -*-
"""视频倍速转换核心: 1 倍速 30fps -> 2 倍速 60fps。

原理: ``setpts=PTS/speed`` 只改时间戳不丢帧, 30fps 的全部原始帧
在 2 倍速下自然形成 60fps 输出; 再用 ``fps=60`` 锁定恒定帧率。
音频用 atempo 链同步加速; 无音轨的视频自动跳过音频处理。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

DEFAULT_FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
DEFAULT_FFPROBE = shutil.which("ffprobe") or "ffprobe"


class ProbeError(RuntimeError):
    """ffprobe 探测失败或文件不含视频流。"""


def probe_video(path: str | Path, ffprobe: str = DEFAULT_FFPROBE) -> tuple[float, bool]:
    """返回 (时长秒, 是否有音轨)。无有效时长时返回 0。"""
    cmd = [ffprobe, "-v", "error", "-print_format", "json",
           "-show_format", "-show_streams", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise ProbeError(f"ffprobe 失败: {proc.stderr.strip()[:200]}")
    info = json.loads(proc.stdout)
    streams = info.get("streams", [])
    if not any(s.get("codec_type") == "video" for s in streams):
        raise ProbeError("文件不含视频流")
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    duration = float(info.get("format", {}).get("duration") or 0)
    if duration <= 0:
        # 部分容器缺总时长, 退回视频流时长
        for s in streams:
            if s.get("codec_type") == "video" and s.get("duration"):
                duration = float(s["duration"])
                break
    return duration, has_audio


def _atempo_chain(speed: float) -> str:
    """atempo 单实例取值范围有限, 超过 2 倍时拆成 2.0 连乘。"""
    parts: list[str] = []
    s = speed
    while s > 2.0:
        parts.append("atempo=2.0")
        s /= 2.0
    while s < 0.5:
        parts.append("atempo=0.5")
        s /= 0.5
    parts.append(f"atempo={s:.6g}")
    return ",".join(parts)


def default_output_name(src: Path, speed: float, fps: int) -> str:
    """输出文件名: 原名_2x60fps.mp4"""
    return f"{src.stem}_{speed:.6g}x{fps}fps.mp4"


def convert_video(src: str | Path, dst: str | Path, *,
                  speed: float = 2.0, fps: int = 60,
                  ffmpeg: str = DEFAULT_FFMPEG,
                  ffprobe: str = DEFAULT_FFPROBE,
                  progress_cb=None, cancel_cb=None) -> None:
    """把 src 按 speed 倍速、fps 帧率重编码到 dst (MP4/H.264+AAC)。

    progress_cb(pct: int): 0-100 进度回调
    cancel_cb() -> bool:   返回 True 时尽快终止并抛 RuntimeError("已取消")
    """
    src, dst = Path(src), Path(dst)
    duration, has_audio = probe_video(src, ffprobe)
    out_duration = duration / speed if duration > 0 else 0.0

    cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
           "-i", str(src),
           "-vf", f"setpts=PTS/{speed:.6g},fps={fps}",
           "-c:v", "libx264", "-preset", "fast", "-crf", "18",
           "-pix_fmt", "yuv420p"]
    if has_audio:
        cmd += ["-af", _atempo_chain(speed), "-c:a", "aac", "-b:a", "192k"]
    cmd += ["-movflags", "+faststart", str(dst)]

    import queue as _queue
    log = tempfile.NamedTemporaryFile(mode="wb", suffix=".log",
                                      delete=False, prefix="ffmpeg_speed_")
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

    import threading
    threading.Thread(target=_reader, daemon=True).start()

    eof = False
    while not eof or proc.poll() is None:
        if cancel_cb is not None and cancel_cb():
            proc.kill()
            proc.wait()
            log.close()
            raise RuntimeError("已取消")
        try:
            line = lines.get(timeout=0.25)
        except _queue.Empty:
            continue
        if line == "__EOF__":
            eof = True
            continue
        line = line.strip()
        if not line:
            continue
        if line.startswith("out_time_us=") and out_duration > 0:
            try:
                us = int(line.split("=", 1)[1])
            except ValueError:
                continue
            pct = min(99, int(us / 1e6 / out_duration * 100))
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
