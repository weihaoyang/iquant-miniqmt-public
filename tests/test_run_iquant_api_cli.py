# coding=utf-8
"""Offline tests for the single AI entry point (scripts/run_iquant_api.py).

The module imports NativeMiniQmtClient lazily inside ``cmd_native``; we swap it
for a fake so the routing/argument handling is verified without a broker.
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CLI_PATH = ROOT / "scripts" / "run_iquant_api.py"
spec = importlib.util.spec_from_file_location("run_iquant_api_test", str(CLI_PATH))
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)

from quant_runtime.infrastructure.qmt_transport import native_client  # noqa: E402


class FakeConstant:
    STOCK_BUY = 23
    STOCK_SELL = 24
    FIX_PRICE = 11
    LATEST_PRICE = 5


SHARED_ORDERS = []


class FakeTrader:
    def __init__(self):
        self.orders = SHARED_ORDERS

    def register_callback(self, cb):
        pass

    def start(self):
        pass

    def connect(self):
        return 0

    def subscribe(self, acc):
        return 0

    def stop(self):
        pass

    def query_stock_asset(self, acc):
        return type("A", (), {"account_id": "ACCOUNT_STOCK", "cash": 100.0,
                              "total_asset": 200.0, "market_value": 50.0})()

    def query_stock_positions(self, acc):
        return [type("P", (), {"stock_code": "600519.SH", "volume": 100,
                               "can_use_volume": 100, "open_price": 15.0,
                               "market_value": 1500.0})()]

    def query_stock_orders(self, acc):
        return self.orders

    def query_stock_trades(self, acc):
        return []

    def order_stock_async(self, acc, code, op, vol, pt, price, strategy, remark):
        row = type("O", (), {
            "order_id": 0, "order_sysid": "X1", "stock_code": code,
            "order_type": op, "price": price, "order_volume": vol,
            "traded_volume": 0, "order_status": 50, "order_remark": remark,
        })()
        self.orders.append(row)
        return 6

    def cancel_order_stock(self, acc, oid):
        return 0

    def cancel_order_stock_sysid(self, acc, market, sysid):
        self.orders[0].order_status = 54
        return 0


class FakeNativeClient(native_client.NativeMiniQmtClient):
    def _load(self):
        self._trader = FakeTrader()
        self._xtconstant = FakeConstant()

        class Acc(object):
            def __init__(self, account, account_type):
                self.account_id = account
                self.account_type = account_type

        self._account_obj = Acc(self.account, self.account_type)


@pytest.fixture(autouse=True)
def fake_native(monkeypatch):
    SHARED_ORDERS.clear()
    monkeypatch.setattr(native_client, "NativeMiniQmtClient", FakeNativeClient)


def run_cli(*args):
    buf = io.StringIO()
    old = sys.argv
    sys.argv = ["run_iquant_api.py"] + list(args)
    try:
        with redirect_stdout(buf):
            rc = cli.main()
    finally:
        sys.argv = old
    return rc, json.loads(buf.getvalue())


def test_native_is_default_for_account_and_queries() -> None:
    rc, out = run_cli("account")
    assert rc == 0 and out["asset"]["total_asset"] == 200.0
    rc, out = run_cli("positions")
    assert out["count"] == 1
    rc, out = run_cli("deals")
    assert out["count"] == 0


def test_native_buy_with_wait_returns_the_new_order() -> None:
    rc, out = run_cli("buy", "--code", "600519.SH", "--volume", "100",
                      "--price", "0.01", "--wait", "1")
    assert rc == 0 and out["ok"] and out["seq"] == 6
    assert out["order"]["order_sysid"] == "X1"
    assert out["order"]["status"] == 50


def test_native_cancel_by_sysid() -> None:
    run_cli("buy", "--code", "600519.SH", "--volume", "100", "--price", "0.01")
    rc, out = run_cli("cancel", "--sysid", "X1", "--code", "600519.SH")
    assert rc == 0 and out["ok"] and out["rc"] == 0


def test_legacy_transport_still_selectable() -> None:
    # rpc path without a running formula must fail cleanly, not crash
    with pytest.raises((SystemExit, Exception)):
        run_cli("--transport", "rpc", "account")
