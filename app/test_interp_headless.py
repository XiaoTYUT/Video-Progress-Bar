# -*- coding: utf-8 -*-
"""无头集成测试: 走 Bridge.startInterp 全链路验证插帧功能。

用法: python app/test_interp_headless.py [源视频路径]
不带参数时使用内置小视频。测试完成自动退出, 退出码 0 = 通过。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QTimer

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from backend import Bridge  # noqa: E402

SRC = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(
    r"E:\video\shiwen\f4be625099ab253402baea755fbdef12.mp4")
OUT_DIR = Path(tempfile.mkdtemp(prefix="interp_gui_test_"))


def main() -> int:
    app = QCoreApplication(sys.argv)
    bridge = Bridge(app)   # 持有引用并以 app 为父, 生命周期一致

    result = {"code": 1}

    def on_log(line: str) -> None:
        print("[log]", line)

    def on_finished(ok: bool, message: str, outputs: list) -> None:
        print("[finished]", ok, message, outputs)
        ok_files = [p for p in outputs if Path(p).exists()]
        if ok and len(ok_files) == len(outputs) and len(outputs) == 1:
            import video_interp
            fps = video_interp.probe_fps(ok_files[0])
            print(f"[check] 输出帧率 = {fps:g}")
            result["code"] = 0 if abs(fps - 60) < 0.6 else 2
        app.quit()

    bridge.interpLog.connect(on_log)
    bridge.interpFinished.connect(on_finished)

    print(f"[test] rifeAvailable = {bridge.rifeAvailable()}")
    print(f"[test] 源文件: {SRC}")
    print(f"[test] 输出目录: {OUT_DIR}")

    QTimer.singleShot(0, lambda: bridge.startInterp(
        [str(SRC)], {"fps": "60", "engine": "auto",
                     "keepOriginal": True, "outDir": str(OUT_DIR)}))
    # 10 分钟超时保护
    QTimer.singleShot(600_000, lambda: (print("[timeout]"), app.exit(3)))
    app.exec()
    return result["code"]


if __name__ == "__main__":
    raise SystemExit(main())
