# -*- coding: utf-8 -*-
"""External iQuant trade API CLI (single install -> miniQMT-like access).

Examples::

    python scripts/run_iquant_api.py status            # readiness (native is primary)
    python scripts/run_iquant_api.py account           # native miniQMT, no strategy
    python scripts/run_iquant_api.py positions
    python scripts/run_iquant_api.py orders
    python scripts/run_iquant_api.py deals
    python scripts/run_iquant_api.py buy --code 600519.SH --volume 100 --price 0.01 --wait 5
    python scripts/run_iquant_api.py sell --code 600519.SH --volume 100 --price 1600 --wait 5
    python scripts/run_iquant_api.py cancel --sysid 'ORDER_ID_EXAMPLE' --code 600519.SH
    python scripts/run_iquant_api.py --transport rpc account   # legacy fallback
    python scripts/run_iquant_api.py agent-ping                # legacy in-terminal agent
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_runtime.infrastructure.qmt_transport import iquant_external_api as api


def _print(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _account(args) -> str:
    return str(args.account or os.environ.get("QMT_STOCK_ACCOUNT", "")).strip()


def cmd_status(args) -> int:
    _print(api.readiness(args.root))
    return 0


def cmd_rpc(args, action) -> int:
    client = api.IQuantRpcClient(root=args.root, port=args.port)
    client.connect()
    acct = _account(args)
    rid = client.discover_formula(account_id=acct)
    if not rid:
        raise SystemExit(
            "[iquant] no running strategy formula found on %d -- start the "
            "agent strategy once in 策略交易 (one click); every command then "
            "runs over this RPC at millisecond latency" % args.port)
    if acct:
        client.set_account(acct)
    payload = action(client, acct)
    _print(payload if payload is not None else {"ok": True, "formula": rid})
    return 0


def cmd_discover(args) -> int:
    client = api.IQuantRpcClient(root=args.root, port=args.port).connect()
    rid = client.discover_formula(account_id=_account(args))
    if not rid:
        raise SystemExit("[iquant] no running strategy formula found")
    _print({"formula": rid})
    return 0


def cmd_bench(args) -> int:
    client = api.IQuantRpcClient(root=args.root, port=args.port).connect()
    acct = _account(args)
    rid = client.discover_formula(account_id=acct)
    if not rid:
        raise SystemExit("[iquant] no running strategy formula found")
    _print(client.latency_probe(rounds=args.rounds, account_id=acct))
    return 0


def _native_connect(args, NativeMiniQmtClient, acct, atype):
    """Connect, self-healing a dropped account login once if necessary."""
    client = NativeMiniQmtClient(account=acct, account_type=atype,
                                 root=args.root)
    try:
        client.connect()
        client.subscribe()
        if client.healthy():
            time.sleep(0.5)
            return client
        raise ConnectionError("connected but queries returned no asset")
    except Exception as first:                     # noqa: BLE001
        client.stop()
        if getattr(args, "no_self_heal", False):
            raise
        watchdog = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "iquant_ensure_login.py")
        if not os.path.isfile(watchdog):
            raise
        print("[iquant] Connection unhealthy (%r); invoking login watchdog..."
              % first, file=sys.stderr)
        try:
            subprocess.run([sys.executable, "-X", "utf8", watchdog],
                           capture_output=True, text=True, timeout=240)
        except Exception as exc:                    # noqa: BLE001
            print("[iquant] watchdog failed: %r" % exc, file=sys.stderr)
        return client.ensure_connected(attempts=3, delay=1.0)


def cmd_native(args) -> int:
    """Primary path: the terminal's own miniQMT server (no strategy, no GUI)."""
    from quant_runtime.infrastructure.qmt_transport.native_client import (
        NativeMiniQmtClient)

    acct = _account(args) or os.environ.get("QMT_ACCOUNT", "ACCOUNT_STOCK")
    atype = getattr(args, "account_type", "") or "STOCK"
    if str(atype).isdigit():
        atype = int(atype)
    client = _native_connect(args, NativeMiniQmtClient, acct, atype)
    try:
        if args.cmd == "account":
            _print({"ok": True, "asset": client.account_info()})
        elif args.cmd == "positions":
            rows = client.positions()
            _print({"ok": True, "count": len(rows), "positions": rows})
        elif args.cmd == "orders":
            rows = client.orders()
            _print({"ok": True, "count": len(rows), "orders": rows})
        elif args.cmd == "deals":
            rows = client.deals()
            _print({"ok": True, "count": len(rows), "deals": rows})
        elif args.cmd == "credit":
            _print({"ok": True, "credit": client.credit()})
        elif args.cmd == "ipo":
            _print({"ok": True,
                    "ipo_data": client.ipo_data(),
                    "new_purchase_limit": client.new_purchase_limit()})
        elif args.cmd == "account-status":
            rows = client.account_status()
            _print({"ok": True, "count": len(rows), "accounts": rows})
        elif args.cmd == "account-infos":
            rows = client.account_infos()
            _print({"ok": True, "count": len(rows), "accounts": rows})
        elif args.cmd in ("buy", "sell"):
            before = {r["order_sysid"] for r in client.orders()}
            side = args.cmd
            key = args.key or ("%s-%s-%s-%s-%d" % (
                side, args.code, args.volume, args.price, int(time.time() // 60)))
            sub = client.order_once(args.code, args.volume, side, args.price,
                                    key=key)
            seq = sub.get("seq")
            out = {"ok": sub["ok"], "seq": seq, "side": side,
                   "code": args.code, "volume": args.volume, "price": args.price,
                   "key": key, "duplicate": sub.get("duplicate", False),
                   "order_sysid": sub.get("order_sysid")}
            if args.wait > 0:
                target = None
                deadline = time.time() + args.wait
                while time.time() < deadline:
                    for r in client.orders():
                        if r["order_sysid"] not in before:
                            target = r
                            break
                    if target:
                        break
                    time.sleep(0.01)
                out["order"] = target
            _print(out)
        elif args.cmd == "cancel":
            sysid = getattr(args, "sysid", None)
            if sysid:
                rc = client.cancel(sysid, getattr(args, "code", ""))
            else:
                rc = client.cancel_by_id(args.order_id)
            _print({"ok": rc == 0, "rc": rc,
                    "sysid": sysid, "order_id": None if sysid else args.order_id})
        else:
            raise SystemExit("[iquant] unhandled native command %r" % args.cmd)
    finally:
        client.stop()
    return 0


def cmd_agent(args) -> int:
    """Every trading command routed through the in-terminal agent.

    The agent binds an ephemeral port and publishes it in the heartbeat, so the
    client always follows the live instance instead of a fixed port.
    """
    client = api.IQuantAgentClient(transport="tcp")
    acct = _account(args)
    try:
        if args.cmd == "agent-ping":
            _print(client.ping())
        elif args.cmd == "agent-account":
            _print(client.account(acct))
        elif args.cmd == "agent-positions":
            _print(client.positions(acct))
        elif args.cmd == "agent-orders":
            _print(client.orders(acct))
        elif args.cmd == "agent-deals":
            _print(client.deals(acct))
        elif args.cmd == "agent-last-order":
            _print(client.last_order_id(acct))
        elif args.cmd in ("agent-buy", "agent-sell"):
            _print(client.order(args.code, args.volume, args.price,
                                side=args.cmd.split("-")[1], account=acct,
                                price_type=args.price_type))
        elif args.cmd == "agent-cancel":
            _print(client.cancel(args.order_id, account=acct,
                                 account_type=args.account_type))
        else:
            raise SystemExit("[iquant] unhandled agent command %r" % args.cmd)
    except api.IQuantApiError as exc:
        raise SystemExit(
            "[iquant] %s\n  the agent strategy must be running in the terminal "
            "(python\\NAUTILUS_QMT_ENTRY.py) and, outside trading hours, be "
            "inside its serving window" % exc)
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=os.environ.get("QMT_IQUANT_ROOT",
                                                    api.DEFAULT_IQUANT_ROOT))
    p.add_argument("--port", type=int, default=api.RPC_PORT_TERMINAL)
    p.add_argument("--account", default="", help="$QMT_STOCK_ACCOUNT")
    p.add_argument("--account-type", default="",
                   help="numeric broker type (3=credit, 6=sim) or STOCK/CREDIT")
    p.add_argument("--transport", choices=("native", "rpc", "agent"),
                   default="native",
                   help="native = terminal miniQMT server (default); "
                        "rpc/agent = legacy fallbacks")
    p.add_argument("--no-self-heal", action="store_true",
                   help="do not invoke the login watchdog on connection failure")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="transport readiness (read-only)")
    sub.add_parser("schema", help="machine-readable capability schema for AI callers")
    sub.add_parser("discover", help="find the running strategy formula id")
    b = sub.add_parser("bench", help="RPC round-trip latency on the live formula")
    b.add_argument("--rounds", type=int, default=10)
    sub.add_parser("account", help="account detail via gettradedetail")
    sub.add_parser("positions", help="positions via gettradedetail")
    sub.add_parser("orders", help="orders via gettradedetail")
    sub.add_parser("deals", help="deals via gettradedetail")
    sub.add_parser("credit", help="broker credit/margin surfaces (native)")
    sub.add_parser("ipo", help="IPO / new-purchase queries (native, guarded)")
    sub.add_parser("account-status", help="broker account status (native)")
    sub.add_parser("account-infos", help="broker account list (native)")

    for name in ("buy", "sell"):
        q = sub.add_parser(name)
        q.add_argument("--code", required=True)
        q.add_argument("--volume", type=int, required=True)
        q.add_argument("--price", type=float, default=0.0)
        q.add_argument("--price-type", type=int, default=api.PR_TYPE_FIX)
        q.add_argument("--wait", type=float, default=0.0,
                       help="seconds to wait for the order to become visible")
        q.add_argument("--key", default="",
                       help="idempotency key: repeated calls will not double-order")

    qc = sub.add_parser("cancel")
    qc.add_argument("--order-id", type=int, default=0)
    qc.add_argument("--sysid", default="", help="broker order id (native)")
    qc.add_argument("--code", default="", help="instrument, for market inference")

    sub.add_parser("agent-ping", help="probe the in-terminal agent strategy")
    sub.add_parser("agent-account", help="account via the in-terminal agent")
    sub.add_parser("agent-positions", help="positions via the in-terminal agent")
    sub.add_parser("agent-orders", help="orders via the in-terminal agent")
    sub.add_parser("agent-deals", help="deals via the in-terminal agent")
    sub.add_parser("agent-last-order", help="newest order id via the agent")
    for name in ("agent-buy", "agent-sell"):
        q = sub.add_parser(name)
        q.add_argument("--code", required=True)
        q.add_argument("--volume", type=int, required=True)
        q.add_argument("--price", type=float, default=0.0)
        q.add_argument("--price-type", type=int, default=api.PR_TYPE_FIX)
    qa = sub.add_parser("agent-cancel", help="cancel an order via the agent")
    qa.add_argument("--order-id", required=True)
    qa.add_argument("--account-type", default="stock")

    args = p.parse_args()

    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "schema":
        _print(api.describe_api(args.root))
        return 0
    if args.cmd == "discover":
        return cmd_discover(args)
    if args.cmd == "bench":
        return cmd_bench(args)

    if args.cmd.startswith("agent-"):
        return cmd_agent(args)

    if args.transport == "native" and args.cmd in (
            "account", "positions", "orders", "deals", "credit", "ipo",
            "account-status", "account-infos", "buy", "sell", "cancel"):
        return cmd_native(args)

    if args.cmd == "account":
        return cmd_rpc(args, lambda c, a: c.trade_detail(a, "account"))
    if args.cmd == "positions":
        return cmd_rpc(args, lambda c, a: c.trade_detail(a, "position"))
    if args.cmd == "orders":
        return cmd_rpc(args, lambda c, a: c.trade_detail(a, "order"))
    if args.cmd == "deals":
        return cmd_rpc(args, lambda c, a: c.trade_detail(a, "deal"))
    if args.cmd == "buy":
        return cmd_rpc(args, lambda c, a: c.buy(a, args.code, args.volume,
                                               args.price, args.price_type))
    if args.cmd == "sell":
        return cmd_rpc(args, lambda c, a: c.sell(a, args.code, args.volume,
                                                args.price, args.price_type))
    if args.cmd == "cancel":
        return cmd_rpc(args, lambda c, a: c.cancel(a, args.order_id))
    raise SystemExit("unknown command")


if __name__ == "__main__":
    raise SystemExit(main())
