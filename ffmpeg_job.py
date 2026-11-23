# -*- coding: utf-8 -*-
"""带断点续接的 ffmpeg 分块编码 + 真进展看门狗。

为什么分块: 4K 长片一次编码几十分钟, 中途 GPU/驱动卡死会让整份输出作废。
这里把成片按 2 分钟一块切开, 每块单独写一个 mp4 分片, 写完即落盘; 卡死、
取消或崩溃都不会丢掉已经算好的部分。下次对同一输出重跑时自动跳过已完成
分片, 只补算缺失的块, 最后无损拼接成完整 mp4。

为什么看门狗要盯"真进展": ffmpeg 编码线程死锁时主线程仍在周期性输出
-progress 日志(out_time 不再前进), 只按"有没有日志"判断会把卡死误认为
存活。这里只用 out_time_us 前进或分片文件变大来刷新存活时间。
"""

from __future__ import annotations

import json
import math
import queue
import shutil
import subprocess
import time
from pathlib import Path

DEFAULT_FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
DEFAULT_FFPROBE = shutil.which("ffprobe") or "ffprobe"

# 每个分片的成片时长(秒)。4K 60fps 一块约 1-2 GB, 重算成本可控
CHUNK_SECONDS = 120.0


def explain_exit_code(code: int) -> str:
    """把 ffmpeg 退出码转为可读原因。Windows 上负值会以 4294967268 形式返回。"""
    signed = code - 2 ** 32 if code >= 2 ** 31 else code
    hints = {
        -28: "磁盘空间不足 (No space left on device)",
        -12: "显存或内存不足 (Out of memory)",
        -5: "读写 I/O 错误",
    }
    hint = hints.get(signed)
    return f"ffmpeg 编码失败(退出码 {signed})" + (f": {hint}" if hint else "")


def free_vram_mib() -> int | None:
    """查询当前显卡空闲显存(MiB); 无 nvidia-smi 或查询失败返回 None。"""
    exe = shutil.which("nvidia-smi") or "nvidia-smi"
    try:
        proc = subprocess.run(
            [exe, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return int(proc.stdout.strip().splitlines()[0])
    except (IndexError, ValueError):
        return None


def vram_limited_batch(batch: int, per_stream_mib: int,
                       reserve_mib: int = 512) -> tuple[int, str | None]:
    """按空闲显存封顶并行路数, 返回 (新并行数, 说明日志或 None)。

    4K 硬解 + NVENC 单路约 1.8 GB; 显存被剪映/浏览器等占用时若仍按 3 路并发,
    驱动会阻塞在会话初始化上, ffmpeg 卡死且输出文件零增长。
    """
    if batch <= 1 or per_stream_mib <= 0:
        return batch, None
    free = free_vram_mib()
    if free is None:
        return batch, None
    cap = max(0, free - reserve_mib) // per_stream_mib
    if cap >= batch:
        return batch, None
    new_batch = max(1, min(batch, cap))
    return new_batch, (
        f"空闲显存仅 {free} MiB, 按每路约 {per_stream_mib} MiB 估算, "
        f"并行 {batch} → {new_batch} 路")


def _kill(proc: subprocess.Popen) -> None:
    """先 kill, 顽固进程再用 taskkill /F /T 兜底, 避免孤儿进程占着显存。"""
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       capture_output=True, timeout=15)
        proc.wait(timeout=5)
    except (OSError, subprocess.SubprocessError):
        pass


def _probe_duration(path: Path, ffprobe: str) -> float:
    """返回分片时长(秒); 文件损坏(被杀后没有 moov)时 ffprobe 失败返回 0。"""
    cmd = [ffprobe, "-v", "error", "-show_entries", "format=duration",
           "-print_format", "json", str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30)
        if proc.returncode != 0:
            return 0.0
        return float(json.loads(proc.stdout).get("format", {}).get("duration") or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def _run_once(cmd: list[str], part: Path, log_path: Path, *,
              expected_out: float, stall_timeout: float,
              progress_cb=None, cancel_cb=None) -> None:
    """跑一次分片编码; 卡死 / 取消 / 非零退出码都抛 RuntimeError。"""
    stall_msg = (f"ffmpeg 已 {int(stall_timeout)} 秒无实际进度(进度不再前进、"
                 "分片文件不再变大), 判定为卡死, 已中止")
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log,
                                text=True, encoding="utf-8", errors="replace",
                                bufsize=1)
        assert proc.stdout is not None
        lines: queue.Queue[str] = queue.Queue()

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
        last_progress = time.time()
        last_us = -1
        last_size = -1
        last_size_check = 0.0
        try:
            while not eof or proc.poll() is None:
                if cancel_cb is not None and cancel_cb():
                    _kill(proc)
                    raise RuntimeError("已取消")
                now = time.time()
                # 文件变大也算进展 —— 收尾写索引/刷盘阶段可能长时间没有进度行
                if now - last_size_check >= 1.0:
                    last_size_check = now
                    try:
                        size = part.stat().st_size
                    except OSError:
                        size = 0
                    if size != last_size:
                        last_size = size
                        last_progress = now
                if stall_timeout > 0 and now - last_progress > stall_timeout:
                    _kill(proc)
                    raise RuntimeError(stall_msg)
                try:
                    line = lines.get(timeout=0.25)
                except queue.Empty:
                    continue
                if line == "__EOF__":
                    eof = True
                    continue
                line = line.strip()
                # 只有 out_time_us 真的前进才刷新存活时间; 其它 progress 行
                # (frame/fps 等)在编码死锁时也会重复输出, 不能作为依据
                if not line.startswith("out_time_us="):
                    continue
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                if us <= last_us:
                    continue
                last_us = us
                last_progress = time.time()
                if progress_cb is not None and expected_out > 0:
                    progress_cb(min(99, int(us / 1e6 / expected_out * 100)))
            proc.wait()
        finally:
            if proc.poll() is None:
                _kill(proc)
        if proc.returncode != 0:
            raise RuntimeError(f"{explain_exit_code(proc.returncode)}, 日志: {log_path}")


def _concat_list(parts: list[Path], list_file: Path) -> None:
    lines = []
    for p in parts:
        # concat demuxer 里单引号要转义; 统一用正斜杠避免 Windows 反斜杠歧义
        safe = p.resolve().as_posix().replace("'", "'\\''")
        lines.append(f"file '{safe}'")
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_with_resume(src: str | Path, dst: str | Path, *,
                       duration: float, speed: float = 1.0,
                       decode_args: list[str], map_args: list[str],
                       video_args: list[str], audio_args: list[str],
                       ffmpeg: str = DEFAULT_FFMPEG,
                       ffprobe: str = DEFAULT_FFPROBE,
                       progress_cb=None, cancel_cb=None,
                       stall_timeout: float = 90.0, retries: int = 2,
                       chunk_seconds: float = CHUNK_SECONDS) -> None:
    """分块编码 src -> dst, 卡死/取消后保留已完成分片, 重跑自动续接。"""
    src, dst = Path(src), Path(dst)
    parts_dir = dst.parent / f"{dst.stem}.parts"
    parts_dir.mkdir(parents=True, exist_ok=True)

    out_total = duration / speed if duration > 0 else 0.0
    if duration > 0:
        chunk_src = max(1.0, chunk_seconds * speed)
        n_chunks = max(1, math.ceil(duration / chunk_src))
    else:
        chunk_src = 0.0
        n_chunks = 1
    parts = [parts_dir / f"part_{k:04d}.mp4" for k in range(n_chunks)]

    for k, part in enumerate(parts):
        if cancel_cb is not None and cancel_cb():
            raise RuntimeError("已取消")
        start = k * chunk_src
        span = min(chunk_src, duration - start) if duration > 0 else 0.0
        expected_out = span / speed if span > 0 else 0.0

        if part.exists() and _probe_duration(part, ffprobe) > 0.1:
            continue                      # 上次跑完的分片, 直接复用
        if part.exists():
            try:
                part.unlink()             # 被杀断的残片(没有 moov), 删掉重算
            except OSError:
                pass

        cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1"]
        cmd += decode_args
        if duration > 0:
            cmd += ["-ss", f"{start:.3f}", "-t", f"{span:.3f}"]
        cmd += ["-i", str(src), *map_args, *video_args, *audio_args, str(part)]

        log_path = parts_dir / f"part_{k:04d}.log"

        def on_local_pct(pct: int, k: int = k) -> None:
            if progress_cb is not None:
                progress_cb(min(99, int((k + pct / 100.0) / n_chunks * 100)))

        last_err: RuntimeError | None = None
        for attempt in range(retries + 1):
            if cancel_cb is not None and cancel_cb():
                raise RuntimeError("已取消")
            try:
                _run_once(cmd, part, log_path,
                          expected_out=expected_out, stall_timeout=stall_timeout,
                          progress_cb=on_local_pct, cancel_cb=cancel_cb)
                last_err = None
                break
            except RuntimeError as exc:
                if str(exc) == "已取消":
                    raise
                last_err = exc
                try:
                    part.unlink()
                except OSError:
                    pass
                if attempt < retries:
                    time.sleep(3)
        if last_err is not None:
            raise RuntimeError(
                f"{last_err}; 已完成 {k}/{n_chunks} 块已保留在 "
                f"{parts_dir.name}, 直接重跑即可续接")
        try:
            log_path.unlink()
        except OSError:
            pass

    if n_chunks == 1 and parts[0].exists():
        parts[0].replace(dst)
    else:
        list_file = parts_dir / "concat.txt"
        _concat_list(parts, list_file)
        concat_log = parts_dir / "concat.log"
        cmd = [ffmpeg, "-y", "-hide_banner", "-f", "concat", "-safe", "0",
               "-i", str(list_file), "-map", "0:v:0", "-map", "0:a:0?",
               "-c", "copy", str(dst)]
        with open(concat_log, "wb") as log:
            proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=log)
        if proc.returncode != 0:
            raise RuntimeError(
                f"分片拼接失败: {explain_exit_code(proc.returncode)}, "
                f"日志: {concat_log}; 分片仍保留在 {parts_dir.name}")

    shutil.rmtree(parts_dir, ignore_errors=True)
    if progress_cb is not None:
        progress_cb(100)
