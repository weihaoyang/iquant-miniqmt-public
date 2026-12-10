# coding=utf-8
"""Standard QmtLink v1 HTTP bridge backed by a local miniQMT / XtQuant client.

Provides a lightweight, loopback-only JSON HTTP interface compatible with
QuantStudio's ``QmtLink v1`` connector (``/api/v1/health``,
``/api/v1/account/asset``, ``/api/v1/account/positions``,
``/api/v1/account/trades``, ``/api/v1/market/quotes``).

By default, ``auto_entitlement=False`` so standard official ``miniQMT``
``userdata_mini`` or broker-authorized terminals are accessed strictly through
vendor-documented ``xtquant`` interfaces without modifying terminal configs.
"""
from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Protocol

from quant_runtime.infrastructure.qmt_transport import native_xtquant as nx


class BridgeBackend(Protocol):
    def health(self) -> Dict[str, Any]: ...
    def asset(self) -> Optional[Dict[str, Any]]: ...
    def positions(self) -> List[Dict[str, Any]]: ...
    def trades(self) -> List[Dict[str, Any]]: ...
    def quotes(self, symbols: List[str]) -> List[Dict[str, Any]]: ...


@dataclass
class MiniQmtBridgeBackend:
    """Adapter exposing a standard NativeMiniQmtClient over QmtLink v1 schema."""

    client: Any
    account: str
    mock: bool = False
    quote_reader: Optional[Callable[[List[str]], List[Dict[str, Any]]]] = None

    @classmethod
    def from_userdata(
        cls,
        account: str,
        userdata: str = "",
        root: str = "",
        account_type: str | int = "STOCK",
        *,
        auto_entitlement: bool = False,
        mock: bool = False,
    ) -> "MiniQmtBridgeBackend":
        from quant_runtime.infrastructure.qmt_transport.native_client import NativeMiniQmtClient

        resolved_root = root
        if userdata and not resolved_root:
            import os

            resolved_root = os.path.dirname(os.path.abspath(userdata))
        client = NativeMiniQmtClient(
            account=account,
            account_type=account_type,
            root=resolved_root,
            auto_entitlement=auto_entitlement,
        )
        client.connect()
        client.subscribe()
        return cls(client=client, account=account, mock=mock)

    def health(self) -> Dict[str, Any]:
        ok = False
        try:
            ok = bool(self.client.healthy())
        except Exception:
            ok = False
        return {
            "qmt_connected": ok,
            "mock": bool(self.mock),
            "transport": "miniqmt_native",
            "account_id": self.account,
        }

    def asset(self) -> Dict[str, Any]:
        info = self.client.account_info()
        if not info:
            raise ValueError("miniQMT did not return stock asset")
        account_id = str(info.get("account") or self.account)
        return {
            "account_id": account_id,
            "cash": info.get("cash", 0),
            "total_asset": info.get("total_asset", 0),
            "market_value": info.get("market_value", 0),
            "frozen_cash": info.get("frozen_cash", 0),
        }

    def positions(self) -> List[Dict[str, Any]]:
        rows = self.client.positions() or []
        out: List[Dict[str, Any]] = []
        for row in rows:
            total = int(row.get("volume") or 0)
            avail = int(row.get("can_use_volume") or 0)
            frozen = max(0, total - avail)
            out.append(
                {
                    "account_id": self.account,
                    "symbol": str(row.get("code") or ""),
                    "quantity": total,
                    "available_quantity": avail,
                    "frozen_quantity": frozen,
                    "open_price": row.get("open_price", 0),
                    "market_value": row.get("market_value", 0),
                }
            )
        return out

    def trades(self) -> List[Dict[str, Any]]:
        raw_trades = None
        if hasattr(self.client, "_trader") and self.client._trader is not None:
            try:
                raw_trades = self.client._trader.query_stock_trades(self.client._account_obj)
            except Exception:
                raw_trades = None
        if raw_trades is None:
            raw_trades = self.client.deals() or []
        out: List[Dict[str, Any]] = []
        for row in raw_trades:
            flat = nx.normalize_credit(row) if not isinstance(row, dict) else row
            qty = int(flat.get("traded_volume") or flat.get("volume") or 0)
            out.append(
                {
                    "account_id": str(flat.get("account_id") or self.account),
                    "symbol": str(flat.get("stock_code") or flat.get("code") or ""),
                    "order_type": flat.get("order_type"),
                    "quantity": qty,
                    "price": flat.get("traded_price") if flat.get("traded_price") is not None else flat.get("price"),
                    "trade_id": str(flat.get("traded_id") or flat.get("order_id") or ""),
                    "order_sysid": str(flat.get("order_sysid") or ""),
                    "traded_time": flat.get("traded_time"),
                }
            )
        return out

    def quotes(self, symbols: List[str]) -> List[Dict[str, Any]]:
        clean = [str(s).strip() for s in symbols if str(s).strip()]
        if not clean:
            return []
        if self.quote_reader is not None:
            return list(self.quote_reader(clean))
        try:
            from xtquant import xtdata  # type: ignore

            ticks = xtdata.get_full_tick(clean) or {}
            return [{"symbol": sym, **ticks[sym]} for sym in clean if sym in ticks]
        except Exception:
            return []


def create_qmtlink_server(
    backend: BridgeBackend,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    api_key: str = "",
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer serving the QmtLink v1 JSON contract."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send(self, code: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if not api_key:
                return True
            supplied = self.headers.get("X-API-Key") or ""
            return hmac.compare_digest(supplied, api_key)

        def _dispatch(self, method: str) -> None:
            if not self._authorized():
                self._send(401, {"ok": False, "error": "unauthorized"})
                return
            path = self.path.split("?", 1)[0]
            try:
                if method == "GET" and path == "/api/v1/health":
                    self._send(200, {"ok": True, "data": backend.health()})
                    return
                if method == "GET" and path == "/api/v1/account/asset":
                    self._send(200, {"ok": True, "data": backend.asset()})
                    return
                if method == "GET" and path == "/api/v1/account/positions":
                    self._send(200, {"ok": True, "data": backend.positions()})
                    return
                if method == "GET" and path == "/api/v1/account/trades":
                    self._send(200, {"ok": True, "data": backend.trades()})
                    return
                if method == "POST" and path == "/api/v1/market/quotes":
                    length = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    syms = body.get("symbols") or []
                    self._send(200, {"ok": True, "data": backend.quotes(list(syms))})
                    return
                self._send(404, {"ok": False, "error": "not_found"})
            except ValueError as exc:
                self._send(503, {"ok": False, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"ok": False, "error": str(exc)})

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

    return ThreadingHTTPServer((host, port), Handler)
