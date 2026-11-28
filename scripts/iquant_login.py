# coding=utf-8
"""CLI-driven iQuant account login (programmatic UI automation, no human click).

The terminal has no login RPC/CLI. This script uses Win32 messages against the
already-running terminal: dismiss popups, open 设置 -> 账号管理 -> 选中登录,
confirm the warning, and verify with the native client that account status == 0.

It is a *login bootstrap*, not a trading path: trading itself stays 100% API.
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes as W
import os
import sys
import time

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

u = ctypes.windll.user32
k = ctypes.windll.kernel32
u.GetWindowThreadProcessId.restype = W.DWORD
k.GetCurrentThreadId.restype = W.DWORD

VK_ESCAPE, VK_RETURN = 0x1B, 0x0D
KEYEVENTF_KEYUP = 0x0002
SW_RESTORE = 9


def windows():
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_int, W.HWND, W.LPARAM)
    def cb(h, _):
        if u.IsWindowVisible(h):
            b = ctypes.create_unicode_buffer(256)
            u.GetWindowTextW(h, b, 256)
            r = W.RECT()
            u.GetWindowRect(h, ctypes.byref(r))
            out.append((h, b.value, (r.left, r.top, r.right, r.bottom)))
        return True

    u.EnumWindows(cb, 0)
    return out


def find(pred):
    for item in windows():
        if pred(item[1], item[2]):
            return item
    return None


def foreground(hwnd):
    fg = u.GetForegroundWindow()
    if fg == hwnd:
        return True
    ft = u.GetWindowThreadProcessId(fg, None)
    tt = u.GetWindowThreadProcessId(hwnd, None)
    cur = k.GetCurrentThreadId()
    attached = []
    for tid in {ft, tt}:
        if tid and tid != cur and u.AttachThreadInput(tid, cur, True):
            attached.append(tid)
    try:
        u.ShowWindow(hwnd, SW_RESTORE)
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
    finally:
        for tid in attached:
            u.AttachThreadInput(tid, cur, False)
    time.sleep(0.25)
    return u.GetForegroundWindow() == hwnd


def click(x, y):
    u.SetCursorPos(int(x), int(y))
    time.sleep(0.12)
    u.mouse_event(0x0002, 0, 0, 0, 0)
    time.sleep(0.06)
    u.mouse_event(0x0004, 0, 0, 0, 0)
    time.sleep(0.35)


def key(vk):
    u.keybd_event(vk, 0, 0, 0)
    time.sleep(0.06)
    u.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    time.sleep(0.35)


def ratio_click(rect, rx, ry):
    left, top, right, bottom = rect
    click(left + (right - left) * rx, top + (bottom - top) * ry)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--wait", type=float, default=60.0)
    args = ap.parse_args()

    # Clear any popup/menu layer left over from previous automation.
    key(VK_ESCAPE)
    key(VK_ESCAPE)

    main_win = find(lambda t, r: "iQuant Terminal" in t)
    if not main_win:
        print("terminal not running")
        return 2
    foreground(main_win[0])
    print("main window:", main_win[0], flush=True)

    # Settings entry is a fixed offset from the top-left of the main window.
    left, top = main_win[2][0], main_win[2][1]
    click(left + 245, top + 22)

    dialog = None
    deadline = time.time() + 15
    while time.time() < deadline:
        dialog = find(lambda t, r: ("设置" in t or "系统设置" in t)
                      and (r[2] - r[0]) > 1000 and (r[3] - r[1]) > 700
                      and r[0] > 200 and r[1] > 200)
        if dialog:
            break
        time.sleep(0.3)
    if not dialog:
        print("settings dialog did not open")
        return 3
    print("settings dialog:", dialog[0], dialog[2], flush=True)
    foreground(dialog[0])

    # 账号管理 tab, then 选中登录 (relative to the settings dialog).
    ratio_click(dialog[2], 0.482, 0.181)
    time.sleep(0.5)
    print("after tab:", [(t, r) for _, t, r in windows()
                         if t in ("设置", "系统设置", "提示")], flush=True)
    ratio_click(dialog[2], 0.925, 0.864)

    # "密码保存在本地…" warning: find it explicitly and press Enter on it.
    time.sleep(1.0)
    warning = find(lambda t, r: ("提示" in t or t == "")
                   and 200 < (r[2] - r[0]) < 1200
                   and 200 < (r[3] - r[1]) < 900)
    print("warning:", warning, flush=True)
    if warning:
        foreground(warning[0])
    key(VK_RETURN)

    # Close settings with its 确定 button.
    time.sleep(1.0)
    ratio_click(dialog[2], 0.814, 0.940)

    # Verify through the native client.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from quant_runtime.infrastructure.qmt_transport.native_client import (
        NativeMiniQmtClient)

    client = NativeMiniQmtClient()
    deadline = time.time() + args.wait
    try:
        while time.time() < deadline:
            try:
                c = client.connect()
                states = [(r["account"], r["status"]) for r in c.account_status()]
                asset = c.account_info()
                if any(s == 0 for _, s in states) and asset and asset.get("cash"):
                    print("OK status:", states, "cash:", asset["cash"], flush=True)
                    c.stop()
                    return 0
                print("waiting, status:", states, flush=True)
                c.stop()
            except Exception as exc:
                print("waiting:", repr(exc)[:120], flush=True)
            time.sleep(2.0)
    finally:
        pass
    print("login verification timed out")
    return 4


if __name__ == "__main__":
    raise SystemExit(main())
