# coding=utf-8
"""Self-healing login: restore iQuant account login without human clicks.

There is no login RPC in iQuant, so ``iquant_login.py`` drives the existing
settings dialog with Win32 messages. This wrapper only calls it when:

* any broker account reports status != 0 (logged out), and
* there are no live orders (never disturb a working trading session).

It then verifies account status == 0 through the native client.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_runtime.infrastructure.qmt_transport.native_client import NativeMiniQmtClient  # noqa: E402

LOGIN = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "iquant_login.py")


def probe():
    c = NativeMiniQmtClient().connect()
    try:
        c.subscribe()
        states = [(r["account"], r["status"]) for r in c.account_status()]
        live = [r["order_sysid"] for r in c.orders() if r["status"] == 50]
        asset = c.account_info()
    finally:
        c.stop()
    return states, live, asset


def terminal_running() -> bool:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "[bool](Get-Process XtItClient -ErrorAction SilentlyContinue)"],
            capture_output=True, text=True, timeout=15)
        return "True" in out.stdout
    except Exception:
        return False


def start_terminal() -> None:
    exe = os.path.join(nx.resolve_root(), "bin.x64", "XtItClient.exe")
    if not os.path.isfile(exe):
        raise RuntimeError("XtItClient.exe not found under %s" % exe)
    subprocess.Popen([exe, "reboot"],
                     cwd=os.path.dirname(exe),
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
    time.sleep(90)          # auto-login + autorun need a moment


def main() -> int:
    if not terminal_running():
        print("terminal process missing; relaunching", flush=True)
        start_terminal()
    states, live, asset = probe()
    print("status:", states, "live orders:", live, flush=True)
    if all(s == 0 for _, s in states) and asset and asset.get("cash"):
        print("already logged in")
        return 0
    if live:
        print("logged out but live orders exist -- refusing to touch the UI")
        return 3

    print("accounts not ready; invoking CLI login", flush=True)
    proc = subprocess.run([sys.executable, "-X", "utf8", LOGIN, "--wait", "60"],
                          capture_output=True, text=True, timeout=180)
    print(proc.stdout[-2000:])
    if proc.returncode:
        print("login script failed:", proc.stderr[-1000:])
        return proc.returncode

    deadline = time.time() + 30
    while time.time() < deadline:
        states, live, asset = probe()
        if all(s == 0 for _, s in states) and asset and asset.get("cash"):
            print("restored:", states, "cash:", asset["cash"], flush=True)
            return 0
        time.sleep(2)
    print("login did not restore account status", flush=True)
    return 4


if __name__ == "__main__":
    raise SystemExit(main())
