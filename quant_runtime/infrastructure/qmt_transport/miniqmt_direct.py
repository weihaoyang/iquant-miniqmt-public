"""Direct miniQMT order client over the reverse-engineered iQuant order interface.

Background (reverse engineering, see docs/IQUANT_MINIQMT_ORDER_RE_20261117.md)
-----------------------------------------------------------------------------
iQuant (Guosen iQuant 策略交易平台) bundles the 迅投 QMT stack. Two client
processes exist in one install:

* ``XtItClient.exe``  -- full terminal ("Big QMT"), strategies run in-process.
  Its Python API places orders through ``passorder(op_type, combo_type,
  account, code, price_type, price, volume, strategy_name, quick_trade,
  user_order_id, context)``.  That is what the current ZMQ bridge
  (``bigqmt_signal_trader``) uses.
* ``miniquote.exe``   -- the mini quote/trade client, started by the terminal
  with ``linkMiniQuoteHide``.

The xtquant transport is **not TCP**.  ``xtquant/xttrader.py`` constructs
``xtpythonclient.XtQuantAsyncClient(userdata, "xtquant", session)``, which
exchanges messages through a pair of memory-mapped ring buffers:

  - ``<userdata>\\up_queue_xtquant``     client -> terminal requests
  - ``<userdata>\\down_queue_<session>`` terminal -> client responses

The server side is ``XtQuantServer.dll`` (loaded by ``XtItClient.exe`` as
``XtQuantServer_qmt.dll`` and by ``miniquote.exe``).  It starts its thread on
login (``[orderservice] start quant server thread [<userdata>]``) and maps
each session file created by a client.  ``connect()`` returns ``-1`` after
~3 s when the server does not drain ``up_queue_xtquant`` or never maps the
session file -- see ``activation_report()``.

Ports in this install (informational, not the trade transport):

  - ``127.0.0.1:58600``  XtItClient ``se::IPythonApiServer`` (strategy Python
    RPC).  The repository's ``qmt_launcher.DEFAULT_READY_PORT`` uses it only
    as a "terminal is up" readiness probe.
  - ``127.0.0.1:58610``  miniquote quote server (xtdata market data).
  - ``127.0.0.1:58341``  internal quotecenter.

The Python side of that RPC is the native package shipped with the install:
``<install>/bin.x64/Lib/site-packages/xtquant`` (``xtpythonclient``
pybind11 module, cp36..cp311 builds).  ``XtQuantAsyncClient`` exposes the
raw wire structs (``OrderStockReq`` / ``CancelOrderStockReq`` /
``XtOrder`` / ...) and ``xtquant.xttrader.XtQuantTrader`` is the public
"一般下单" (normal order) surface: ``order_stock`` / ``cancel_order_stock``
/ queries / push callbacks.

The wire mapping to the in-process iQuant ``passorder`` is 1:1:

=========================  ====================  ========================
passorder (iQuant bridge)  xtquant (miniQMT)     notes
=========================  ====================  ========================
op_type 23/24              order_type 23/24      STOCK_BUY=23 STOCK_SELL=24
price_type 11/5/42..48     price_type 11/5/42..48 same constants
user_order_id              order_remark          free text remark
strategy_name              strategy_name         same
combo_type 1101            (account type)        StockAccount -> SECURITY_ACCOUNT=2
quick_trade 2              (sync/async mode)     order_stock vs order_stock_async
=========================  ====================  ========================

This module is a standalone candidate writer: it is NOT wired into
``BigQmtGateway`` yet, so the "single QMT writer" contract stays intact.
"""

from __future__ import annotations

import os
import socket
import struct as _struct
import sys
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

# --- reverse-engineered transport constants ---------------------------------

#: Default iQuant install root on this machine (operator-overridable).
DEFAULT_IQUANT_ROOT = "F:\\iQuant Terminal"

#: Local RPC ports of the QMT client processes (see module docstring).
TRADE_PORT = 58600
DATA_PORT = 58610
QUOTECENTER_PORT = 58341

#: Order types (xtconstant.STOCK_BUY / STOCK_SELL == passorder op_type).
ORDER_TYPE_BUY = 23
ORDER_TYPE_SELL = 24

#: Price types (xtconstant, identical to the bridge PRICE_TYPE_ALIASES).
PRICE_TYPE_LATEST = 5          # LATEST_PRICE 最新价
PRICE_TYPE_FIX = 11            # FIX_PRICE 指定价/限价
PRICE_TYPE_SH_CONVERT_5_CANCEL = 42
PRICE_TYPE_SH_CONVERT_5_LIMIT = 43
PRICE_TYPE_PEER_PRICE_FIRST = 44
PRICE_TYPE_MINE_PRICE_FIRST = 45
PRICE_TYPE_SZ_INSTBUSI_RESTCANCEL = 46
PRICE_TYPE_SZ_CONVERT_5_CANCEL = 47
PRICE_TYPE_SZ_FULL_OR_CANCEL = 48

PRICE_TYPE_ALIASES: Dict[str, int] = {
    "LATEST_PRICE": PRICE_TYPE_LATEST,
    "LATEST": PRICE_TYPE_LATEST,
    "FIX_PRICE": PRICE_TYPE_FIX,
    "LIMIT": PRICE_TYPE_FIX,
    "FIX": PRICE_TYPE_FIX,
    "MARKET_SH_CONVERT_5_CANCEL": PRICE_TYPE_SH_CONVERT_5_CANCEL,
    "MARKET_SH_CONVERT_5_LIMIT": PRICE_TYPE_SH_CONVERT_5_LIMIT,
    "MARKET_PEER_PRICE_FIRST": PRICE_TYPE_PEER_PRICE_FIRST,
    "MARKET_MINE_PRICE_FIRST": PRICE_TYPE_MINE_PRICE_FIRST,
    "MARKET_SZ_INSTBUSI_RESTCANCEL": PRICE_TYPE_SZ_INSTBUSI_RESTCANCEL,
    "MARKET_SZ_CONVERT_5_CANCEL": PRICE_TYPE_SZ_CONVERT_5_CANCEL,
    "MARKET_SZ_FULL_OR_CANCEL": PRICE_TYPE_SZ_FULL_OR_CANCEL,
}

#: Order status codes (xtconstant).
ORDER_STATUS_NAMES: Dict[int, str] = {
    48: "UNREPORTED",
    49: "WAIT_REPORTING",
    50: "REPORTED",
    51: "REPORTED_CANCEL",
    52: "PARTSUCC_CANCEL",
    53: "PART_CANCEL",
    54: "CANCELED",
    55: "PART_SUCC",
    56: "SUCCEEDED",
    57: "JUNK",
    255: "UNKNOWN",
}


class MiniQmtDirectError(RuntimeError):
    """Base error for the direct miniQMT order client."""


class XtquantBootstrapError(MiniQmtDirectError):
    """The real native xtquant package could not be loaded."""


def resolve_iquant_root() -> str:
    """Install root for the real xtquant package (env-overridable)."""
    return str(
        os.environ.get("MINIQMT_XTQUANT_ROOT")
        or os.environ.get("QMT_IQUANT_ROOT")
        or DEFAULT_IQUANT_ROOT
    ).strip()


def resolve_userdata_mini(root: Optional[str] = None) -> str:
    """userdata folder passed to XtQuantTrader (miniQMT by default).

    ``QMT_USERDATA_MINI`` wins.  ``QMT_PATH`` is only honored when it already
    points at a miniQMT folder (``...\\userdata_mini``) -- the repo's
    ``QMT_PATH`` is the Big QMT (XtItClient) userdata and must not be handed
    to the mini client.
    """
    explicit = str(os.environ.get("QMT_USERDATA_MINI") or "").strip()
    if explicit:
        return explicit
    qmt_path = str(os.environ.get("QMT_PATH") or "").strip()
    if qmt_path and qmt_path.replace("\\", "/").rstrip("/").endswith(
        "userdata_mini"
    ):
        return qmt_path
    root = root or resolve_iquant_root()
    return os.path.join(root, "userdata_mini")


def session_to_int(session: Any) -> int:
    """Native XtQuantAsyncClient requires an int session in this build.

    Strings are coerced with a stable CRC32 so a configured session id maps
    deterministically across restarts.
    """
    if isinstance(session, bool):
        raise MiniQmtDirectError("session_must_not_be_bool")
    if isinstance(session, int):
        return session & 0x7FFFFFFF
    text = str(session or "").strip()
    if not text:
        raise MiniQmtDirectError("session_required")
    if text.isdigit():
        return int(text) & 0x7FFFFFFF
    return zlib.crc32(text.encode("utf-8")) & 0x7FFFFFFF


def _site_packages_dir(root: str) -> str:
    return os.path.join(root, "bin.x64", "Lib", "site-packages")


def bootstrap_xtquant(root: Optional[str] = None) -> Tuple[Any, Any, Any]:
    """Import the REAL native xtquant package (not the repo ZMQ shim).

    Returns ``(xttrader_module, xtconstant_module, trader_class)``.
    The repo venv ships a ``xtquant`` shim (backed by
    ``bigqmt_signal_trader.xtquant_compat``); it must not shadow the native
    package, so the install's site-packages is prepended and any previously
    loaded ``xtquant*`` module is purged first.
    """
    root = root or resolve_iquant_root()
    site_packages = _site_packages_dir(root)
    if not os.path.isdir(site_packages):
        raise XtquantBootstrapError(
            "xtquant_site_packages_missing:%s" % site_packages
        )
    native_marker = os.path.join(
        site_packages, "xtquant", "xtpythonclient.cp311-win_amd64.pyd"
    )
    if not os.path.isfile(native_marker):
        # Fall back to: any xtpythonclient pyd for the running Python.
        import glob as _glob

        candidates = _glob.glob(
            os.path.join(site_packages, "xtquant", "xtpythonclient.*.pyd")
        )
        if not candidates:
            raise XtquantBootstrapError("xtpythonclient_pyd_missing")
    for name in tuple(sys.modules):
        if name == "xtquant" or name.startswith("xtquant."):
            sys.modules.pop(name)
    if site_packages in sys.path:
        sys.path.remove(site_packages)
    sys.path.insert(0, site_packages)
    try:
        import importlib

        xttrader_mod = importlib.import_module("xtquant.xttrader")
        xtconstant_mod = importlib.import_module("xtquant.xtconstant")
    except Exception as exc:
        raise XtquantBootstrapError("xtquant_import_failed:%s" % exc) from exc
    trader_cls = getattr(xttrader_mod, "XtQuantTrader", None)
    if trader_cls is None:
        raise XtquantBootstrapError("XtQuantTrader_missing")
    return xttrader_mod, xtconstant_mod, trader_cls


def trade_port_open(host: str = "127.0.0.1", port: int = TRADE_PORT,
                    timeout: float = 1.0) -> bool:
    """TCP readiness probe for the order socket server.

    Mirrors ``qmt_launcher.DEFAULT_READY_PORT``: the QMT terminal is only
    order-capable once this port accepts a connection.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((host, port)) == 0
    finally:
        sock.close()


def _attr(row: Any, names: Tuple[str, ...], default: Any = None) -> Any:
    for name in names:
        if isinstance(row, dict) and name in row:
            return row[name]
        value = getattr(row, name, None)
        if value is not None:
            return value
    return default


def normalize_order(row: Any) -> Dict[str, Any]:
    """Map a native XtOrder (m_* pybind struct) to a stable dict."""
    status = int(_attr(row, ("m_nOrderStatus", "order_status"), 0) or 0)
    return {
        "order_id": int(_attr(row, ("m_nOrderID", "order_id"), 0) or 0),
        "order_sysid": str(_attr(row, ("m_strOrderSysID", "order_sysid"), "") or ""),
        "account_id": str(_attr(row, ("m_strAccountID", "account_id"), "") or ""),
        "stock_code": str(_attr(row, ("m_strStockCode", "stock_code"), "") or ""),
        "order_type": int(_attr(row, ("m_nOrderType", "order_type"), 0) or 0),
        "side": "BUY"
        if int(_attr(row, ("m_nOrderType", "order_type"), 0) or 0) == ORDER_TYPE_BUY
        else "SELL",
        "volume": int(_attr(row, ("m_nOrderVolume", "order_volume"), 0) or 0),
        "traded_volume": int(_attr(row, ("m_nTradedVolume", "traded_volume"), 0) or 0),
        "price": float(_attr(row, ("m_dPrice", "price"), 0.0) or 0.0),
        "traded_price": float(
            _attr(row, ("m_dTradedPrice", "traded_price"), 0.0) or 0.0
        ),
        "price_type": int(_attr(row, ("m_nPriceType", "price_type"), 0) or 0),
        "order_time": int(_attr(row, ("m_nOrderTime", "order_time"), 0) or 0),
        "status": status,
        "status_name": ORDER_STATUS_NAMES.get(status, "UNKNOWN"),
        "status_msg": str(_attr(row, ("m_strStatusMsg", "status_msg"), "") or ""),
        "strategy_name": str(
            _attr(row, ("m_strStrategyName", "strategy_name"), "") or ""
        ),
        "order_remark": str(_attr(row, ("m_strOrderRemark", "order_remark"), "") or ""),
    }


def normalize_trade(row: Any) -> Dict[str, Any]:
    return {
        "traded_id": str(_attr(row, ("m_strTradedID", "traded_id"), "") or ""),
        "order_id": int(_attr(row, ("m_nOrderID", "order_id"), 0) or 0),
        "order_sysid": str(_attr(row, ("m_strOrderSysID", "order_sysid"), "") or ""),
        "account_id": str(_attr(row, ("m_strAccountID", "account_id"), "") or ""),
        "stock_code": str(_attr(row, ("m_strStockCode", "stock_code"), "") or ""),
        "order_type": int(_attr(row, ("m_nOrderType", "order_type"), 0) or 0),
        "traded_volume": int(
            _attr(row, ("m_nTradedVolume", "traded_volume"), 0) or 0
        ),
        "traded_price": float(
            _attr(row, ("m_dTradedPrice", "traded_price"), 0.0) or 0.0
        ),
        "traded_amount": float(
            _attr(row, ("m_dTradedAmount", "traded_amount"), 0.0) or 0.0
        ),
        "traded_time": int(_attr(row, ("m_nTradedTime", "traded_time"), 0) or 0),
        "strategy_name": str(
            _attr(row, ("m_strStrategyName", "strategy_name"), "") or ""
        ),
        "order_remark": str(_attr(row, ("m_strOrderRemark", "order_remark"), "") or ""),
    }


def normalize_asset(row: Any) -> Dict[str, Any]:
    return {
        "account_id": str(_attr(row, ("m_strAccountID", "account_id"), "") or ""),
        "cash": float(_attr(row, ("m_dCash", "cash"), 0.0) or 0.0),
        "frozen_cash": float(_attr(row, ("m_dFrozenCash", "frozen_cash"), 0.0) or 0.0),
        "market_value": float(
            _attr(row, ("m_dMarketValue", "market_value"), 0.0) or 0.0
        ),
        "total_asset": float(
            _attr(row, ("m_dTotalAsset", "total_asset"), 0.0) or 0.0
        ),
    }


def normalize_position(row: Any) -> Dict[str, Any]:
    return {
        "account_id": str(_attr(row, ("m_strAccountID", "account_id"), "") or ""),
        "stock_code": str(_attr(row, ("m_strStockCode", "stock_code"), "") or ""),
        "volume": int(_attr(row, ("m_nVolume", "volume"), 0) or 0),
        "can_use_volume": int(
            _attr(row, ("m_nCanUseVolume", "can_use_volume"), 0) or 0
        ),
        "frozen_volume": int(_attr(row, ("m_nFrozenVolume", "frozen_volume"), 0) or 0),
        "yesterday_volume": int(
            _attr(row, ("m_nYesterdayVolume", "yesterday_volume"), 0) or 0
        ),
        "open_price": float(_attr(row, ("m_dOpenPrice", "open_price"), 0.0) or 0.0),
        "market_value": float(
            _attr(row, ("m_dMarketValue", "market_value"), 0.0) or 0.0
        ),
    }


@dataclass
class MiniQmtDirectTrader:
    """Direct 一般下单 client: the public xtquant XtQuantTrader surface.

    Lifecycle::

        trader = MiniQmtDirectTrader(account_id="ACCOUNT_STOCK")
        trader.start()
        trader.connect()          # retries until the 58600 port answers
        trader.subscribe()
        order_id = trader.order_stock("600519.SH", "BUY", 100, 1500.0)

    ``order_stock`` is the exact miniQMT 一般下单 call (``XtQuantTrader.
    order_stock``): it blocks until the client ACKs the request (order id or
    -1) and pushes order/trade updates arrive through the registered handler.
    """

    account_id: str = ""
    account_type: str = "STOCK"
    session: Any = None
    userdata: str = ""
    iquant_root: str = ""
    strategy_name: str = ""
    _xttrader: Any = field(default=None, init=False, repr=False)
    _xtconstant: Any = field(default=None, init=False, repr=False)
    _trader: Any = field(default=None, init=False, repr=False)
    _handlers: List[Callable[[str, Dict[str, Any]], None]] = field(
        default_factory=list, init=False, repr=False
    )
    _started: bool = field(default=False, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    # -- setup ---------------------------------------------------------------

    def __post_init__(self) -> None:
        if not str(self.account_id or "").strip():
            self.account_id = str(
                os.environ.get("QMT_STOCK_ACCOUNT")
                or os.environ.get("BIGQMT_ACCOUNT_ID")
                or os.environ.get("QMT_ACCOUNT_ID")
                or ""
            ).strip()
        if not str(self.account_id or "").strip():
            raise MiniQmtDirectError("account_id_required")
        if self.userdata:
            self.userdata = str(self.userdata)
        else:
            self.userdata = resolve_userdata_mini(self.iquant_root or None)
        self._xttrader, self._xtconstant, trader_cls = bootstrap_xtquant(
            self.iquant_root or None
        )
        StockAccount = self._xttrader.__dict__.get("StockAccount")
        if StockAccount is None:
            from xtquant.xttype import StockAccount  # type: ignore

        account = StockAccount(self.account_id, self.account_type)
        session = self.session
        if session is None:
            session = os.environ.get("MINIQMT_SESSION_ID") or "miniqmt-direct"
        session_int = session_to_int(session)
        self.session = session_int
        try:
            self._trader = trader_cls(self.userdata, session_int)
        except Exception as exc:
            raise MiniQmtDirectError("trader_construction_failed:%s" % exc) from exc
        self._trader.register_callback(self)

    # -- XtQuantTraderCallback surface (invoked on native worker threads) ----

    def on_connected(self) -> None:
        self._emit("connected", {})

    def on_disconnected(self) -> None:
        self._emit("disconnected", {})

    def on_account_status(self, status: Any) -> None:
        self._emit(
            "account_status",
            {
                "account_id": str(_attr(status, ("m_strAccountID", "account_id"), "") or ""),
                "status": int(_attr(status, ("m_nStatus", "status"), 0) or 0),
            },
        )

    def on_stock_asset(self, asset: Any) -> None:
        self._emit("asset", normalize_asset(asset))

    def on_stock_order(self, order: Any) -> None:
        self._emit("order", normalize_order(order))

    def on_stock_trade(self, trade: Any) -> None:
        self._emit("trade", normalize_trade(trade))

    def on_stock_position(self, position: Any) -> None:
        self._emit("position", normalize_position(position))

    def on_order_error(self, order_error: Any) -> None:
        self._emit(
            "order_error",
            {
                "account_id": str(
                    _attr(order_error, ("m_strAccountID", "account_id"), "") or ""
                ),
                "order_id": int(_attr(order_error, ("m_nOrderID", "order_id"), 0) or 0),
                "error_id": int(
                    _attr(order_error, ("m_nErrorID", "error_id"), 0) or 0
                ),
                "error_msg": str(
                    _attr(order_error, ("m_strErrorMsg", "error_msg"), "") or ""
                ),
            },
        )

    def on_cancel_error(self, cancel_error: Any) -> None:
        self._emit(
            "cancel_error",
            {
                "account_id": str(
                    _attr(cancel_error, ("m_strAccountID", "account_id"), "") or ""
                ),
                "order_id": int(
                    _attr(cancel_error, ("m_nOrderID", "order_id"), 0) or 0
                ),
                "order_sysid": str(
                    _attr(cancel_error, ("m_strOrderSysID", "order_sysid"), "") or ""
                ),
                "error_id": int(
                    _attr(cancel_error, ("m_nErrorID", "error_id"), 0) or 0
                ),
                "error_msg": str(
                    _attr(cancel_error, ("m_strErrorMsg", "error_msg"), "") or ""
                ),
            },
        )

    def _emit(self, kind: str, payload: Dict[str, Any]) -> None:
        payload = dict(payload)
        payload.setdefault("kind", kind)
        for handler in list(self._handlers):
            try:
                handler(kind, payload)
            except Exception:
                # A handler must never take down the callback worker thread.
                pass

    def add_handler(self, handler: Callable[[str, Dict[str, Any]], None]) -> None:
        self._handlers.append(handler)

    # -- lifecycle -------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return bool(getattr(self._trader, "connected", False))

    def start(self) -> None:
        if self._started:
            return
        self._trader.start()
        self._started = True

    def connect(self, timeout: float = 10.0, poll_interval: float = 1.0) -> int:
        """Connect to the order socket server; retry until success or timeout.

        ``connect()`` returns 0 on success (native result code), otherwise the
        last non-zero code is raised as :class:`MiniQmtDirectError`.
        """
        self.start()
        deadline = time.monotonic() + max(0.0, float(timeout))
        last = -1
        while True:
            last = int(self._trader.connect())
            if last == 0 or self.connected:
                return 0
            if time.monotonic() >= deadline:
                break
            time.sleep(poll_interval)
        raise MiniQmtDirectError("connect_failed:code=%s" % last)

    def subscribe(self) -> Any:
        """Subscribe this account for push updates (orders/trades/positions)."""
        StockAccount = self._require_stock_account()
        return self._trader.subscribe(StockAccount(self.account_id, self.account_type))

    def unsubscribe(self) -> Any:
        StockAccount = self._require_stock_account()
        return self._trader.unsubscribe(
            StockAccount(self.account_id, self.account_type)
        )

    def _require_stock_account(self) -> Any:
        mod = self._xttrader
        StockAccount = getattr(mod, "StockAccount", None)
        if StockAccount is None:
            from xtquant.xttype import StockAccount  # type: ignore

        return StockAccount

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._trader.stop()
        except Exception:
            pass

    # -- 一般下单 (normal orders) ---------------------------------------------

    def order_stock(
        self,
        stock_code: str,
        side: str,
        volume: int,
        price: float = 0.0,
        price_type: Any = PRICE_TYPE_FIX,
        strategy_name: str = "",
        order_remark: str = "",
    ) -> int:
        """Place one normal order and wait for the client ACK.

        Returns the broker order id (>0) or -1 on rejection.  This is the
        direct miniQMT 一般下单 call (``XtQuantTrader.order_stock``).
        """
        if not str(stock_code or "").strip():
            raise MiniQmtDirectError("stock_code_required")
        side_text = str(side or "").strip().upper()
        if side_text in ("BUY", "B", "买入"):
            order_type = ORDER_TYPE_BUY
        elif side_text in ("SELL", "S", "卖出"):
            order_type = ORDER_TYPE_SELL
        else:
            raise MiniQmtDirectError("side_must_be_buy_or_sell:%s" % side)
        volume_int = int(volume)
        if volume_int <= 0:
            raise MiniQmtDirectError("volume_must_be_positive")
        price_type_int = self._resolve_price_type(price_type)
        price_float = float(price or 0.0)
        StockAccount = self._require_stock_account()
        account = StockAccount(self.account_id, self.account_type)
        strategy = str(strategy_name or self.strategy_name or "").strip()
        return int(
            self._trader.order_stock(
                account,
                str(stock_code).strip(),
                order_type,
                volume_int,
                price_type_int,
                price_float,
                strategy,
                str(order_remark or ""),
            )
        )

    def order_stock_async(
        self,
        stock_code: str,
        side: str,
        volume: int,
        price: float = 0.0,
        price_type: Any = PRICE_TYPE_FIX,
        strategy_name: str = "",
        order_remark: str = "",
    ) -> int:
        """Non-blocking 一般下单; returns the request seq (ACK via handler)."""
        if not str(stock_code or "").strip():
            raise MiniQmtDirectError("stock_code_required")
        side_text = str(side or "").strip().upper()
        if side_text in ("BUY", "B", "买入"):
            order_type = ORDER_TYPE_BUY
        elif side_text in ("SELL", "S", "卖出"):
            order_type = ORDER_TYPE_SELL
        else:
            raise MiniQmtDirectError("side_must_be_buy_or_sell:%s" % side)
        volume_int = int(volume)
        if volume_int <= 0:
            raise MiniQmtDirectError("volume_must_be_positive")
        price_type_int = self._resolve_price_type(price_type)
        price_float = float(price or 0.0)
        StockAccount = self._require_stock_account()
        account = StockAccount(self.account_id, self.account_type)
        strategy = str(strategy_name or self.strategy_name or "").strip()
        return int(
            self._trader.order_stock_async(
                account,
                str(stock_code).strip(),
                order_type,
                volume_int,
                price_type_int,
                price_float,
                strategy,
                str(order_remark or ""),
            )
        )

    def _resolve_price_type(self, value: Any) -> int:
        if value is None or value == "":
            return PRICE_TYPE_FIX
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
        text = str(value).strip().upper()
        if text in PRICE_TYPE_ALIASES:
            return PRICE_TYPE_ALIASES[text]
        if text.isdigit():
            return int(text)
        raise MiniQmtDirectError("price_type_unknown:%s" % value)

    def cancel_order_stock(self, order_id: int) -> int:
        """Cancel by local order id. Returns 0 on success (see xttrader docs)."""
        StockAccount = self._require_stock_account()
        account = StockAccount(self.account_id, self.account_type)
        return int(self._trader.cancel_order_stock(account, int(order_id)))

    def cancel_order_stock_sysid(self, market: int, order_sysid: str) -> int:
        """Cancel by exchange contract id (market: 0=SH, 1=SZ)."""
        StockAccount = self._require_stock_account()
        account = StockAccount(self.account_id, self.account_type)
        return int(
            self._trader.cancel_order_stock_sysid(
                account, int(market), str(order_sysid)
            )
        )

    # -- queries ---------------------------------------------------------------

    def query_asset(self) -> Dict[str, Any]:
        StockAccount = self._require_stock_account()
        account = StockAccount(self.account_id, self.account_type)
        row = self._trader.query_stock_asset(account)
        return normalize_asset(row) if row is not None else {}

    def query_positions(self) -> List[Dict[str, Any]]:
        StockAccount = self._require_stock_account()
        account = StockAccount(self.account_id, self.account_type)
        rows = self._trader.query_stock_positions(account) or []
        return [normalize_position(r) for r in rows]

    def query_orders(self, cancelable_only: bool = False) -> List[Dict[str, Any]]:
        StockAccount = self._require_stock_account()
        account = StockAccount(self.account_id, self.account_type)
        rows = self._trader.query_stock_orders(account, cancelable_only) or []
        return [normalize_order(r) for r in rows]

    def query_trades(self) -> List[Dict[str, Any]]:
        StockAccount = self._require_stock_account()
        account = StockAccount(self.account_id, self.account_type)
        rows = self._trader.query_stock_trades(account) or []
        return [normalize_trade(r) for r in rows]

    def query_account_status(self) -> Any:
        rows = self._trader.query_account_status()
        return [
            {
                "account_id": str(_attr(r, ("m_strAccountID", "account_id"), "") or ""),
                "status": int(_attr(r, ("m_nStatus", "status"), 0) or 0),
            }
            for r in (rows or [])
        ]

    def query_account_infos(self) -> List[Dict[str, Any]]:
        rows = self._trader.query_account_infos() or []
        return [
            {
                "account_id": str(
                    _attr(r, ("m_strAccountID", "account_id"), "") or ""
                ),
                "account_type": int(
                    _attr(r, ("m_nAccountType", "account_type"), 0) or 0
                ),
            }
            for r in rows
        ]

    def snapshot(self) -> Dict[str, Any]:
        """Read-only account snapshot (asset + positions + active orders)."""
        return {
            "schema": "miniqmt.direct.snapshot.v1",
            "account_id": self.account_id,
            "connected": self.connected,
            "asset": self.query_asset(),
            "positions": self.query_positions(),
            "orders": [
                o for o in self.query_orders()
                if o["status"] in (48, 49, 50, 51, 52, 55)
            ],
            "observed_at": int(time.time()),
        }


# ---------------------------------------------------------------------------
# Shared-memory ring queue transport (verified 2026-11-28)
# ---------------------------------------------------------------------------
#
# The xtquant Python surface above is a thin wrapper: every call ends up as a
# message in a pair of memory-mapped ring-buffer files.
#
#   <userdata>\up_queue_xtquant        client -> terminal requests
#   <userdata>\down_queue_<session>    terminal -> client responses
#
# Both have the same on-disk geometry (75,497,752 bytes = 0x4800118):
#
#   0x000000 .. 0x000117   header (0x118 bytes)
#   0x000118 .. 0x800117   ring:  131072 descriptors x 64 bytes  (8 MiB)
#   0x800118 .. 0x4800117  pool: 1048576 payload blocks x 64 bytes (64 MiB)
#
# The client creates down_queue_<session> (plus a zero-byte
# down_queue_<session>__mutex) and the server maps the same file.  Requests
# are envelopes in the pool; the 64-byte envelope header is:
#
#   +0x00 u64  sequence (0 for the first message of a session)
#   +0x08 u64  action/flags (1 on client requests)
#   +0x10 u32  message type id (10001 = ConnectReq, 10003 = Entries meta ...)
#   +0x14 u32  total message size in bytes (0x100 for ConnectReq)
#   +0x18 u64  session id
#   +0x20 u64  session id (repeated)
#   +0x28 u64  client process id
#   +0x30 ..   payload
#
# Header writes advance a monotonic write cursor at +0x90 (mirrored at
# ring[131071]+0x00); +0x94 is the read cursor the *server* advances.  A free
# ring descriptor carries 8 x 0xFF in its last eight bytes.
#
# This layer is diagnostic/verification only: it never writes to a live
# queue (the pyd owns that), it decodes what is there and reports whether a
# server is actually consuming the session.

QUEUE_HEADER_SIZE = 0x118
QUEUE_SLOT_SIZE = 64
QUEUE_RING_SLOTS = 0x20000                 # 131072
QUEUE_POOL_SLOTS = 0x100000                # 1048576
QUEUE_RING_OFFSET = QUEUE_HEADER_SIZE
QUEUE_POOL_OFFSET = QUEUE_RING_OFFSET + QUEUE_RING_SLOTS * QUEUE_SLOT_SIZE
QUEUE_FILE_SIZE = QUEUE_POOL_OFFSET + QUEUE_POOL_SLOTS * QUEUE_SLOT_SIZE

QUEUE_MAGIC = b"Head"
QUEUE_WRITER_MAGIC = b"TW     \x00"
QUEUE_READER_MAGIC = b"MP     \x00"
QUEUE_FREE_MARK = b"\xff" * 8

QUEUE_OFF_RING_RECORD = 0x08               # 0x200
QUEUE_OFF_RING_SLOTS = 0x10                # 0x20000
QUEUE_OFF_FLAGS = 0x18
QUEUE_OFF_KIND = 0x28
QUEUE_OFF_WRITER = 0x40
QUEUE_OFF_READER = 0x88
QUEUE_OFF_WRITE_CURSOR = 0x90
QUEUE_OFF_READ_CURSOR = 0x94

QUEUE_CURSOR_MIRROR_SLOT = 0x1FFFF         # ring[131071], cursor at +0x00

#: Message type ids seen on the wire.
QUEUE_MSG_CONNECT_REQ = 10001              # 0x2711
QUEUE_MSG_ENTRIES = 10003                  # 0x2713
QUEUE_MSG_ENTRY = 10004                    # 0x2714

#: Envelope header layout (see the table above): seq, action, type, size,
#: session, session echo, pid -> 8+8+4+4+8+8+8 = 48 bytes.
QUEUE_ENV = "<QQIIQQQ"
QUEUE_ENVELOPE_STRUCT = _struct.Struct(QUEUE_ENV)
QUEUE_ENV_SIZE = QUEUE_ENVELOPE_STRUCT.size  # 48

#: ConnectReq total size observed on the wire (0x100 = 4 pool blocks).
QUEUE_CONNECT_REQ_SIZE = 0x100

#: How long the native client waits for ConnectResp before returning -1.
QUEUE_CONNECT_TIMEOUT_SECONDS = 3.0


class QueueFilePaths:
    """The three files that make up one client session's transport."""

    __slots__ = ("userdata", "name", "session", "up_queue", "down_queue",
                 "down_mutex", "up_mutex")

    def __init__(self, userdata: str, session: int, name: str = "xtquant"
                 ) -> None:
        self.userdata = os.path.abspath(userdata)
        self.name = str(name)
        self.session = int(session)
        self.up_queue = os.path.join(
            self.userdata, "up_queue_%s" % self.name)
        self.down_queue = os.path.join(
            self.userdata, "down_queue_%d" % self.session)
        self.down_mutex = self.down_queue + "__mutex"
        self.up_mutex = self.up_queue + "__mutex"

    def as_dict(self) -> Dict[str, str]:
        return {
            "userdata": self.userdata,
            "name": self.name,
            "session": self.session,
            "up_queue": self.up_queue,
            "down_queue": self.down_queue,
            "down_mutex": self.down_mutex,
            "up_mutex": self.up_mutex,
        }


def queue_paths(userdata: Optional[str], session: Any,
                name: str = "xtquant") -> QueueFilePaths:
    """Resolve the transport file paths for ``session`` under ``userdata``."""
    base = userdata or resolve_userdata_mini()
    return QueueFilePaths(base, session_to_int(session), name)


def read_queue_header(path: str) -> Dict[str, Any]:
    """Decode the 0x118-byte header of a queue file (never raises on short
    files: returns ``{"size": N}`` only)."""
    size = os.path.getsize(path)
    out: Dict[str, Any] = {"path": path, "size": size}
    if size < QUEUE_HEADER_SIZE:
        return out
    with open(path, "rb") as fh:
        head = fh.read(QUEUE_HEADER_SIZE)
    out.update(
        magic=head[:4],
        writer_magic=head[QUEUE_OFF_WRITER:QUEUE_OFF_WRITER + 8],
        reader_magic=head[QUEUE_OFF_READER:QUEUE_OFF_READER + 8],
        ring_record=_u32(head, QUEUE_OFF_RING_RECORD),
        ring_slots=_u32(head, QUEUE_OFF_RING_SLOTS),
        flags=_u32(head, QUEUE_OFF_FLAGS),
        kind=_u32(head, QUEUE_OFF_KIND),
        write_cursor=_u32(head, QUEUE_OFF_WRITE_CURSOR),
        read_cursor=_u32(head, QUEUE_OFF_READ_CURSOR),
    )
    out["header_ok"] = (
        out["magic"] == QUEUE_MAGIC
        and out["ring_slots"] == QUEUE_RING_SLOTS
        and out["ring_record"] == 0x200
    )
    out["sized_ok"] = size == QUEUE_FILE_SIZE
    return out


def _u32(buf: bytes, off: int) -> int:
    return _struct.unpack_from("<I", buf, off)[0]


def queue_cursors(userdata: Optional[str], session: Any,
                  name: str = "xtquant") -> Dict[str, Optional[int]]:
    """Return ``{"write": n, "read": n}`` for the session's up queue.

    ``read`` staying at 0 while ``write`` advances proves the terminal is not
    draining the client's requests (no server on the other side).
    """
    paths = queue_paths(userdata, session, name)
    if not os.path.exists(paths.up_queue):
        return {"write": None, "read": None}
    info = read_queue_header(paths.up_queue)
    if "write_cursor" not in info:
        return {"write": None, "read": None}
    return {"write": info["write_cursor"], "read": info["read_cursor"]}


def build_connect_req(session: Any, pid: Optional[int] = None,
                      sequence: int = 0) -> bytes:
    """Build the 0x100-byte ConnectReq message exactly as captured on the wire.

    Byte-for-byte layout (verified against two live captures)::

        0000000000000000 0000000000000001   seq=0, action=1
        1127000000010000                    type=10001, size=0x100
        <session:u64> <session:u64> <pid:u64>
        <192 zero bytes>
    """
    session_int = session_to_int(session)
    pid = os.getpid() if pid is None else int(pid)
    head = QUEUE_ENVELOPE_STRUCT.pack(
        sequence, 1, QUEUE_MSG_CONNECT_REQ, QUEUE_CONNECT_REQ_SIZE,
        session_int, session_int, pid)
    return head + b"\x00" * (QUEUE_CONNECT_REQ_SIZE - len(head))


def parse_envelope(block: bytes) -> Dict[str, Any]:
    """Decode a 64-byte pool block as a message envelope header."""
    if len(block) < QUEUE_ENV_SIZE:
        raise MiniQmtDirectError("envelope needs %d bytes" % QUEUE_ENV_SIZE)
    seq, action, mtype, size, sess1, sess2, pid = \
        QUEUE_ENVELOPE_STRUCT.unpack_from(block, 0)
    return {
        "sequence": seq,
        "action": action,
        "type": mtype,
        "size": size,
        "session": sess1,
        "session_echo": sess2,
        "pid": pid,
        "payload": block[QUEUE_ENV_SIZE:],
    }


def scan_queue_messages(path: str, limit: int = 32) -> List[Dict[str, Any]]:
    """Return recent message envelopes found in the pool of ``path``.

    Scans the pool backwards (newest allocations are near the end) and stops
    at ``limit`` messages.  Used for protocol verification, not production.
    """
    size = os.path.getsize(path)
    if size < QUEUE_FILE_SIZE:
        return []
    found: List[Dict[str, Any]] = []
    with open(path, "rb") as fh:
        for idx in range(QUEUE_POOL_SLOTS - 1, -1, -1):
            if len(found) >= limit:
                break
            fh.seek(QUEUE_POOL_OFFSET + idx * QUEUE_SLOT_SIZE)
            block = fh.read(QUEUE_SLOT_SIZE)
            action = _struct.unpack_from("<Q", block, 8)[0]
            if action != 1:
                continue
            mtype, msize = _struct.unpack_from("<II", block, 0x10)
            if not (0 < msize <= 64 * 1024):
                continue
            if mtype < 1000 or mtype > 0xFFFF:
                continue
            env = parse_envelope(block)
            env["pool_index"] = idx
            found.append(env)
    return found


def activation_report(userdata: Optional[str], session: Any,
                      name: str = "xtquant") -> Dict[str, Any]:
    """Explain whether the terminal-side XtQuantServer can serve ``session``.

    The native client's ``connect()`` returns -1 after ~3 s when either
    (a) the up queue is missing/not drained by a server, or (b) the session
    file never gets mapped by the server.  This report names which of those
    is true on this machine, so operators can see the real gate instead of a
    bare -1.
    """
    paths = queue_paths(userdata, session, name)
    report: Dict[str, Any] = {"paths": paths.as_dict(), "checks": {}}

    up = read_queue_header(paths.up_queue) if os.path.exists(paths.up_queue) else None
    report["checks"]["up_queue_present"] = bool(up)
    report["checks"]["up_queue_sized"] = bool(up and up.get("sized_ok"))
    report["checks"]["up_queue_headers_ok"] = bool(up and up.get("header_ok"))

    down = (read_queue_header(paths.down_queue)
            if os.path.exists(paths.down_queue) else None)
    report["checks"]["down_queue_present"] = bool(down)
    report["checks"]["down_queue_sized"] = bool(down and down.get("sized_ok"))
    report["checks"]["down_mutex_present"] = os.path.exists(paths.down_mutex)

    if up and "write_cursor" in up:
        report["checks"]["client_wrote_requests"] = up["write_cursor"] > 0
        report["checks"]["server_drained_requests"] = up["read_cursor"] > 0
        report["cursors"] = {"write": up["write_cursor"],
                             "read": up["read_cursor"]}

    messages = scan_queue_messages(paths.up_queue) if up else []
    report["messages"] = [
        {k: m[k] for k in ("type", "size", "session", "pid", "pool_index")}
        for m in messages[:8]
    ]

    if not up:
        verdict = "no_up_queue: the terminal-side XtQuantServer has not " \
                  "created its request queue for this userdata dir"
    elif up.get("read_cursor", 0) == 0 and up.get("write_cursor", 0) > 0:
        verdict = "server_not_draining: requests are written but no server " \
                  "advances the read cursor"
    elif not down:
        verdict = "no_session_file: the client has not created its " \
                  "down_queue_<session>"
    else:
        verdict = "transport_looks_usable"
    report["verdict"] = verdict
    return report
