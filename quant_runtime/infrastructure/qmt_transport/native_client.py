# coding=utf-8
"""Importable native miniQMT client for external programs and AI agents.

This is the primary transport: it talks to the iQuant terminal's own
``XtQuantServer`` over ``userdata\\up_queue_xtquant``.  It needs no strategy,
no GUI and no in-terminal code -- only a logged-in terminal and the
``mdl_auth_xtquant_no_pid_check`` module entitlement.

    from quant_runtime.infrastructure.qmt_transport.native_client import (
        NativeMiniQmtClient)
    c = NativeMiniQmtClient(account="ACCOUNT_STOCK").connect()
    c.positions()
    c.buy("600519.SH", 100, 0.01)
    c.wait(sysid, status=54)
"""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from quant_runtime.infrastructure.qmt_transport import native_xtquant as nx


@dataclass
class NativeMiniQmtClient:
    """Thin, testable wrapper around the shipped ``xtquant`` package."""

    account: str = "ACCOUNT_STOCK"
    account_type: str = "STOCK"           # StockAccount wants a string (or "CREDIT")
    root: str = ""
    session: int = 0                      # 0 -> nx.new_session()
    timeout: float = 15.0
    strategy_name: str = "external-api"
    remark: str = ""
    auto_entitlement: bool = True       # fresh install -> no manual config edit
    entitlement: Dict[str, Any] = field(default_factory=dict, init=False)

    _trader: Any = field(default=None, init=False, repr=False)
    _xtconstant: Any = field(default=None, init=False, repr=False)
    _account_obj: Any = field(default=None, init=False, repr=False)

    # -- setup ---------------------------------------------------------------
    def _load(self):
        """Import the *installed* xtquant (never the repo shim) and build a trader."""
        root = nx.resolve_root(self.root)
        if self.auto_entitlement:
            self.entitlement = nx.ensure_entitlement(root)
        sys.path.insert(0, nx.site_packages(root))
        from xtquant import xtconstant
        from xtquant.xttrader import XtQuantTrader, XtQuantTraderCallback
        from xtquant.xttype import StockAccount

        self._xtconstant = xtconstant
        self._trader = XtQuantTrader(nx.userdata_dir(root),
                                     self.session or nx.new_session())
        self._trader.register_callback(XtQuantTraderCallback())
        acc = StockAccount(self.account, "STOCK")
        # Brokers use numeric account types (2 stock, 3 credit, 6 simulated);
        # StockAccount only understands four strings and silently falls back
        # to 2, so allow an explicit numeric override (it also cannot accept an
        # int -- it calls .upper() on it).
        if isinstance(self.account_type, int):
            acc.account_type = self.account_type
        self._account_obj = acc

    def connect(self) -> "NativeMiniQmtClient":
        if self._trader is None:
            self._load()
        self._trader.start()
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            if self._trader.connect() == 0:
                return self
            time.sleep(0.5)
        raise ConnectionError(
            "miniQMT connect failed: terminal not logged in, or "
            "mdl_auth_xtquant_no_pid_check not granted")

    def subscribe(self) -> Any:
        return self._trader.subscribe(self._account_obj)

    def stop(self) -> None:
        if self._trader is not None:
            try:
                self._trader.stop()
            except Exception:
                pass
        self._trader = None
        self._account_obj = None

    def healthy(self) -> bool:
        """A connection is healthy only if a real query returns an asset row."""
        try:
            return bool(self.account_info())
        except Exception:
            return False

    def ensure_connected(self, attempts: int = 3,
                         delay: float = 1.0) -> "NativeMiniQmtClient":
        """Reconnect with backoff; tolerates a terminal restart or gateway drop."""
        last = None
        for n in range(attempts):
            try:
                self.connect()
                self.subscribe()
                if self.healthy():
                    return self
            except Exception as exc:  # noqa: BLE001
                last = exc
            self.stop()
            time.sleep(delay * (n + 1))
        raise ConnectionError("miniQMT not available: %r" % (last,))

    # -- queries -------------------------------------------------------------
    def account_info(self) -> Optional[Dict[str, Any]]:
        return nx.normalize_asset(self._trader.query_stock_asset(self._account_obj))

    def positions(self) -> List[Dict[str, Any]]:
        return [nx.normalize_position(r)
                for r in (self._trader.query_stock_positions(self._account_obj) or [])]

    def orders(self) -> List[Dict[str, Any]]:
        return [nx.normalize_order(r)
                for r in (self._trader.query_stock_orders(self._account_obj) or [])]

    def deals(self) -> List[Dict[str, Any]]:
        return [nx.normalize_order(r)
                for r in (self._trader.query_stock_trades(self._account_obj) or [])]

    def account_infos(self) -> List[Dict[str, Any]]:
        return [nx.normalize_status(r) for r in (self._trader.query_account_infos() or [])]

    def account_status(self) -> List[Dict[str, Any]]:
        return [nx.normalize_status(r) for r in (self._trader.query_account_status() or [])]

    def _guarded(self, fn, timeout: float):
        """Run a broker call that may never answer (e.g. IPO off-hours)."""
        import threading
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
            return {"ok": False, "hang": True, "timeout_s": timeout}
        if "e" in box:
            return {"ok": False, "error": box["e"]}
        return {"ok": True, "value": box.get("v")}

    def ipo_data(self, timeout: float = 5.0) -> Dict[str, Any]:
        return self._guarded(lambda: self._trader.query_ipo_data(), timeout)

    def new_purchase_limit(self, timeout: float = 5.0) -> Dict[str, Any]:
        return self._guarded(
            lambda: self._trader.query_new_purchase_limit(self._account_obj),
            timeout)

    def credit(self, timeout: float = 5.0) -> Dict[str, Any]:
        """All four broker credit (margin) surfaces in one guarded call."""
        out = {}
        for name in ("query_credit_detail", "query_credit_assure",
                     "query_credit_subjects", "query_credit_slo_code"):
            fn = getattr(self._trader, name, None)
            if fn is None:
                out[name] = {"ok": False, "error": "unavailable"}
                continue
            resp = self._guarded(lambda f=fn: f(self._account_obj), timeout)
            if resp.get("ok"):
                value = resp["value"]
                if isinstance(value, (list, tuple)):
                    value = [nx.normalize_credit(v) for v in value]
                else:
                    value = nx.normalize_credit(value)
                resp = {"ok": True, "value": value}
            out[name] = resp
        return out

    # -- trading -------------------------------------------------------------
    def order(self, code: str, volume: int, side: str = "buy",
              price: float = 0.0, price_type: Optional[int] = None,
              remark: Optional[str] = None) -> Any:
        """Submit asynchronously; returns the request seq (trade is accepted).

        ``order_stock`` (sync) blocks on this build because the answer arrives
        as an async push, so the wrapper always uses ``order_stock_async``.
        """
        k = self._xtconstant
        op = k.STOCK_BUY if str(side).lower().startswith("b") else k.STOCK_SELL
        pt = price_type if price_type is not None else (
            k.FIX_PRICE if price and price > 0 else k.LATEST_PRICE)
        return self._trader.order_stock_async(
            self._account_obj, code, op, int(volume), pt, float(price),
            self.strategy_name, self.remark if remark is None else remark)

    def order_once(self, code: str, volume: int, side: str = "buy",
                   price: float = 0.0, key: str = "") -> Dict[str, Any]:
        """Idempotent submit: a repeated call with the same key cannot double-order.

        The key is carried in ``order_remark``; before submitting we look for an
        existing order with that remark and return it instead.
        """
        key = str(key or ("%s-%s-%s-%s" % (side, code, volume, price)))
        existing = [r for r in self.orders() if r.get("remark") == key]
        if existing:
            return {"ok": True, "duplicate": True,
                    "order_sysid": existing[-1]["order_sysid"],
                    "order": existing[-1]}
        seq = self.order(code, volume, side, price, remark=key)
        return {"ok": seq is not None and seq > 0, "duplicate": False,
                "seq": seq, "key": key}

    def buy(self, code: str, volume: int, price: float = 0.0,
            price_type: Optional[int] = None,
            remark: Optional[str] = None) -> Any:
        return self.order(code, volume, "buy", price, price_type, remark)

    def sell(self, code: str, volume: int, price: float = 0.0,
             price_type: Optional[int] = None,
             remark: Optional[str] = None) -> Any:
        return self.order(code, volume, "sell", price, price_type, remark)

    def cancel(self, sysid: Any, code: str = "") -> Any:
        """Cancel by broker order id (``order_sysid``); market inferred from code."""
        market = nx.market_of(code) if code else nx.SH_MARKET
        return self._trader.cancel_order_stock_sysid(
            self._account_obj, market, str(sysid))

    def cancel_by_id(self, order_id: int) -> Any:
        return self._trader.cancel_order_stock(self._account_obj, int(order_id))

    # -- status tracking (server has no trade pushes) -----------------------
    def wait(self, sysid: Any, status: int = 54, timeout: float = 10.0,
             interval: float = 0.01) -> Optional[Dict[str, Any]]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            row = nx.find_order(self._trader.query_stock_orders(self._account_obj),
                                sysid)
            if nx.reached(row, (status,)):
                return nx.normalize_order(row)
            time.sleep(interval)
        return None

    def latency(self, rounds: int = 20) -> Dict[str, float]:
        samples = []
        for _ in range(rounds):
            t0 = time.perf_counter()
            self._trader.query_stock_asset(self._account_obj)
            samples.append((time.perf_counter() - t0) * 1000)
        samples.sort()
        return {"n": len(samples), "min": round(samples[0], 2),
                "p50": round(samples[len(samples) // 2], 2),
                "max": round(samples[-1], 2)}
