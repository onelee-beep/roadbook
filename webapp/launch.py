# -*- coding: utf-8 -*-
"""roadbook-dev 无控制台启动入口（pythonw 运行）。
唤醒 WSL/容器 → 等 /api/books 真 200 → 开 Chrome --app 独立窗。逻辑照万卷书 launch.py。
"""
import os
import subprocess
import sys
import time
import urllib.request

PORT = 9307
URL = f"http://127.0.0.1:{PORT}/"
PROBE = f"http://127.0.0.1:{PORT}/api/books"
CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"
HERE = os.path.dirname(os.path.abspath(__file__))
HOLD = os.path.join(HERE, "hold_hidden.py")
PYTHONW = r"C:\Users\onele\AppData\Local\Programs\Python\Python312\pythonw.exe"


def probe_ok():
    try:
        with urllib.request.urlopen(PROBE, timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def main():
    # 1) 后台起钉住器（唤醒 WSL + compose up + 藏黑框）
    subprocess.Popen([PYTHONW, HOLD], cwd=HERE, creationflags=0x00000008)
    # 2) 等服务真起床（最多 90 秒，WSL 冷启动可能很慢）
    deadline = time.time() + 90
    while time.time() < deadline:
        if probe_ok():
            break
        time.sleep(1)
    # 3) 开 Chrome 独立窗（即使超时也开，用户可见失败状态而非无反应）
    subprocess.Popen([CHROME, "--app=" + URL, "--window-size=1280,900"])


if __name__ == "__main__":
    main()
