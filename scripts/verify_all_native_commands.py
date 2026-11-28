# coding=utf-8
"""Exercise every native command from a plain external process.

Covers queries (account, positions, orders, deals, account infos/status), buy,
sell, cancel and status waiting.  Every test order is cancelled in a finally
block so the account is left clean even if a step fails.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_runtime.infrastructure.qmt_transport.native_client import NativeMiniQmtClient  # noqa: E402

ACCOUNT = os.environ.get("QMT_STOCK_ACCOUNT", "ACCOUNT_STOCK")
OUT = r"<EVIDENCE_DIR>\verify_all_native_commands.json"
LIMIT_UP_FACTOR = 1.05           # sell above market: accepted, never filled


def guarded(fn, timeout=5.0):
    box = {}

    def run():
        try:
            box["v"] = fn()
        except Exception as exc:  # noqa: BLE001
            box["e"] = repr(exc)

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        return {"hang": True, "timeout_s": timeout}
    if "e" in box:
        return {"error": box["e"]}
    return {"ok": True, "value": box.get("v")}


def main() -> int:
    result = {"account": ACCOUNT, "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    c = NativeMiniQmtClient(account=ACCOUNT).connect()
    result["connect"] = "ok"

    # ---- every query surface ----------------------------------------------
    result["account_info"] = c.account_info()
    pos = c.positions()
    result["positions"] = {"count": len(pos), "sample": pos[:2]}
    ords = c.orders()
    result["orders"] = {"count": len(ords)}
    deals = c.deals()
    result["deals"] = {"count": len(deals), "rows": deals[:3]}
    infos = c.account_infos()
    result["account_infos"] = {"count": len(infos), "sample": infos[:2]}
    status = c.account_status()
    result["account_status"] = {"count": len(status), "sample": status[:2]}
    # IPO service is off-line outside sessions; never let it block the rest
    result["query_ipo_data"] = guarded(lambda: c._trader.query_ipo_data())
    result["query_new_purchase_limit"] = guarded(
        lambda: c._trader.query_new_purchase_limit(c._account_obj))

    before = {r["order_sysid"] for r in c.orders()}
    submitted = []

    def new_order():
        rows = c.orders()
        for r in rows:
            if r["order_sysid"] not in before:
                return r
        return None

    try:
        # ---- buy ----------------------------------------------------------
        t0 = time.perf_counter()
        seq_buy = c.buy("600519.SH", 100, 0.01)
        result["buy"] = {"seq": seq_buy, "ms": round((time.perf_counter() - t0) * 1000, 2)}
        time.sleep(0.7)
        buy = new_order()
        result["buy"]["order"] = buy
        if buy:
            submitted.append(buy["order_sysid"])

        # ---- sell an owned position at an unfillable price ----------------
        owned = next((p for p in pos if p.get("volume", 0) >= 100), None)
        if owned:
            price = round(float(owned.get("market_value", 0) or 0)
                          / float(owned["volume"]) * LIMIT_UP_FACTOR, 2) or 11.0
            t0 = time.perf_counter()
            seq_sell = c.sell(owned["code"], 100, price)
            result["sell"] = {"code": owned["code"], "price": price,
                              "seq": seq_sell,
                              "ms": round((time.perf_counter() - t0) * 1000, 2)}
            time.sleep(0.7)
            sell = new_order()
            result["sell"]["order"] = sell
            if sell:
                submitted.append(sell["order_sysid"])
        else:
            result["sell"] = {"skipped": "no owned position >= 100 shares"}

        # ---- cancel + wait for both ---------------------------------------
        result["cancels"] = []
        for sysid in submitted:
            rc = c.cancel(sysid, "600519.SH")
            final = c.wait(sysid, 54, timeout=8)
            result["cancels"].append({"sysid": sysid, "rc": rc,
                                      "status_after": (final or {}).get("status")})
    finally:
        # guarantee cleanup even on exception
        for sysid in submitted:
            try:
                row = next((r for r in c.orders() if r["order_sysid"] == sysid), None)
                if row and row["status"] != 54:
                    c.cancel(sysid, "600519.SH")
            except Exception:
                pass

    result["latency_ms"] = c.latency(20)
    result["orders_after"] = len(c.orders())
    result["live_orders_after"] = len([r for r in c.orders() if r["status"] == 50])
    result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps({k: result[k] for k in (
        "connect", "positions", "deals", "buy", "sell", "cancels",
        "latency_ms", "live_orders_after")}, ensure_ascii=False, indent=2))
    c.stop()
    return 0 if result["live_orders_after"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
