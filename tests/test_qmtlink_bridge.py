# coding=utf-8
"""Offline tests for the QmtLink v1 compatible HTTP bridge."""
from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_runtime.infrastructure.qmt_transport.native_client import NativeMiniQmtClient  # noqa: E402
from quant_runtime.infrastructure.qmt_transport.qmtlink_bridge import (  # noqa: E402
    MiniQmtBridgeBackend,
    create_qmtlink_server,
)
from tests.test_native_client import FakeConstant, FakeTrader  # noqa: E402


class _FakeStockAccount:
    def __init__(self, account, kind="STOCK"):
        self.account_id = account
        self.account_type = kind


def _build_client(account="1000000001") -> NativeMiniQmtClient:
    c = NativeMiniQmtClient(account=account, auto_entitlement=False)
    c._xtconstant = FakeConstant
    c._trader = FakeTrader()
    c._account_obj = _FakeStockAccount(account)
    return c


def _http_json(url: str, *, method: str = "GET", headers=None, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_qmtlink_bridge_endpoints_and_api_key():
    client = _build_client("1000000001")
    client._trader.query_stock_trades = lambda _acc: [
        SimpleNamespace(
            account_id="1000000001",
            stock_code="600519.SH",
            order_type=23,
            traded_volume=100,
            traded_price=1500.0,
            traded_id="TRD-1",
            order_sysid="SYS-1",
            traded_time="20261210103000",
        )
    ]
    backend = MiniQmtBridgeBackend(
        client=client,
        account="1000000001",
        mock=False,
        quote_reader=lambda syms: [{"symbol": s, "lastPrice": 1500.0} for s in syms],
    )
    server = create_qmtlink_server(backend, host="127.0.0.1", port=0, api_key="secret-k")
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}/api/v1"
        try:
            _http_json(f"{base}/health")
            assert False, "expected 401 without X-API-Key"
        except urllib.error.HTTPError as exc:
            assert exc.code == 401

        hdr = {"X-API-Key": "secret-k"}
        st, health = _http_json(f"{base}/health", headers=hdr)
        assert st == 200 and health["ok"] is True
        assert health["data"]["qmt_connected"] is True
        assert health["data"]["mock"] is False

        _, asset = _http_json(f"{base}/account/asset", headers=hdr)
        assert asset["data"]["account_id"] == "ACCOUNT_STOCK"
        assert asset["data"]["total_asset"] == 200.0

        _, positions = _http_json(f"{base}/account/positions", headers=hdr)
        assert positions["data"][0]["symbol"] == "600519.SH"
        assert positions["data"][0]["quantity"] == 100
        assert positions["data"][0]["available_quantity"] == 100
        assert positions["data"][0]["frozen_quantity"] == 0

        _, trades = _http_json(f"{base}/account/trades", headers=hdr)
        assert trades["data"][0]["trade_id"] == "TRD-1"
        assert trades["data"][0]["order_sysid"] == "SYS-1"

        _, quotes = _http_json(
            f"{base}/market/quotes", method="POST", headers=hdr, body={"symbols": ["600519.SH"]}
        )
        assert quotes["data"][0]["symbol"] == "600519.SH"
    finally:
        server.shutdown()
        server.server_close()
