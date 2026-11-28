# coding=utf-8
"""One-shot setup + self-check for the native iQuant trading API.

    python scripts/setup_native_api.py            # diagnose only
    python scripts/setup_native_api.py --enable   # grant the pid-check
                                                  # entitlement (with backup)

With ``--enable`` the script adds ``mdl_auth_xtquant_no_pid_check = 1`` to
``config\\modules.lua`` and verifies the full path: terminal process, queue
files, native connect, asset query.  Restart the terminal once afterwards.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_runtime.infrastructure.qmt_transport import native_xtquant as nx  # noqa: E402

FLAG = "mdl_auth_xtquant_no_pid_check"
ANCHOR = "mdl_auth_xttrader_strict_connection_check = 1,"


def _modules_lua(root: str) -> str:
    return os.path.join(root, "config", "modules.lua")


def check_flag(root: str) -> dict:
    path = _modules_lua(root)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        return {"path": path, "enabled": False, "error": repr(exc)}
    m = re.search(r"^\s*%s\s*=\s*([01])" % re.escape(FLAG), text, re.M)
    return {"path": path, "enabled": bool(m and m.group(1) == "1"),
            "value": m.group(1) if m else None}


def enable_flag(root: str, flag: dict) -> dict:
    if flag.get("enabled"):
        flag["action"] = "already-enabled"
        return flag
    if "error" in flag:
        return flag
    path = flag["path"]
    backup = path + ".bak-native-api"
    shutil.copy2(path, backup)
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    if FLAG not in text:
        if ANCHOR not in text:
            return dict(flag, action="failed", error="anchor line not found")
        text = text.replace(ANCHOR, ANCHOR + "\n        %s = 1," % FLAG, 1)
    else:
        text = re.sub(r"(%s\s*=\s*)0" % re.escape(FLAG), r"\g<1>1", text)
    with open(path, "w", encoding="utf-8", errors="replace") as fh:
        fh.write(text)
    return dict(check_flag(root), action="enabled", backup=backup)


def terminal_running() -> bool:
    try:
        import subprocess
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "[bool](Get-Process XtItClient -ErrorAction SilentlyContinue)"],
            capture_output=True, text=True, timeout=15)
        return "True" in out.stdout
    except Exception:
        return False


def probe(root: str, account: str) -> dict:
    try:
        sys.path.insert(0, nx.site_packages(root))
        from xtquant.xttrader import XtQuantTrader
        from xtquant.xttype import StockAccount
    except Exception as exc:
        return {"ok": False, "error": "xtquant import failed: %r" % (exc,)}

    t0 = time.perf_counter()
    tr = XtQuantTrader(nx.userdata_dir(root), nx.new_session())
    tr.start()
    rc = -1
    for _ in range(20):
        rc = tr.connect()
        if rc == 0:
            break
        time.sleep(0.5)
    if rc != 0:
        return {"ok": False, "connect": rc,
                "hint": "terminal not logged in, or pid check still active"}
    acc = StockAccount(account, "STOCK")
    tr.subscribe(acc)
    asset = tr.query_stock_asset(acc)
    result = {
        "ok": asset is not None,
        "connect_ms": round((time.perf_counter() - t0) * 1000, 1),
        "cash": getattr(asset, "cash", None),
        "total_asset": getattr(asset, "total_asset", None),
    }
    tr.stop()
    return result


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=nx.DEFAULT_ROOT)
    p.add_argument("--account", default=os.environ.get("QMT_STOCK_ACCOUNT",
                                                       "ACCOUNT_STOCK"))
    p.add_argument("--enable", action="store_true")
    args = p.parse_args()

    report = {"root": args.root, "userdata": nx.userdata_dir(args.root)}
    report["terminal_running"] = terminal_running()
    report["up_queue"] = os.path.isfile(
        os.path.join(nx.userdata_dir(args.root), "up_queue_xtquant"))
    flag = check_flag(args.root)
    if args.enable:
        flag = enable_flag(args.root, flag)
    report["module_flag"] = flag
    report["native_probe"] = probe(args.root, args.account)
    report["ok"] = (report["terminal_running"] and report["up_queue"]
                    and flag.get("enabled") and report["native_probe"].get("ok"))
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
