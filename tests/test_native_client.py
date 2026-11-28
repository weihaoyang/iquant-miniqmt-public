# coding=utf-8
"""Offline tests for the importable native client (fake xtquant backend)."""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_runtime.infrastructure.qmt_transport.native_client import NativeMiniQmtClient  # noqa: E402


class FakeConstant:
    STOCK_BUY = 23
    STOCK_SELL = 24
    FIX_PRICE = 11
    LATEST_PRICE = 5


class FakeTrader:
    def __init__(self):
        self.calls = []
        self.connected = False
        self.orders = []

    def register_callback(self, cb):
        self.calls.append(("register_callback", cb))

    def start(self):
        self.calls.append(("start",))

    def connect(self):
        self.calls.append(("connect",))
        self.connected = True
        return 0

    def subscribe(self, acc):
        self.calls.append(("subscribe", acc))
        return 0

    def stop(self):
        self.calls.append(("stop",))

    def query_stock_asset(self, acc):
        self.calls.append(("asset",))
        return FakeAsset()

    def query_stock_positions(self, acc):
        return [FakePosition()]

    def query_stock_orders(self, acc):
        return self.orders

    def query_stock_trades(self, acc):
        return []

    def account_status(self):
        return [type("S", (), {"account_id": "ACCOUNT_STOCK",
                               "account_type": 2, "status": 0,
                               "platform_id": 11075, "broker_id": ""})()]

    def query_account_infos(self):
        return self.account_status()

    def query_account_status(self):
        return self.account_status()

    def query_ipo_data(self):
        return ["ipo"]

    def query_new_purchase_limit(self, acc):
        return 100

    def query_credit_detail(self, acc):
        return []

    def query_credit_assure(self, acc):
        return []

    def query_credit_subjects(self, acc):
        return []

    def query_credit_slo_code(self, acc):
        return []

    def order_stock_async(self, acc, code, op, vol, pt, price, strategy, remark):
        self.calls.append(("order", code, op, vol, pt, price))
        self.orders.append(FakeOrder(status=50, sysid="X1", remark=remark))
        return 6

    def cancel_order_stock_sysid(self, acc, market, sysid):
        self.calls.append(("cancel", market, sysid))
        self.orders[-1].status = 54
        return 0

    def cancel_order_stock(self, acc, oid):
        self.calls.append(("cancel_id", oid))
        return 0


class FakeAsset:
    cash = 100.0
    total_asset = 200.0
    market_value = 50.0
    account_id = "ACCOUNT_STOCK"


class FakePosition:
    stock_code = "600519.SH"
    volume = 100
    can_use_volume = 100
    market_value = 1500.0
    open_price = 15.0


class FakeOrder:
    def __init__(self, status, sysid, remark=""):
        self.order_status = status
        self.order_sysid = sysid
        self.stock_code = "600519.SH"
        self.order_type = 23
        self.price = 0.01
        self.order_volume = 100
        self.traded_volume = 0
        self.order_remark = remark


class FakeClient(NativeMiniQmtClient):
    def _load(self):
        self._trader = FakeTrader()
        self._xtconstant = FakeConstant()

        class Acc(object):
            def __init__(self, account, account_type):
                self.account_id = account
                self.account_type = account_type

        self._account_obj = Acc(self.account, self.account_type)


def test_connect_and_queries() -> None:
    c = FakeClient().connect()
    assert c.account_info()["cash"] == 100.0
    assert c.positions()[0]["code"] == "600519.SH"
    assert c.orders() == []
    assert c.deals() == []
    assert ("subscribe",) not in c._trader.calls


def test_buy_sell_and_cancel() -> None:
    c = FakeClient().connect()
    c.subscribe()
    assert c.buy("600519.SH", 100, 0.01) == 6
    assert ("order", "600519.SH", 23, 100, 11, 0.01) in c._trader.calls
    assert c.sell("600519.SH", 100) == 6
    assert ("order", "600519.SH", 24, 100, 5, 0.0) in c._trader.calls
    assert c.cancel("X1", "600519.SH") == 0
    assert ("cancel", 0, "X1") in c._trader.calls
    assert c.cancel_by_id(9) == 0
    assert ("cancel_id", 9) in c._trader.calls


def test_wait_returns_the_order_when_status_reached() -> None:
    c = FakeClient().connect()
    c.buy("600519.SH", 100, 0.01)
    c._trader.orders[-1].order_status = 50
    result = c.wait("X1", status=54, timeout=0.5, interval=0.01)
    assert result is None
    c._trader.orders[-1].order_status = 54
    result = c.wait("X1", status=54, timeout=0.5, interval=0.01)
    assert result["order_sysid"] == "X1" and result["status"] == 54


def test_latency_reports_shape() -> None:
    c = FakeClient().connect()
    out = c.latency(3)
    assert set(out) == {"n", "min", "p50", "max"}
    assert out["n"] == 3 and out["max"] >= out["min"]


def test_guarded_ipo_calls_return_with_a_timeout() -> None:
    c = FakeClient().connect()
    assert c.ipo_data()["ok"] is True
    assert c.new_purchase_limit()["value"] == 100

    def never():
        time.sleep(10)

    out = c._guarded(never, timeout=0.05)
    assert out == {"ok": False, "hang": True, "timeout_s": 0.05}


def test_credit_reports_all_four_surfaces() -> None:
    c = FakeClient().connect()
    out = c.credit()
    assert len(out) == 4
    assert all(v["ok"] for v in out.values())


def test_order_once_is_idempotent() -> None:
    c = FakeClient().connect()
    first = c.order_once("600519.SH", 100, "buy", 0.01, key="idem-1")
    assert first["ok"] is True and first["duplicate"] is False
    second = c.order_once("600519.SH", 100, "buy", 0.01, key="idem-1")
    assert second["duplicate"] is True
    assert second["order_sysid"] == "X1"
    assert len(c.orders()) == 1


def test_ensure_connected_recovers_after_stop(monkeypatch) -> None:
    c = FakeClient()
    c.connect()
    c.stop()
    assert c._trader is None
    monkeypatch.setattr(FakeClient, "healthy", lambda self: True)
    assert c.ensure_connected(attempts=2) is c


def test_account_status_and_infos_are_normalized() -> None:
    c = FakeClient().connect()
    assert c.account_status()[0]["status"] == 0
    assert c.account_infos()[0]["account_type"] == 2


def test_live_client_uses_the_install_package_path(monkeypatch) -> None:
    seen = {}

    def fake_load(self):
        seen["root"] = self.root
        seen["session"] = self.session
        self._trader = FakeTrader()
        self._xtconstant = FakeConstant()
        self._account_obj = object()

    monkeypatch.setattr(NativeMiniQmtClient, "_load", fake_load)
    c = NativeMiniQmtClient(root=r"<IQUANT_ROOT>",
                            session=987654321).connect()
    assert seen["session"] == 987654321
    assert c._trader.connected
