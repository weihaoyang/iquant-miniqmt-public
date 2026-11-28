# coding=utf-8
"""Measure two different latencies separately:

1. call latency  -- time for order_stock_async() to return (client -> queue)
2. ack latency   -- time until the order appears in query_stock_orders() with
                    status 50 (broker accepted it)

Also measures cancel call and the time to status 54.  Every order is cancelled.
Uses unfillable 0.01 CNY limit buys so nothing trades.
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_runtime.infrastructure.qmt_transport.native_client import NativeMiniQmtClient  # noqa: E402

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "evidence", "verify_order_latency.json")
ACCOUNT = os.environ.get("QMT_STOCK_ACCOUNT", "ACCOUNT_STOCK")


def main() -> int:
    c = NativeMiniQmtClient(account=ACCOUNT).connect()
    c.subscribe()
    result = {"account": ACCOUNT, "rounds": []}
    try:
        for n in range(5):
            before = {r["order_sysid"] for r in c.orders()}
            t0w = time.time()
            t0p = time.perf_counter()
            seq = c.buy("600519.SH", 100, 0.01)
            call_ms = (time.perf_counter() - t0p) * 1000

            target = None
            deadline = t0w + 5
            while time.time() < deadline:
                for row in c.orders():
                    if row["order_sysid"] not in before:
                        target = row
                        break
                if target and target["status"] == 50:
                    break
                time.sleep(0.001)
            ack_ms = (time.perf_counter() - t0p) * 1000

            if not target:
                result["rounds"].append({"call_ms": round(call_ms, 3),
                                         "ack_ms": None, "seq": seq})
                continue

            sysid = target["order_sysid"]
            t1w = time.time()
            t1p = time.perf_counter()
            rc = c.cancel(sysid, "600519.SH")
            cancel_ms = (time.perf_counter() - t1p) * 1000
            deadline = t1w + 5
            while time.time() < deadline:
                row = next((r for r in c.orders()
                            if r["order_sysid"] == sysid), None)
                if row and row["status"] == 54:
                    break
                time.sleep(0.001)
            cancel_ack_ms = (time.perf_counter() - t1p) * 1000
            result["rounds"].append({
                "seq": seq, "sysid": sysid,
                "call_ms": round(call_ms, 3),
                "broker_ack_ms": round(ack_ms, 1),
                "cancel_call_ms": round(cancel_ms, 3),
                "cancel_ack_ms": round(cancel_ack_ms, 1),
                "status": target["status"],
            })
    finally:
        c.stop()

    def stats(key):
        vals = sorted(r[key] for r in result["rounds"] if r.get(key) is not None)
        if not vals:
            return None
        return {"n": len(vals), "min": round(vals[0], 3),
                "p50": round(vals[len(vals) // 2], 3),
                "max": round(vals[-1], 3)}

    result["summary"] = {
        "order_call_ms": stats("call_ms"),
        "broker_ack_ms": stats("broker_ack_ms"),
        "cancel_call_ms": stats("cancel_call_ms"),
        "cancel_ack_ms": stats("cancel_ack_ms"),
    }
    result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
