# coding=utf-8
"""Map which native miniQMT calls actually answer on this terminal.

Each call runs in a worker thread with a timeout so a blocking call cannot
hide the rest.  Prints one line per capability and a callback check.
"""
from __future__ import annotations

import os
import sys
import threading
import time

ROOT = r"<IQUANT_ROOT>"
sys.path.insert(0, os.path.join(ROOT, "bin.x64", "Lib", "site-packages"))

from xtquant import xtconstant
from xtquant.xttrader import XtQuantTrader, XtQuantTraderCallback
from xtquant.xttype import StockAccount

ACCOUNT = "ACCOUNT_STOCK"
EVENTS = []


class CB(XtQuantTraderCallback):
    def on_stock_order(self, o):
        EVENTS.append(("order", getattr(o, "order_sysid", None),
                       getattr(o, "order_status", None)))

    def on_stock_trade(self, t):
        EVENTS.append(("trade", getattr(t, "order_sysid", None), None))

    def on_stock_asset(self, a):
        EVENTS.append(("asset", getattr(a, "cash", None), None))

    def on_stock_position(self, p):
        EVENTS.append(("position", getattr(p, "stock_code", None), None))

    def on_order_error(self, e):
        EVENTS.append(("order_error", getattr(e, "error_msg", None), None))

    def on_cancel_error(self, e):
        EVENTS.append(("cancel_error", getattr(e, "error_msg", None), None))


def call(fn, timeout=6.0):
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
        return "HANG"
    if "e" in box:
        return "ERR %s" % box["e"][:90]
    v = box.get("v")
    if isinstance(v, (list, tuple)):
        return "OK list(%d)" % len(v)
    return "OK %r" % (v if not hasattr(v, "__dict__") else type(v).__name__)


def main():
    session = int(time.time()) % 100000000
    tr = XtQuantTrader(os.path.join(ROOT, "userdata"), session)
    tr.register_callback(CB())
    tr.start()
    for _ in range(20):
        if tr.connect() == 0:
            break
        time.sleep(0.5)
    else:
        print("connect failed", flush=True)
        return 2
    acc = StockAccount(ACCOUNT, "STOCK")
    tr.subscribe(acc)
    time.sleep(1.0)
    print("connected session=%d" % session, flush=True)

    tests = [
        ("query_stock_asset", lambda: tr.query_stock_asset(acc)),
        ("query_stock_positions", lambda: tr.query_stock_positions(acc)),
        ("query_stock_orders", lambda: tr.query_stock_orders(acc)),
        ("query_stock_trades", lambda: tr.query_stock_trades(acc)),
        ("query_stock_position(600519)", lambda: tr.query_stock_position(acc, "600519.SH")),
        ("query_account_status", lambda: tr.query_account_status()),
        ("query_account_infos", lambda: tr.query_account_infos()),
        ("query_credit_detail", lambda: tr.query_credit_detail(acc)),
        ("query_credit_assure", lambda: tr.query_credit_assure(acc)),
        ("query_credit_subjects", lambda: tr.query_credit_subjects(acc)),
        ("query_credit_slo_code", lambda: tr.query_credit_slo_code(acc)),
        ("query_ipo_data", lambda: tr.query_ipo_data()),
        ("query_new_purchase_limit", lambda: tr.query_new_purchase_limit(acc)),
        ("query_stk_compacts", lambda: tr.query_stk_compacts(acc)),
        ("query_appointment_info", lambda: tr.query_appointment_info(acc)),
    ]
    for name, fn in tests:
        t0 = time.perf_counter()
        out = call(fn)
        print("%-32s %6.0f ms  %s" % (name, (time.perf_counter() - t0) * 1000, out),
              flush=True)

    # callback check: submit -> status push -> cancel -> status push
    EVENTS.clear()
    seq = tr.order_stock_async(acc, "600519.SH", xtconstant.STOCK_BUY, 100,
                               xtconstant.FIX_PRICE, 0.01, "surface", "")
    print("order_stock_async seq=%r" % (seq,), flush=True)
    time.sleep(2.0)
    sysid = None
    for r in tr.query_stock_orders(acc) or []:
        if getattr(r, "order_remark", "") == "surface":
            sysid = getattr(r, "order_sysid", None)
    print("pushed events after submit:", EVENTS[-4:], flush=True)
    if sysid:
        rc = tr.cancel_order_stock_sysid(acc, xtconstant.SH_MARKET, str(sysid))
        print("cancel %s -> %r" % (sysid, rc), flush=True)
        time.sleep(2.0)
        print("pushed events after cancel:", EVENTS[-4:], flush=True)
    tr.stop()


if __name__ == "__main__":
    main()
