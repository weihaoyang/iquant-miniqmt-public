"""Direct miniQMT 一般下单 CLI (reverse-engineered iQuant order interface).

Read-only probes and order placement against the local miniQMT order
transport -- the shared-memory queue pair ``up_queue_xtquant`` /
``down_queue_<session>`` served by the terminal's ``XtQuantServer``, using the
REAL native xtquant package shipped with the iQuant install. No ZMQ bridge,
no iQuant strategy involved.

Examples (run from the repository root; env vars from .env.local):

    python scripts/run_miniquant_order.py queue
    python scripts/run_miniquant_order.py probe
    python scripts/run_miniquant_order.py snapshot
    python scripts/run_miniquant_order.py orders
    python scripts/run_miniquant_order.py buy  --code 600519.SH --volume 100 --price 1500.00
    python scripts/run_miniquant_order.py sell --code 600519.SH --volume 100 --price 1500.00 --price-type LATEST_PRICE
    python scripts/run_miniquant_order.py cancel --order-id 123
    python scripts/run_miniquant_order.py watch --seconds 60
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_runtime.infrastructure.qmt_transport import miniqmt_direct as mq


def _load_env() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv(str(ROOT / ".env.local"))
    except Exception:
        pass


def _print_json(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _make_trader(args) -> mq.MiniQmtDirectTrader:
    return mq.MiniQmtDirectTrader(
        account_id=str(getattr(args, "account", "") or os.environ.get("QMT_STOCK_ACCOUNT", "")),
        account_type=os.environ.get("QMT_ACCOUNT_TYPE", "STOCK"),
        session=os.environ.get("MINIQMT_SESSION_ID"),
        strategy_name=str(getattr(args, "strategy", "") or ""),
        userdata=str(getattr(args, "userdata", "") or ""),
    )


def _connect(args, trader) -> None:
    # The trade transport is the shared-memory queue pair, not a TCP port.
    # Report what the environment is missing before the native 3 s timeout
    # turns into a bare -1.
    report = mq.activation_report(trader.userdata, trader.session)
    if report["verdict"] != "transport_looks_usable":
        print(
            "[miniqmt] transport check: %s (cursors=%s)"
            % (report["verdict"], report.get("cursors")),
            file=sys.stderr,
        )
    try:
        code = trader.connect(timeout=float(args.timeout))
    except mq.MiniQmtDirectError as exc:
        raise SystemExit(
            "[miniqmt] %s -- the terminal-side XtQuantServer must be running "
            "for this userdata dir (see activation_report)" % exc
        )
    print("[miniqmt] connected code=%s account=%s" % (code, trader.account_id))


def cmd_queue(args) -> int:
    """Print the shared-memory transport state (no connect, read-only)."""
    _load_env()
    userdata = str(getattr(args, "userdata", "") or "") or mq.resolve_userdata_mini()
    session = os.environ.get("MINIQMT_SESSION_ID") or "miniqmt-direct"
    report = mq.activation_report(userdata, session)
    _print_json(report)
    return 0


def cmd_probe(args) -> int:
    _load_env()
    root = mq.resolve_iquant_root()
    print("[miniqmt] install root:", root)
    print("[miniqmt] userdata   :", mq.resolve_userdata_mini(root))
    for label, port in (
        ("trade (order socket server)", mq.TRADE_PORT),
        ("xtdata (market data)", mq.DATA_PORT),
        ("quotecenter (internal)", mq.QUOTECENTER_PORT),
    ):
        open_ = mq.trade_port_open(port=port, timeout=1.5)
        print("[miniqmt] port %-5d %-32s %s" % (port, label, "OPEN" if open_ else "closed"))
    trader = _make_trader(args)
    _connect(args, trader)
    try:
        infos = trader.query_account_infos()
        _print_json({"account_infos": infos})
        status = trader.query_account_status()
        _print_json({"account_status": status})
    finally:
        trader.close()
    return 0


def cmd_snapshot(args) -> int:
    _load_env()
    trader = _make_trader(args)
    _connect(args, trader)
    try:
        _print_json(trader.snapshot())
    finally:
        trader.close()
    return 0


def cmd_orders(args) -> int:
    _load_env()
    trader = _make_trader(args)
    _connect(args, trader)
    try:
        _print_json({"orders": trader.query_orders(cancelable_only=args.cancelable_only)})
    finally:
        trader.close()
    return 0


def cmd_trades(args) -> int:
    _load_env()
    trader = _make_trader(args)
    _connect(args, trader)
    try:
        _print_json({"trades": trader.query_trades()})
    finally:
        trader.close()
    return 0


def _cmd_place(args, side: str) -> int:
    _load_env()
    if not str(args.code or "").strip():
        raise SystemExit("--code is required (e.g. 600519.SH)")
    if int(args.volume) <= 0:
        raise SystemExit("--volume must be positive")
    trader = _make_trader(args)
    _connect(args, trader)
    try:
        order_id = trader.order_stock(
            stock_code=str(args.code).strip(),
            side=side,
            volume=int(args.volume),
            price=float(args.price or 0.0),
            price_type=args.price_type,
            strategy_name=str(args.strategy or ""),
            order_remark=str(args.remark or ""),
        )
        print("[miniqmt] %s %s volume=%s price_type=%s price=%s -> order_id=%s"
              % (side, args.code, args.volume, args.price_type, args.price, order_id))
        if int(order_id) < 0:
            return 2
        # Give the client a moment to push the initial order update.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                rows = [o for o in trader.query_orders() if o["order_id"] == int(order_id)]
            except Exception:
                rows = []
            if rows:
                _print_json({"order": rows[0]})
                break
            time.sleep(0.5)
    finally:
        trader.close()
    return 0


def cmd_cancel(args) -> int:
    _load_env()
    trader = _make_trader(args)
    _connect(args, trader)
    try:
        if args.sysid:
            result = trader.cancel_order_stock_sysid(args.market, args.sysid)
        else:
            result = trader.cancel_order_stock(int(args.order_id))
        print("[miniqmt] cancel result=%s" % result)
        return 0 if int(result) == 0 else 2
    finally:
        trader.close()


def cmd_watch(args) -> int:
    _load_env()
    trader = _make_trader(args)

    def handler(kind: str, payload: dict) -> None:
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), json.dumps(
            payload, ensure_ascii=False, default=str))
        print(line, flush=True)

    trader.add_handler(handler)
    _connect(args, trader)
    try:
        trader.subscribe()
        deadline = time.monotonic() + float(args.seconds)
        while time.monotonic() < deadline and not trader.closed:
            time.sleep(0.5)
    finally:
        trader.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", default="", help="funds account id (default: $QMT_STOCK_ACCOUNT)")
    parser.add_argument("--userdata", default="", help="userdata_mini folder of the miniQMT instance (default: auto-resolved)")
    parser.add_argument("--timeout", type=float, default=15.0, help="connect timeout seconds")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("queue", help="shared-memory queue transport state (read-only)")
    sub.add_parser("probe", help="port + connection + account queries (read-only)")
    sub.add_parser("snapshot", help="asset + positions + active orders (read-only)")
    p_orders = sub.add_parser("orders", help="query orders (read-only)")
    p_orders.add_argument("--cancelable-only", action="store_true")
    sub.add_parser("trades", help="query trades (read-only)")

    for name, side in (("buy", "BUY"), ("sell", "SELL")):
        p = sub.add_parser(name, help="place a normal order (一般下单)")
        p.add_argument("--code", required=True, help="e.g. 600519.SH")
        p.add_argument("--volume", required=True, type=int, help="shares (股)")
        p.add_argument("--price", default="0.0", help="limit price (0 for market types)")
        p.add_argument("--price-type", default="FIX_PRICE",
                       help="FIX_PRICE|LATEST_PRICE|MARKET_PEER_PRICE_FIRST|... or int")
        p.add_argument("--strategy", default="", help="strategy_name tag")
        p.add_argument("--remark", default="", help="order_remark tag")
        p.set_defaults(func=lambda a, s=side: _cmd_place(a, s))

    p_cancel = sub.add_parser("cancel", help="cancel an order")
    p_cancel.add_argument("--order-id", type=int, default=None, help="local order id from placement")
    p_cancel.add_argument("--sysid", default="", help="exchange contract id (with --market 0/1)")
    p_cancel.add_argument("--market", type=int, default=0, help="0=SH 1=SZ")
    p_cancel.set_defaults(func=cmd_cancel)

    p_watch = sub.add_parser("watch", help="subscribe and print push events")
    p_watch.add_argument("--seconds", type=float, default=30.0)
    p_watch.set_defaults(func=cmd_watch)

    args = parser.parse_args()
    if args.command == "queue":
        return cmd_queue(args)
    if args.command == "probe":
        return cmd_probe(args)
    if args.command == "snapshot":
        return cmd_snapshot(args)
    if args.command == "orders":
        return cmd_orders(args)
    if args.command == "trades":
        return cmd_trades(args)
    if args.command == "cancel":
        if not args.order_id and not args.sysid:
            raise SystemExit("cancel requires --order-id or --sysid")
        return cmd_cancel(args)
    if args.command == "watch":
        return cmd_watch(args)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
