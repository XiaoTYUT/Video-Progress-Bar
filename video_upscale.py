# -*- coding: utf-8 -*-
"""视频超分: 1080P -> 4K 等, AI 放大让画面更高清。

调用 tools/ 下的 realesrgan-ncnn-vulkan (Vulkan GPU 加速):
  拆帧 -> Real-ESRGAN 逐帧放大 -> 按原帧率合成回视频

模型选择:
  2 倍 -> realesr-animevideov3 (视频向, 快)
  4 倍 -> realesrgan-x4plus   (真实场景向, 画质好, 慢)
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from video_interp import _run_ffmpeg_progress, probe_fps
from video_speed import DEFAULT_FFMPEG, DEFAULT_FFPROBE, probe_video

ROOT = Path(__file__).resolve().parent
TOOLS_DIR = ROOT / "tools"

# 各阶段进度权重: 拆帧 10% / 超分 80% / 合成回视频 10%
W_EXTRACT, W_UPSCALE, W_ENCODE = 10, 80, 10

# 放大倍数 -> 模型名
MODEL_BY_SCALE = {2: "realesr-animevideov3", 4: "realesrgan-x4plus"}


class UpscaleError(RuntimeError):
    """超分流程失败。"""


def find_realesrgan_exe(tools_dir: Path = TOOLS_DIR) -> Path | None:
    """在 tools/ 下找 realesrgan-ncnn-vulkan.exe。"""
    if not tools_dir.exists():
        return None
    for exe in tools_dir.rglob("realesrgan-ncnn-vulkan*.exe"):
        return exe
    return None


def upscale_available() -> bool:
    """exe 与 models 目录都就位才可用。"""
    exe = find_realesrgan_exe()
    return exe is not None and (exe.parent / "models").is_dir()


def default_output_name(src: Path, scale: int) -> str:
    """输出文件名: 原名_2x_4K.mp4"""
    return f"{src.stem}_{scale}x_upscale.mp4"


def upscale_video(src: str | Path, dst: str | Path, *, scale: int = 2,
                  ffmpeg: str = DEFAULT_FFMPEG, ffprobe: str = DEFAULT_FFPROBE,
                  progress_cb=None, cancel_cb=None) -> None:
    """把 src 按 scale 倍 AI 放大输出到 dst (MP4/H.264+AAC)。

    scale: 2 或 4
    progress_cb(pct: int): 0-100 进度回调
    cancel_cb() -> bool:   返回 True 时尽快终止并抛 RuntimeError("已取消")
    """
    if scale not in MODEL_BY_SCALE:
        raise UpscaleError(f"不支持的放大倍数: {scale} (可选 {sorted(MODEL_BY_SCALE)})")
    src, dst = Path(src), Path(dst)
    exe = find_realesrgan_exe()
    if exe is None:
        raise UpscaleError("未找到 realesrgan-ncnn-vulkan.exe, 请放入 tools/ 目录")
    model_dir = exe.parent / "models"
    if not model_dir.is_dir():
        raise UpscaleError(f"未找到模型目录: {model_dir}")

    src_fps = probe_fps(src, ffprobe)
    duration, has_audio = probe_video(src, ffprobe)

    tmp = Path(tempfile.mkdtemp(prefix="realesrgan_"))
    in_dir, out_dir = tmp / "in", tmp / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    try:
        # 1) 拆帧: 按源帧率 CFR, jpg q2 高质量
        _run_ffmpeg_progress(
            [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
             "-i", str(src), "-vf", f"fps={src_fps:.6g}",
             "-q:v", "2", str(in_dir / "%08d.jpg")],
            duration, 0, W_EXTRACT, progress_cb, cancel_cb, "拆帧")
        n_in = len(list(in_dir.glob("*.jpg")))
        if n_in < 1:
            raise UpscaleError("拆帧失败: 没有有效帧")

        # 2) Real-ESRGAN 逐帧放大: 轮询输出目录文件数估算进度
        esr_log = tempfile.NamedTemporaryFile(
            mode="wb", suffix=".log", delete=False, prefix="realesrgan_")
        proc = subprocess.Popen(
            [str(exe), "-i", str(in_dir), "-o", str(out_dir),
             "-s", str(scale), "-m", str(model_dir),
             "-n", MODEL_BY_SCALE[scale], "-f", "jpg"],
            cwd=str(exe.parent),
            stdout=esr_log, stderr=subprocess.STDOUT)
        last = -1
        while proc.poll() is None:
            if cancel_cb is not None and cancel_cb():
                proc.kill()
                proc.wait()
                esr_log.close()
                raise RuntimeError("已取消")
            done = len(list(out_dir.glob("*.jpg")))
            pct = W_EXTRACT + min(int(done / n_in * W_UPSCALE), W_UPSCALE - 1)
            if pct != last:
                last = pct
                if progress_cb is not None:
                    progress_cb(pct)
            time.sleep(0.5)
        esr_log.close()
        if proc.returncode != 0:
            raise UpscaleError(
                f"Real-ESRGAN 放大失败(退出码 {proc.returncode}), "
                f"日志: {esr_log.name}")
        if len(list(out_dir.glob("*.jpg"))) < n_in:
            raise UpscaleError("超分输出帧数不足, 可能显卡内存不足")

        # 3) 按源帧率合成回视频, 音轨直接从原视频取
        cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
               "-framerate", f"{src_fps:.6g}",
               "-i", str(out_dir / "%08d.jpg"), "-i", str(src),
               "-map", "0:v:0", "-c:v", "libx264", "-preset", "fast",
               "-crf", "18", "-pix_fmt", "yuv420p"]
        if has_audio:
            cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k"]
        cmd += ["-shortest", "-movflags", "+faststart", str(dst)]
        _run_ffmpeg_progress(cmd, duration, W_EXTRACT + W_UPSCALE, W_ENCODE,
                             progress_cb, cancel_cb, "合成")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if progress_cb is not None:
        progress_cb(100)
