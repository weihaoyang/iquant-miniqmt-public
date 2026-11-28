# coding=utf-8
"""AI/CLI entry for the native miniQMT path of a running iQuant terminal.

    python scripts/run_iquant_native.py status
    python scripts/run_iquant_native.py account
    python scripts/run_iquant_native.py positions [--limit 20]
    python scripts/run_iquant_native.py orders [--limit 20] [--status 50]
    python scripts/run_iquant_native.py buy  --code 600519.SH --volume 100 --price 0.01
    python scripts/run_iquant_native.py sell --code 600519.SH --volume 100 --price 1600
    python scripts/run_iquant_native.py cancel --sysid 'ORDER_ID_EXAMPLE' [--code 600519.SH]

Requirements: the terminal is running and the account is logged in; the module
entitlement ``mdl_auth_xtquant_no_pid_check`` is enabled in
``config\\modules.lua`` (otherwise ``illegal pid``).  No strategy, no GUI.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_runtime.infrastructure.qmt_transport import native_xtquant as nx  # noqa: E402


def _print(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


class Client(object):
    def __init__(self, account: str, root: str = "", session: int = 0):
        self.account_id = account
        self.root = nx.resolve_root(root or None)
        sys.path.insert(0, nx.site_packages(self.root))
        from xtquant import xtconstant
        from xtquant.xttrader import XtQuantTrader, XtQuantTraderCallback
        from xtquant.xttype import StockAccount

        self.xtconstant = xtconstant
        self._callback_cls = XtQuantTraderCallback
        self._account_cls = StockAccount
        self.session = session or nx.new_session()
        self.trader = XtQuantTrader(nx.userdata_dir(self.root), self.session)

    def connect(self, timeout: float = 15.0) -> int:
        self.trader.register_callback(self._callback_cls())
        self.trader.start()
        deadline = time.time() + timeout
        rc = -1
        while time.time() < deadline:
            rc = self.trader.connect()
            if rc == 0:
                return 0
            time.sleep(0.5)
        return rc

    @property
    def account(self):
        return self._account_cls(self.account_id, "STOCK")

    def subscribe(self):
        return self.trader.subscribe(self.account)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=os.environ.get("QMT_IQUANT_ROOT", nx.DEFAULT_ROOT))
    p.add_argument("--account", default=os.environ.get("QMT_STOCK_ACCOUNT", "ACCOUNT_STOCK"))
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    sub.add_parser("account")
    for name in ("positions", "orders", "deals"):
        q = sub.add_parser(name)
        q.add_argument("--limit", type=int, default=20)
    sub.add_parser("account-status")
    sub.add_parser("account-infos")
    n = sub.add_parser("wait")
    n.add_argument("--sysid", required=True)
    n.add_argument("--status", type=int, default=54)
    n.add_argument("--timeout", type=float, default=10.0)
    n.add_argument("--interval", type=float, default=0.01)
    for name in ("buy", "sell"):
        q = sub.add_parser(name)
        q.add_argument("--code", required=True)
        q.add_argument("--volume", type=int, required=True)
        q.add_argument("--price", type=float, default=0.0)
        q.add_argument("--price-type", type=int, default=None)
        q.add_argument("--remark", default="native-cli")
        q.add_argument("--wait", type=float, default=0.0,
                       help="seconds to wait until the order is visible")
    c = sub.add_parser("cancel")
    c.add_argument("--sysid", required=True)
    c.add_argument("--code", default="")
    args = p.parse_args()

    if args.cmd == "status":
        _print({
            "root": args.root,
            "userdata": nx.userdata_dir(args.root),
            "modules_lua": os.path.join(args.root, "config", "modules.lua"),
            "pid_check_flag": _flag_enabled(args.root),
            "up_queue": os.path.isfile(os.path.join(nx.userdata_dir(args.root),
                                                    "up_queue_xtquant")),
        })
        return 0

    client = Client(args.account, args.root)
    rc = client.connect()
    if rc != 0:
        _print({"ok": False, "connect": rc,
                "hint": "terminal not running/logged in, or illegal pid "
                        "(enable mdl_auth_xtquant_no_pid_check in config/modules.lua)"})
        return 2
    client.subscribe()
    time.sleep(0.5)
    tr = client.trader

    if args.cmd == "account":
        _print({"ok": True, "asset": nx.normalize_asset(tr.query_stock_asset(client.account))})
    elif args.cmd == "positions":
        rows = [nx.normalize_position(r) for r in (tr.query_stock_positions(client.account) or [])]
        _print({"ok": True, "count": len(rows), "positions": rows[:args.limit]})
    elif args.cmd in ("orders",):
        rows = [nx.normalize_order(r) for r in (tr.query_stock_orders(client.account) or [])]
        _print({"ok": True, "count": len(rows), "orders": rows[:args.limit]})
    elif args.cmd == "deals":
        rows = [nx.normalize_order(r) for r in (tr.query_stock_trades(client.account) or [])]
        _print({"ok": True, "count": len(rows), "deals": rows[:args.limit]})
    elif args.cmd == "account-status":
        rows = [nx.normalize_asset(r) for r in (tr.query_account_status() or [])]
        _print({"ok": True, "count": len(rows), "accounts": rows})
    elif args.cmd == "account-infos":
        rows = [nx.normalize_asset(r) for r in (tr.query_account_infos() or [])]
        _print({"ok": True, "count": len(rows), "accounts": rows})
    elif args.cmd == "wait":
        # The server does not forward trade pushes to external sessions, so
        # poll at 10 ms (a warm query costs ~0.1 ms).
        deadline = time.time() + args.timeout
        found = None
        while time.time() < deadline:
            found = nx.find_order(tr.query_stock_orders(client.account), args.sysid)
            if nx.reached(found, (args.status,)):
                break
            time.sleep(args.interval)
        _print({"ok": nx.reached(found, (args.status,)),
                "order": nx.normalize_order(found) if found else None})
    elif args.cmd in ("buy", "sell"):
        side = client.xtconstant.STOCK_BUY if args.cmd == "buy" else client.xtconstant.STOCK_SELL
        price_type = args.price_type
        if price_type is None:
            price_type = (client.xtconstant.FIX_PRICE if args.price > 0
                          else client.xtconstant.LATEST_PRICE)
        seq = tr.order_stock_async(client.account, args.code, side, args.volume,
                                   price_type, args.price, "native-cli", args.remark)
        out = {"ok": seq is not None and seq > 0, "seq": seq, "side": args.cmd,
               "code": args.code, "volume": args.volume, "price": args.price}
        if args.wait > 0:
            before = {r["order_sysid"] for r in client.orders()}
            deadline = time.time() + args.wait
            while time.time() < deadline:
                rows = [r for r in client.orders()
                        if r["order_sysid"] not in before]
                if rows:
                    out["order"] = rows[-1]
                    break
                time.sleep(0.01)
        _print(out)
    elif args.cmd == "cancel":
        market = nx.market_of(args.code) if args.code else nx.SH_MARKET
        rc2 = tr.cancel_order_stock_sysid(client.account, market, str(args.sysid))
        _print({"ok": rc2 == 0, "rc": rc2, "sysid": args.sysid, "market": market})
    return 0


def _flag_enabled(root: str) -> bool:
    """True when ``config\\modules.lua`` grants the no-pid-check entitlement."""
    path = os.path.join(root, "config", "modules.lua")
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "mdl_auth_xtquant_no_pid_check" in line:
                    return line.rstrip().rstrip(",").endswith("1")
    except OSError:
        return False
    return False


if __name__ == "__main__":
    raise SystemExit(main())
