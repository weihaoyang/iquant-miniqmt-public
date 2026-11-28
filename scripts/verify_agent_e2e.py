# coding=utf-8
"""End-to-end proof against the iQuant in-terminal agent.

Runs from a plain external process (no terminal code, no GUI): it discovers the
agent's port from the heartbeat, then exercises every capability the objective
requires -- account, positions, orders, submit, query, cancel -- and records
real rows plus round-trip latency into ``verify_e2e.json``.

Usage:
    python scripts/verify_agent_e2e.py [--code 600519.SH] [--volume 100]
                                       [--price 0.01] [--account ACCOUNT_STOCK]

A 0.01 CNY buy is used on purpose: it is accepted by the broker (real order)
and can never fill, so the test leaves no position behind once cancelled.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_runtime.infrastructure.qmt_transport.iquant_external_api import (  # noqa: E402
    AGENT_DIR,
    IQuantAgentClient,
    resolve_agent_port,
)

OUT = os.path.join(AGENT_DIR, "verify_e2e.json")
LOG = os.path.join(AGENT_DIR, "verify_e2e.log")

#: order status 54 = 已撤 (cancelled) in the QMT order state machine.
STATUS_CANCELLED = 54
STATUS_LABELS = {48: "未报", 49: "待报", 50: "已报", 51: "已报待撤",
                 52: "部成待撤", 53: "部撤", 54: "已撤", 55: "部成",
                 56: "已成", 57: "废单"}


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def flatten(row: Dict[str, Any], keep: Optional[List[str]] = None) -> Dict[str, Any]:
    if keep is None:
        return row
    return {k: row.get(k) for k in keep if k in row}


def order_ids(rows: List[Dict[str, Any]]) -> set:
    return {str(r.get("m_strOrderSysID") or r.get("m_strOrderID")) for r in rows}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", default="ACCOUNT_STOCK")
    ap.add_argument("--code", default="600519.SH")
    ap.add_argument("--volume", type=int, default=100)
    ap.add_argument("--price", type=float, default=0.01)
    ap.add_argument("--wait", type=float, default=120.0,
                    help="seconds to wait for the agent to start serving")
    args = ap.parse_args()

    log("=" * 64)
    port = resolve_agent_port()
    log("agent port from heartbeat: %d" % port)

    client = IQuantAgentClient(transport="tcp", timeout=15.0)
    result: Dict[str, Any] = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                              "account": args.account, "instrument": args.code,
                              "port": port}

    ping = None
    deadline = time.time() + args.wait
    while time.time() < deadline:
        try:
            ping = client.ping()
            break
        except Exception:
            time.sleep(0.5)
    if not ping:
        log("agent never answered (is the strategy running?)")
        return 2
    log("ping ok reqid=%s" % ping.get("reqid"))
    result["ping"] = ping

    # ---- queries -----------------------------------------------------------
    for name, fn, keys in (
            ("account", client.account, ("m_strAccountID", "m_dBalance",
                                         "m_dAvailable", "m_dInstrumentValue")),
            ("positions", client.positions, ("m_strInstrumentID", "m_nVolume",
                                             "m_dMarketValue", "m_dPositionProfit")),
    ):
        t0 = time.perf_counter()
        resp = fn(args.account)
        dt = (time.perf_counter() - t0) * 1000
        rows = resp.get("rows") or []
        log("%-9s %3d rows  %6.1f ms" % (name, len(rows), dt))
        result[name] = {"rows": len(rows), "ms": round(dt, 2),
                        "samples": [flatten(r, keys) for r in rows[:3]]}
        if rows:
            log("          sample: %s" % json.dumps(result[name]["samples"][0],
                                                    ensure_ascii=False))

    before = client.orders(args.account).get("rows") or []
    result["orders_before"] = len(before)
    log("orders before: %d" % len(before))

    # ---- submit ------------------------------------------------------------
    t0 = time.perf_counter()
    resp = client.order(args.code, args.volume, args.price, side="buy",
                        account=args.account)
    submit_ms = (time.perf_counter() - t0) * 1000
    log("submit    %6.1f ms -> %s" % (submit_ms, resp))
    result["submit"] = {"ms": round(submit_ms, 2), "response": resp}
    if not resp.get("ok"):
        with open(OUT, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
        return 3

    # ---- observe the order ------------------------------------------------
    seen = order_ids(before)
    target = None
    for _ in range(20):
        time.sleep(0.25)
        rows = client.orders(args.account).get("rows") or []
        for row in rows:
            if str(row.get("m_strOrderSysID") or row.get("m_strOrderID")) not in seen:
                target = row
                break
        if target:
            break
    if not target:
        log("no new order appeared")
        result["order"] = None
        with open(OUT, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)
        return 4

    oid = str(target.get("m_strOrderSysID") or target.get("m_strOrderID"))
    result["order"] = flatten(target, ("m_strOrderSysID", "m_strAccountID",
                                       "m_strInstrumentID", "m_strInstrumentName",
                                       "m_strOptName", "m_nOpType", "m_dLimitPrice",
                                       "m_nVolumeTotal", "m_nVolumeTraded",
                                       "m_nOrderStatus", "m_strInsertTime",
                                       "m_strOrderStrategyType", "m_strSource"))
    log("order     %s status=%s(%s) vol=%s@%s"
        % (oid, target.get("m_nOrderStatus"),
           STATUS_LABELS.get(target.get("m_nOrderStatus"), "?"),
           target.get("m_nVolumeTotal"), target.get("m_dLimitPrice")))

    # ---- cancel ------------------------------------------------------------
    t0 = time.perf_counter()
    cresp = client.cancel(oid, account=args.account)
    cancel_ms = (time.perf_counter() - t0) * 1000
    log("cancel    %6.1f ms -> %s" % (cancel_ms, cresp))
    result["cancel"] = {"ms": round(cancel_ms, 2), "response": cresp}

    final = None
    for _ in range(24):
        time.sleep(0.25)
        for row in client.orders(args.account).get("rows") or []:
            if str(row.get("m_strOrderSysID") or row.get("m_strOrderID")) == oid:
                final = row
        if final and final.get("m_nOrderStatus") == STATUS_CANCELLED:
            break
    if final:
        result["order_after_cancel"] = flatten(
            final, ("m_strOrderSysID", "m_nOrderStatus", "m_nVolumeTraded",
                    "m_dTradedPrice", "m_strCancelInfo"))
        log("after cancel: status=%s(%s) traded=%s"
            % (final.get("m_nOrderStatus"),
               STATUS_LABELS.get(final.get("m_nOrderStatus"), "?"),
               final.get("m_nVolumeTraded")))

    # ---- latency -----------------------------------------------------------
    samples = []
    for _ in range(20):
        t0 = time.perf_counter()
        client.ping()
        samples.append((time.perf_counter() - t0) * 1000)
    samples.sort()
    result["latency_ms"] = {"n": len(samples), "min": round(samples[0], 2),
                            "p50": round(samples[len(samples) // 2], 2),
                            "max": round(samples[-1], 2)}
    log("latency   n=%d min=%.1f p50=%.1f max=%.1f ms"
        % (len(samples), samples[0], samples[len(samples) // 2], samples[-1]))

    ok = (result.get("account", {}).get("rows", 0) > 0
          and result.get("positions", {}).get("rows", 0) > 0
          and result.get("order") is not None
          and result.get("order_after_cancel", {}).get("m_nOrderStatus")
          == STATUS_CANCELLED)
    result["ok"] = bool(ok)
    result["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    log("written %s  ok=%s" % (OUT, ok))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
