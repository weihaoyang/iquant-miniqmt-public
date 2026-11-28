# coding=utf-8
"""Real fill/deal verification on the broker's SIMULATED account (type 6).

Industry practice: prove the fill path in simulation before touching real
money.  Uses a marketable A-share order (best-five-level immediate-or-cancel),
then reads the resulting deal row and order status from the external client.
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_runtime.infrastructure.qmt_transport.native_client import NativeMiniQmtClient  # noqa: E402

SIM_ACCOUNT = os.environ.get("QMT_SIM_ACCOUNT", "ACCOUNT_SIM")
SIM_TYPE = 6
CODE = "600000.SH"
OUT = r"<EVIDENCE_DIR>\verify_sim_fill.json"


def already_proven() -> bool:
    """Once a real fill is captured, later cron runs must not place more orders."""
    try:
        data = json.load(open(OUT, encoding="utf-8"))
    except Exception:
        return False
    deal = data.get("deal")
    return bool(deal and (deal.get("traded_volume") or 0) > 0)


def main() -> int:
    if already_proven():
        print("real fill already captured in %s; nothing to do" % OUT)
        return 0
    c = NativeMiniQmtClient(account=SIM_ACCOUNT, account_type=SIM_TYPE).connect()
    out = {"account": SIM_ACCOUNT, "account_type": SIM_TYPE, "code": CODE}
    try:
        c.subscribe()
        out["asset_before"] = c.account_info()
        out["deals_before"] = len(c.deals())
        out["orders_before"] = len(c.orders())

        seen_before = {str(r.get("order_sysid")) for r in c.orders()}
        k = c._xtconstant
        seq = c._trader.order_stock_async(
            c._account_obj, CODE, k.STOCK_BUY, 100,
            k.FIX_PRICE, 11.0, "sim-fill", "")
        out["market_order_seq"] = seq
        print("marketable sim order seq=%r" % (seq,), flush=True)

        deal = None
        order = None
        deadline = time.time() + 15
        while time.time() < deadline:
            deals = c.deals()
            if deals:
                deal = deals[-1]
            rows = c.orders()
            mine = [r for r in rows if r["code"] == CODE
                    and str(r.get("order_sysid")) not in seen_before]
            if mine:
                order = mine[-1]
            if deal and order and order["status"] in (55, 56):
                break
            if order and order.get("status_msg"):
                break       # broker gave a definitive reason (e.g. closed)
            time.sleep(0.3)

        out["deal"] = deal
        out["order"] = order
        out["deals_after"] = len(c.deals())
        out["asset_after"] = c.account_info()
        out["ipo_data"] = c.ipo_data(4)
        out["new_purchase_limit"] = c.new_purchase_limit(4)
    finally:
        c.stop()

    out["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
    return 0 if out.get("deal") else 2


if __name__ == "__main__":
    raise SystemExit(main())
