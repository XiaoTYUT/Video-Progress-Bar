# -*- coding: utf-8 -*-
"""视频插帧: 30fps -> 60fps 等, 生成真实中间帧让画面更丝滑。

两种引擎:
  rife          AI 光流插帧, 调用 tools/ 下的 rife-ncnn-vulkan (Vulkan GPU 加速),
                效果最好但只支持 2 的幂倍率 (每步帧数翻倍)
  minterpolate  ffmpeg 自带运动补偿插帧, 纯 CPU, 支持任意目标帧率, 兜底用

engine="auto" 时优先 RIFE; 目标帧率不是源帧率 2 幂倍数或找不到二进制时
自动回退 minterpolate。
"""

from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from video_speed import DEFAULT_FFMPEG, DEFAULT_FFPROBE, probe_video

ROOT = Path(__file__).resolve().parent
TOOLS_DIR = ROOT / "tools"

# RIFE 模型按画质偏好排序, 找到第一个存在的即用
MODEL_PREFERENCE = ["rife-v4.6", "rife-v4", "rife-v2.4", "rife-v2.3", "rife-HD"]

# 各阶段进度权重: 拆帧 12% / RIFE 插值 73% / 合成回视频 15%
W_EXTRACT, W_INTERP, W_ENCODE = 12, 73, 15


class InterpError(RuntimeError):
    """插帧流程失败。"""


def probe_fps(path: str | Path, ffprobe: str = DEFAULT_FFPROBE) -> float:
    """返回视频平均帧率, 探测失败抛 InterpError。"""
    cmd = [ffprobe, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=avg_frame_rate,r_frame_rate",
           "-print_format", "json", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise InterpError(f"ffprobe 失败: {proc.stderr.strip()[:200]}")
    import json
    streams = json.loads(proc.stdout).get("streams", [])
    if not streams:
        raise InterpError("文件不含视频流")

    def _frac(text: str) -> float:
        num, _, den = text.partition("/")
        try:
            d = float(den or 1)
            return float(num) / d if d else 0.0
        except ValueError:
            return 0.0

    fps = _frac(streams[0].get("avg_frame_rate", "")) \
        or _frac(streams[0].get("r_frame_rate", ""))
    if fps <= 0:
        raise InterpError("无法探测源帧率")
    return fps


def find_rife_exe(tools_dir: Path = TOOLS_DIR) -> Path | None:
    """在 tools/ 下找 rife-ncnn-vulkan.exe。"""
    if not tools_dir.exists():
        return None
    for exe in tools_dir.rglob("rife-ncnn-vulkan*.exe"):
        return exe
    return None


def find_rife_model(exe_path: Path) -> str | None:
    """按偏好顺序在 exe 同级目录挑一个模型目录名 (内含 flownet.param)。"""
    base = exe_path.parent
    for name in MODEL_PREFERENCE:
        if (base / name / "flownet.param").exists():
            return name
    # 兜底: 任何含 flownet.param 的 rife-* 目录
    for d in sorted(base.glob("rife-*")):
        if d.is_dir() and (d / "flownet.param").exists():
            return d.name
    return None


def rife_steps(src_fps: float, target_fps: float) -> int:
    """计算 RIFE 插值步数; 目标帧率非源帧率 2 幂倍数时抛 InterpError。"""
    ratio = target_fps / src_fps
    steps = round(math.log2(ratio)) if ratio > 1 else -1
    if steps < 1:
        raise InterpError(f"目标帧率 {target_fps:g} 需高于源帧率 {src_fps:g}")
    actual = src_fps * (2 ** steps)
    if abs(actual - target_fps) > 0.5:
        raise InterpError(
            f"RIFE 只支持 2 幂倍率: {src_fps:g}fps 无法精确插到 "
            f"{target_fps:g}fps (最接近 {actual:g}fps)")
    return steps


def default_output_name(src: Path, target_fps: float, engine: str) -> str:
    """输出文件名: 原名_60fps_rife.mp4 / 原名_60fps_minterp.mp4"""
    tag = "rife" if engine == "rife" else "minterp"
    return f"{src.stem}_{target_fps:g}fps_{tag}.mp4"


def pick_engine(src_fps: float, target_fps: float, engine: str) -> str:
    """engine="auto" 时决定实际用哪个引擎。"""
    if engine != "auto":
        return engine
    exe = find_rife_exe()
    if exe is None or find_rife_model(exe) is None:
        return "minterpolate"
    try:
        rife_steps(src_fps, target_fps)
    except InterpError:
        return "minterpolate"
    return "rife"


def _run_ffmpeg_progress(cmd: list[str], total_sec: float, base: int,
                         weight: int, progress_cb, cancel_cb,
                         log_suffix: str) -> None:
    """跑一条 ffmpeg 命令并按 out_time 回报进度 (base..base+weight)。

    关键: 把 stdout 读取放到后台线程, 主线程只检查 cancel_cb 并消费
    已读到的行。Windows 上管道缓冲让 ``for line in proc.stdout`` 或
    阻塞 ``readline()`` 都会在 ffmpeg 长时间不吐新 progress 行时卡死,
    用户点取消迟迟不生效。
    """
    import queue as _queue

    log = tempfile.NamedTemporaryFile(mode="wb", suffix=".log",
                                      delete=False, prefix="ffmpeg_interp_")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log,
                            text=True, encoding="utf-8", errors="replace",
                            bufsize=1)     # 行缓冲降低延迟
    assert proc.stdout is not None
    lines: _queue.Queue[str] = _queue.Queue()

    def _reader() -> None:
        try:
            for ln in proc.stdout:
                lines.put(ln)
        except Exception:
            pass
        lines.put("__EOF__")

    t = threading.Thread(target=_reader, daemon=True)
    t.start()

    last = -1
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
            continue                       # 没有新行, 回去再检查 cancel
        if line == "__EOF__":
            eof = True
            continue
        line = line.strip()
        if not line:
            continue
        if line.startswith("out_time_us=") and total_sec > 0:
            try:
                us = int(line.split("=", 1)[1])
            except ValueError:
                continue
            pct = base + min(int(us / 1e6 / total_sec * weight), weight - 1)
            if pct != last:
                last = pct
                if progress_cb is not None:
                    progress_cb(pct)

    proc.wait()
    log.close()
    if proc.returncode != 0:
        raise InterpError(f"ffmpeg {log_suffix} 失败(退出码 {proc.returncode}), 日志: {log.name}")


def _interpolate_rife(src: Path, dst: Path, *, src_fps: float,
                      target_fps: float, duration: float, has_audio: bool,
                      seek: list[str],
                      ffmpeg: str, progress_cb, cancel_cb) -> None:
    exe = find_rife_exe()
    if exe is None:
        raise InterpError("未找到 rife-ncnn-vulkan.exe, 请放入 tools/ 目录")
    model = find_rife_model(exe)
    if model is None:
        raise InterpError(f"未找到 RIFE 模型文件 (在 {exe.parent} 下)")
    steps = rife_steps(src_fps, target_fps)
    mult = 2 ** steps

    tmp = Path(tempfile.mkdtemp(prefix="rife_interp_"))
    in_dir, out_dir = tmp / "in", tmp / "out"
    in_dir.mkdir()
    out_dir.mkdir()
    try:
        # 1) 拆帧: 强制按源帧率 CFR, jpg q2 高质量; seek 放 -i 前快速定位
        _run_ffmpeg_progress(
            [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
             *seek, "-i", str(src), "-vf", f"fps={src_fps:.6g}",
             "-q:v", "2", str(in_dir / "%08d.jpg")],
            duration, 0, W_EXTRACT, progress_cb, cancel_cb, "拆帧")
        n_in = len(list(in_dir.glob("*.jpg")))
        if n_in < 2:
            raise InterpError("拆帧失败: 有效帧数不足")
        n_out_expected = (n_in - 1) * mult + 1

        # 2) RIFE 插值: 轮询输出目录文件数估算进度
        #    此版本 -n 为目标总帧数(默认 N*2), -f 为文件名模式
        rife_log = tempfile.NamedTemporaryFile(
            mode="wb", suffix=".log", delete=False, prefix="rife_")
        proc = subprocess.Popen(
            [str(exe), "-i", str(in_dir), "-o", str(out_dir),
             "-n", str(n_in * mult), "-m", str(exe.parent / model),
             "-f", "%08d.jpg"],
            cwd=str(exe.parent),
            stdout=rife_log, stderr=subprocess.STDOUT)
        last = -1
        while proc.poll() is None:
            if cancel_cb is not None and cancel_cb():
                proc.kill()
                proc.wait()
                rife_log.close()
                raise RuntimeError("已取消")
            done = len(list(out_dir.glob("*.jpg")))
            pct = W_EXTRACT + min(int(done / n_out_expected * W_INTERP),
                                  W_INTERP - 1)
            if pct != last:
                last = pct
                if progress_cb is not None:
                    progress_cb(pct)
            time.sleep(0.5)
        rife_log.close()
        if proc.returncode != 0:
            raise InterpError(
                f"RIFE 插值失败(退出码 {proc.returncode}), 日志: {rife_log.name}")
        if len(list(out_dir.glob("*.jpg"))) < n_out_expected * 0.95:
            raise InterpError("RIFE 输出帧数异常, 可能显卡内存不足")

        # 3) 合成回视频, 音轨从原视频同一区间取
        cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
               "-framerate", f"{target_fps:.6g}",
               "-i", str(out_dir / "%08d.jpg"), *seek, "-i", str(src),
               "-map", "0:v:0", "-c:v", "libx264", "-preset", "fast",
               "-crf", "18", "-pix_fmt", "yuv420p"]
        if has_audio:
            cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "192k"]
        cmd += ["-shortest", "-movflags", "+faststart", str(dst)]
        _run_ffmpeg_progress(cmd, duration, W_EXTRACT + W_INTERP, W_ENCODE,
                             progress_cb, cancel_cb, "合成")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _interpolate_minterpolate(src: Path, dst: Path, *, target_fps: float,
                              duration: float, has_audio: bool,
                              seek: list[str],
                              ffmpeg: str, progress_cb, cancel_cb) -> None:
    vf = (f"minterpolate=fps={target_fps:.6g}:mi_mode=mci:"
          f"mc_mode=aobmc:me_mode=bidir:vsbmc=1")
    cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
           *seek, "-i", str(src), "-vf", vf,
           "-c:v", "libx264", "-preset", "fast", "-crf", "18",
           "-pix_fmt", "yuv420p"]
    if has_audio:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-movflags", "+faststart", str(dst)]
    _run_ffmpeg_progress(cmd, duration, 0, 100, progress_cb, cancel_cb, "插帧")


def interpolate_video(src: str | Path, dst: str | Path, *,
                      target_fps: float = 60, engine: str = "auto",
                      start: float | None = None, end: float | None = None,
                      ffmpeg: str = DEFAULT_FFMPEG,
                      ffprobe: str = DEFAULT_FFPROBE,
                      progress_cb=None, cancel_cb=None) -> str:
    """把 src 插帧到 target_fps 输出到 dst (MP4/H.264+AAC)。

    engine: "auto" | "rife" | "minterpolate"
    start/end: 只处理 [start, end) 秒区间, None 表示从头/到尾
    返回实际使用的引擎名 ("rife" / "minterpolate")。

    progress_cb(pct: int): 0-100 进度回调
    cancel_cb() -> bool:   返回 True 时尽快终止并抛 RuntimeError("已取消")
    """
    src, dst = Path(src), Path(dst)
    src_fps = probe_fps(src, ffprobe)
    total_dur, has_audio, _ = probe_video(src, ffprobe)
    actual = pick_engine(src_fps, target_fps, engine)

    # 时间段裁剪: 计算实际处理区间, 超界自动收敛
    ss = max(0.0, start or 0.0)
    ee = total_dur if end is None or end <= 0 else min(float(end), total_dur)
    if ee <= ss:
        raise InterpError(f"时间区间无效: start={ss:g}s end={ee:g}s (视频总长 {total_dur:g}s)")
    duration = ee - ss
    seek = ["-ss", f"{ss:.3f}", "-t", f"{duration:.3f}"] if ss > 0 or ee < total_dur else []

    if actual == "rife":
        _interpolate_rife(src, dst, src_fps=src_fps, target_fps=target_fps,
                          duration=duration, has_audio=has_audio, seek=seek,
                          ffmpeg=ffmpeg, progress_cb=progress_cb,
                          cancel_cb=cancel_cb)
    else:
        _interpolate_minterpolate(src, dst, target_fps=target_fps,
                                  duration=duration, has_audio=has_audio,
                                  seek=seek, ffmpeg=ffmpeg,
                                  progress_cb=progress_cb,
                                  cancel_cb=cancel_cb)
    if progress_cb is not None:
        progress_cb(100)
    return actual
