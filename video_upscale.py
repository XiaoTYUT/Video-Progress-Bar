# -*- coding: utf-8 -*-
"""视频超分: 1080P -> 4K 等, AI 放大让画面更高清。

调用 tools/ 下的 realesrgan-ncnn-vulkan (Vulkan GPU 加速):
  拆帧 -> Real-ESRGAN 逐帧放大 -> 按原帧率合成回视频

模型选择:
  2 倍 -> realesr-animevideov3 (视频向, 快)
  4 倍 -> realesrgan-x4plus   (真实场景向, 画质好, 慢)
"""

from __future__ import annotations

import os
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

# 帧级分片并行: 单个 exe 实例逐帧串行, GPU 常在等 I/O 只有 ~30% 占用;
# 把帧分到多个子目录并行跑多个实例, 让 GPU 队列尽量排满。
# RTX 3060 6G 实测 2 倍模型单实例显存 ~1.5G, 3 片安全; 4 倍模型更吃显存, 2 片稳妥。
DEFAULT_SLICES = {2: 3, 4: 2}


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
                  start: float | None = None, end: float | None = None,
                  gpu_slices: int = 0,
                  ffmpeg: str = DEFAULT_FFMPEG, ffprobe: str = DEFAULT_FFPROBE,
                  progress_cb=None, cancel_cb=None) -> None:
    """把 src 按 scale 倍 AI 放大输出到 dst (MP4/H.264+AAC)。

    scale: 2 或 4
    start/end: 只处理 [start, end) 秒区间, None 表示从头/到尾
    gpu_slices: 帧级分片并行数, 0=按倍数自动(2x->3, 4x->2)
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
    total_dur, has_audio, _ = probe_video(src, ffprobe)

    # 时间段裁剪: 计算实际处理区间, 超界自动收敛
    ss = max(0.0, start or 0.0)
    ee = total_dur if end is None or end <= 0 else min(float(end), total_dur)
    if ee <= ss:
        raise UpscaleError(f"时间区间无效: start={ss:g}s end={ee:g}s (视频总长 {total_dur:g}s)")
    clip_dur = ee - ss
    seek = ["-ss", f"{ss:.3f}", "-t", f"{clip_dur:.3f}"] if ss > 0 or ee < total_dur else []

    n_slices = gpu_slices if gpu_slices > 0 else DEFAULT_SLICES[scale]

    tmp = Path(tempfile.mkdtemp(prefix="realesrgan_"))
    in_dir, out_dir = tmp / "in", tmp / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    try:
        # 1) 拆帧: 按源帧率 CFR, jpg q2 高质量; seek 放 -i 前快速定位
        _run_ffmpeg_progress(
            [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
             *seek, "-i", str(src), "-vf", f"fps={src_fps:.6g}",
             "-q:v", "2", str(in_dir / "%08d.jpg")],
            clip_dur, 0, W_EXTRACT, progress_cb, cancel_cb, "拆帧")
        frames = sorted(in_dir.glob("*.jpg"))
        n_in = len(frames)
        if n_in < 1:
            raise UpscaleError("拆帧失败: 没有有效帧")

        # 2) Real-ESRGAN 逐帧放大: n_slices > 1 时帧按序号分片到多个
        #    子目录(硬链接不占空间), 并行跑多个实例把 GPU 队列排满
        n_slices = max(1, min(n_slices, n_in))
        shard_in = [in_dir]
        shard_out = [out_dir]
        if n_slices > 1:
            shard_in, shard_out = [], []
            for k in range(n_slices):
                si, so = tmp / f"in_{k}", tmp / f"out_{k}"
                si.mkdir()
                so.mkdir()
                shard_in.append(si)
                shard_out.append(so)
            for idx, frame in enumerate(frames):
                link = shard_in[idx % n_slices] / frame.name
                try:
                    os.link(frame, link)
                except OSError:
                    shutil.copy2(frame, link)

        procs = []
        logs = []
        for k in range(n_slices):
            lg = tempfile.NamedTemporaryFile(
                mode="wb", suffix=".log", delete=False, prefix=f"realesrgan_{k}_")
            p = subprocess.Popen(
                [str(exe), "-i", str(shard_in[k]), "-o", str(shard_out[k]),
                 "-s", str(scale), "-m", str(model_dir),
                 "-n", MODEL_BY_SCALE[scale], "-f", "jpg"],
                cwd=str(exe.parent),
                stdout=lg, stderr=subprocess.STDOUT)
            procs.append(p)
            logs.append(lg)

        last = -1
        while any(p.poll() is None for p in procs):
            if cancel_cb is not None and cancel_cb():
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                for p in procs:
                    p.wait()
                for lg in logs:
                    lg.close()
                raise RuntimeError("已取消")
            done = sum(len(list(so.glob("*.jpg"))) for so in shard_out)
            pct = W_EXTRACT + min(int(done / n_in * W_UPSCALE), W_UPSCALE - 1)
            if pct != last:
                last = pct
                if progress_cb is not None:
                    progress_cb(pct)
            time.sleep(0.5)
        for lg in logs:
            lg.close()
        for k, p in enumerate(procs):
            if p.returncode != 0:
                raise UpscaleError(
                    f"Real-ESRGAN 放大失败(分片{k} 退出码 {p.returncode}), "
                    f"日志: {logs[k].name}")

        # 分片输出合并回 out_dir (保持原 %08d 命名连续)
        if n_slices > 1:
            for so in shard_out:
                for f in so.glob("*.jpg"):
                    os.replace(f, out_dir / f.name)
        if len(list(out_dir.glob("*.jpg"))) < n_in:
            raise UpscaleError("超分输出帧数不足, 可能显卡内存不足")

        # 3) 按源帧率合成回视频, 音轨从原视频同一区间取
        cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
               "-framerate", f"{src_fps:.6g}",
               "-i", str(out_dir / "%08d.jpg"), *seek, "-i", str(src),
               "-map", "0:v:0", "-c:v", "libx264", "-preset", "fast",
               "-crf", "18", "-pix_fmt", "yuv420p"]
        if has_audio:
            cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k"]
        cmd += ["-shortest", "-movflags", "+faststart", str(dst)]
        _run_ffmpeg_progress(cmd, clip_dur, W_EXTRACT + W_UPSCALE, W_ENCODE,
                             progress_cb, cancel_cb, "合成")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if progress_cb is not None:
        progress_cb(100)
