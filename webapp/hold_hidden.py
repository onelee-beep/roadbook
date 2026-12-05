# -*- coding: utf-8 -*-
"""roadbook-dev 后台钉住器：唤醒 WSL → 起容器 → 隐藏派生黑框。
由 launch.py 以 pythonw 调起，自身无窗口。逻辑照万卷书 hold_hidden.py。
"""
import subprocess
import sys
import time

import psutil
import win32gui
import win32con

COMPOSE_DIR = "/mnt/f/Products/roadbook/webapp"
MARK = "RB-Dev-Hold"


def compose_up():
    cmd = (
        'wsl.exe -d Ubuntu22 --exec bash -lc '
        f'"cd {COMPOSE_DIR} && docker compose -f docker-compose.dev.yml up -d; exec sleep 3600"'
    )
    return subprocess.Popen(cmd, shell=True)


def hide_tree(root_pid, seconds=5.0):
    """持续隐藏 root 进程树派生的所有控制台窗口（wsl.exe/conhost 自建窗口）"""
    end = time.time() + seconds
    while time.time() < end:
        try:
            pids = {root_pid}
            try:
                for c in psutil.Process(root_pid).children(recursive=True):
                    pids.add(c.pid)
            except psutil.Error:
                pass
            console_titles = []

            def cb(hwnd, _):
                if not win32gui.IsWindowVisible(hwnd):
                    return
                t = win32gui.GetWindowText(hwnd)
                if not t:
                    return
                try:
                    wpid = win32gui.GetWindowThreadProcessId(hwnd)[1]
                except Exception:
                    return
                if wpid not in pids:
                    return
                cls = win32gui.GetClassName(hwnd)
                if cls in ("ConsoleWindowClass",):
                    console_titles.append(t)
                    win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
            try:
                win32gui.EnumWindows(cb, None)
            except Exception:
                pass
        except Exception:
            pass
        time.sleep(0.5)


def main():
    proc = compose_up()
    hide_tree(proc.pid)


if __name__ == "__main__":
    main()
