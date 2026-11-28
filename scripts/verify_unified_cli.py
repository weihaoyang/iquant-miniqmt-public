# coding=utf-8
"""End-to-end proof of the single AI entry point (scripts/run_iquant_api.py).

Runs only external subprocesses -- no in-terminal code, no GUI, no strategy --
and writes ``artifacts/current/qmt_bridge/verify_unified_cli.json``.
Every test order is cancelled in a finally block.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

PY = sys.executable
HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(HERE, "run_iquant_api.py")
OUT = r"<EVIDENCE_DIR>\verify_unified_cli.json"


def run(*args):
    proc = subprocess.run(
        [PY, "-X", "utf8", CLI] + list(args),
        capture_output=True, text=True, timeout=120)
    if proc.returncode:
        raise RuntimeError("%s failed: %s" % (args, proc.stderr[:600]))
    return json.loads(proc.stdout)


def main() -> int:
    result = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "entrypoint": "scripts/run_iquant_api.py",
              "transport": "native"}
    try:
        result["status"] = run("status")
        result["account"] = run("account")["asset"]
        result["positions"] = run("positions")["count"]
        result["orders_before"] = run("orders")["count"]
        result["deals"] = run("deals")["count"]
        submitted = []
        try:
            for side, code, price in (("buy", "600519.SH", 0.01),
                                      ("sell", "600726.SH", 4.18)):
                out = run(side, "--code", code, "--volume", "100",
                          "--price", str(price), "--wait", "6")
                order = out.get("order") or {}
                result[side] = {"seq": out["seq"],
                                "order_sysid": order.get("order_sysid"),
                                "status": order.get("status")}
                if order.get("order_sysid"):
                    submitted.append((code, order["order_sysid"]))
        finally:
            result["cancels"] = []
            for code, sysid in submitted:
                rc = run("cancel", "--sysid", sysid, "--code", code)
                result["cancels"].append({"sysid": sysid, "rc": rc["rc"]})
        rows = run("orders")["orders"]
        result["orders_after"] = len(rows)
        result["live_orders_after"] = len([r for r in rows if r["status"] == 50])
    except Exception as exc:  # noqa: BLE001
        result["error"] = repr(exc)

    result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("live_orders_after") == 0 and not result.get("error") else 1


if __name__ == "__main__":
    raise SystemExit(main())
