# coding=utf-8
"""Native miniQMT end-to-end proof: plain external process, no strategy, no GUI.

Uses the xtquant package shipped with the installation against the running
terminal's queue server (``<root>\\userdata``).  Requires the account to be
logged in, and the module entitlement ``mdl_auth_xtquant_no_pid_check`` in
``config\\modules.lua`` (otherwise ``COrderServiceQuantAdaptor`` rejects foreign
pids with ``illegal pid <n>``).

Writes ``artifacts/current/qmt_bridge/verify_native_e2e.json``.
"""
from __future__ import annotations

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from quant_runtime.infrastructure.qmt_transport import native_xtquant as nx  # noqa: E402

ROOT = nx.resolve_root()
USERDATA = nx.userdata_dir(ROOT)
OUT = r"<EVIDENCE_DIR>\verify_native_e2e.json"
ACCOUNT = os.environ.get("QMT_STOCK_ACCOUNT", "ACCOUNT_STOCK")

sys.path.insert(0, nx.site_packages(ROOT))
from xtquant import xtconstant  # noqa: E402
from xtquant.xttrader import XtQuantTrader, XtQuantTraderCallback  # noqa: E402
from xtquant.xttype import StockAccount  # noqa: E402

CANCELLED = (53, 54)          # 部撤 / 已撤


def say(*a):
    print(*a, flush=True)


class Recorder(XtQuantTraderCallback):
    def __init__(self):
        self.events = []
        self.async_resp = {}

    def on_order_stock_async_response(self, response):
        oid = getattr(response, "order_id", None)
        self.async_resp["order_id"] = oid
        self.async_resp["error_id"] = getattr(response, "error_id", None)
        self.async_resp["error_msg"] = getattr(response, "error_msg", None)
        self.events.append(("async_order", oid, self.async_resp["error_msg"]))

    def on_cancel_order_stock_async_response(self, response):
        self.events.append(("async_cancel", getattr(response, "order_id", None),
                            getattr(response, "error_msg", None)))

    def on_stock_order(self, order):
        self.events.append(("order", getattr(order, "order_sysid", None),
                            getattr(order, "order_status", None)))

    def on_stock_trade(self, trade):
        self.events.append(("trade", getattr(trade, "order_sysid", None), None))

    def on_order_error(self, err):
        self.events.append(("order_error", getattr(err, "error_id", None),
                            getattr(err, "error_msg", None)))

    def on_cancel_error(self, err):
        self.events.append(("cancel_error", getattr(err, "error_id", None),
                            getattr(err, "error_msg", None)))


def pick(obj, *names):
    for n in names:
        try:
            v = getattr(obj, n)
        except Exception:
            continue
        if v is not None:
            return v
    return None


def main() -> int:
    session = nx.new_session()
    rec = Recorder()
    trader = XtQuantTrader(USERDATA, session)
    trader.register_callback(rec)
    trader.start()

    t0 = time.perf_counter()
    rc = -1
    for _ in range(20):
        rc = trader.connect()
        if rc == 0:
            break
        time.sleep(0.5)
    connect_ms = (time.perf_counter() - t0) * 1000
    say("connect() = %s in %.0f ms (session %d)" % (rc, connect_ms, session))
    if rc != 0:
        return 2

    acc = StockAccount(ACCOUNT, "STOCK")
    result = {"account": ACCOUNT, "session": session,
              "connect_ms": round(connect_ms, 1),
              "transport": "native xtquant over up_queue_xtquant"}
    say("subscribe() -> %r" % (trader.subscribe(acc),))
    time.sleep(0.8)

    t0 = time.perf_counter()
    asset = trader.query_stock_asset(acc)
    dt = (time.perf_counter() - t0) * 1000
    result["asset"] = {"ms": round(dt, 1),
                       "cash": pick(asset, "cash"),
                       "total_asset": pick(asset, "total_asset"),
                       "market_value": pick(asset, "market_value")}
    say("asset     %6.1f ms cash=%s total=%s"
        % (dt, result["asset"]["cash"], result["asset"]["total_asset"]))

    t0 = time.perf_counter()
    pos = trader.query_stock_positions(acc) or []
    dt = (time.perf_counter() - t0) * 1000
    result["positions"] = {
        "count": len(pos), "ms": round(dt, 1),
        "samples": [{"code": pick(p, "stock_code"), "volume": pick(p, "volume"),
                     "value": pick(p, "market_value")} for p in pos[:3]]}
    say("positions %6.1f ms %d rows" % (dt, len(pos)))

    t0 = time.perf_counter()
    before = trader.query_stock_orders(acc) or []
    dt = (time.perf_counter() - t0) * 1000
    result["orders_before"] = {"count": len(before), "ms": round(dt, 1)}
    say("orders    %6.1f ms %d rows" % (dt, len(before)))

    # ---- submit (async: the sync variant waits for a reply this server
    #      delivers through the async-response push instead) ----------------
    t0 = time.perf_counter()
    seq = trader.order_stock_async(acc, "600519.SH", xtconstant.STOCK_BUY, 100,
                                   xtconstant.FIX_PRICE, 0.01, "native-e2e", "")
    submit_ms = (time.perf_counter() - t0) * 1000
    say("order_stock_async %.1f ms -> seq %r" % (submit_ms, seq))
    result["submit"] = {"ms": round(submit_ms, 1), "seq": seq}
    if seq is None or seq < 0:
        json.dump(result, open(OUT, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2, default=str)
        return 3

    target = None
    before_ids = {str(pick(r, "order_sysid")) for r in before}
    deadline = time.time() + 10
    while time.time() < deadline:
        rows = trader.query_stock_orders(acc) or []
        mine = [r for r in rows
                if str(pick(r, "order_sysid")) not in before_ids
                and pick(r, "stock_code") == "600519.SH"]
        if mine:
            target = mine[-1]
            break
        time.sleep(0.3)
    if target is None:
        say("order not visible")
        json.dump(result, open(OUT, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2, default=str)
        return 4

    sysid = str(pick(target, "order_sysid"))
    result["order"] = {"order_sysid": sysid,
                       "stock_code": pick(target, "stock_code"),
                       "order_type": pick(target, "order_type"),
                       "price": pick(target, "price"),
                       "volume": pick(target, "order_volume"),
                       "status": pick(target, "order_status")}
    say("order     sysid=%s status=%s %s %s@%s"
        % (sysid, result["order"]["status"], result["order"]["stock_code"],
           result["order"]["volume"], result["order"]["price"]))

    # ---- cancel by broker id ---------------------------------------------
    t0 = time.perf_counter()
    rc_cancel = trader.cancel_order_stock_sysid(acc, xtconstant.SH_MARKET, sysid)
    cancel_ms = (time.perf_counter() - t0) * 1000
    say("cancel    %6.1f ms -> %r" % (cancel_ms, rc_cancel))
    result["cancel"] = {"ms": round(cancel_ms, 1), "rc": rc_cancel}

    final = None
    deadline = time.time() + 10
    while time.time() < deadline:
        for r in trader.query_stock_orders(acc) or []:
            if str(pick(r, "order_sysid")) == sysid:
                final = r
        if final is not None and pick(final, "order_status") in CANCELLED:
            break
        time.sleep(0.3)
    if final is not None:
        result["order_after_cancel"] = {"order_sysid": sysid,
                                        "status": pick(final, "order_status"),
                                        "traded_volume": pick(final, "traded_volume")}
        say("after     sysid=%s status=%s traded=%s"
            % (sysid, result["order_after_cancel"]["status"],
               result["order_after_cancel"]["traded_volume"]))

    samples = []
    for _ in range(20):
        t0 = time.perf_counter()
        trader.query_stock_asset(acc)
        samples.append((time.perf_counter() - t0) * 1000)
    samples.sort()
    result["latency_ms"] = {"n": len(samples), "min": round(samples[0], 1),
                            "p50": round(samples[len(samples) // 2], 1),
                            "max": round(samples[-1], 1)}
    say("latency   n=%d min=%.1f p50=%.1f max=%.1f ms"
        % (len(samples), samples[0], samples[len(samples) // 2], samples[-1]))
    result["callback_events"] = rec.events[-6:]

    ok = (result["asset"]["cash"] is not None
          and result["positions"]["count"] > 0
          and result.get("order") is not None
          and result.get("order_after_cancel", {}).get("status") in CANCELLED)
    result["ok"] = bool(ok)
    result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2, default=str)
    say("written %s ok=%s" % (OUT, ok))
    trader.stop()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
