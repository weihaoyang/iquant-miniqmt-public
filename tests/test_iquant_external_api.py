# -*- coding: utf-8 -*-
"""Offline tests for quant_runtime...iquant_external_api."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_runtime.infrastructure.qmt_transport import iquant_external_api as api


class FakeBson:
    @staticmethod
    def encode(obj: Any) -> bytes:
        return json.dumps(obj, sort_keys=True).encode()

    @staticmethod
    def decode(raw: bytes) -> Any:
        return json.loads(raw.decode()) if raw else {}


# mimic the real module surface: xtquant.xtbson has .BSON.encode/.decode
FakeBson.BSON = FakeBson


class FakeClient:
    def __init__(self) -> None:
        self.calls = []
        self.formulas = []
        self.callbacks = []
        self._connected = True

    def is_connected(self) -> bool:
        return self._connected

    def set_remote_addr(self, host, port) -> None:
        self.calls.append(("set_remote_addr", host, port))

    def reset(self) -> None:
        self.calls.append(("reset",))

    def connect_ex(self):
        return True, ""

    def createFormula(self, rid, payload) -> None:
        self.formulas.append((rid, json.loads(payload.decode())))

    def register_external_resp_callback(self, cid, cb) -> bool:
        self.callbacks.append((cid, cb))
        return True

    def callFormula(self, rid, cmd, payload):
        body = json.loads(payload.decode())
        self.calls.append((rid, cmd, body))
        if cmd == "gettradedetail":
            return FakeBson.encode({"result": [{"m_strAccountID": body["accountid"]}]})
        return FakeBson.encode({})


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> api.IQuantRpcClient:
    fake = FakeClient()

    class FakeXtdata(object):
        @staticmethod
        def get_client():
            return fake

    monkeypatch.setattr(api.IQuantRpcClient, "_bootstrap",
                        lambda self: (FakeXtdata, FakeBson))
    c = api.IQuantRpcClient(root=r"F:\fake", port=58600)
    c.connect()
    c.fake = fake
    return c


def test_op_type_constants() -> None:
    assert api.OP_TYPE_STOCK_BUY == 23
    assert api.OP_TYPE_STOCK_SELL == 24
    assert api.ORDER_TYPE_STOCK == 1101
    assert api.PR_TYPE_FIX == 11


def test_passorder_payload_matches_official_shape(client) -> None:
    client.passorder("ACCOUNT_STOCK", "600519.SH", 100, 1500.0)
    rid, cmd, body = client.fake.calls[-1]
    assert cmd == "passorder"
    assert body["optype"] == 23 and body["ordertype"] == 1101
    assert body["accountid"] == "ACCOUNT_STOCK"
    assert body["ordercode"] == "600519.SH"
    assert body["prtype"] == 11
    assert body["modelprice"] == 1500.0
    assert body["volume"] == 100
    assert isinstance(body["ordertime"], int) and body["ordertime"] > 0
    assert set(body) == {"optype", "ordertype", "accountid", "ordercode",
                         "prtype", "modelprice", "volume", "ordertime"}


def test_sell_uses_op_type_24(client) -> None:
    client.sell("ACCOUNT_STOCK", "600519.SH", 200, 1600.0)
    assert client.fake.calls[-1][2]["optype"] == 24


def test_trade_detail_returns_rows(client) -> None:
    rows = client.trade_detail("ACCOUNT_STOCK", "account")
    assert rows and rows[0]["m_strAccountID"] == "ACCOUNT_STOCK"
    _, cmd, body = client.fake.calls[-1]
    assert cmd == "gettradedetail"
    assert body["datatype"] == "account"
    assert body["accounttype"] == "stock"


def test_create_formula_registers_session(client) -> None:
    assert client.create_formula("req-1", "demo") is True
    assert client.session == "req-1"
    assert client.fake.formulas == [("req-1", {"formulaname": "demo"})]


def test_callback_registration_id_zero(client) -> None:
    got = []

    def handler(t, d, e):
        got.append((t, d, e))

    assert client.register_trade_callback(0, handler) is True
    cid, cb = client.fake.callbacks[0]
    assert cid == 0
    assert cb("ordercallback", FakeBson.encode({"a": 1}), "") is True
    assert got == [("ordercallback", {"a": 1}, "")]


def test_agent_client_roundtrip() -> None:
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        conn, _ = srv.accept()
        f = conn.makefile("rwb")
        line = f.readline()
        req = json.loads(line.decode())
        f.write(json.dumps({"ok": True, "echo": req["cmd"]}).encode() + b"\n")
        f.flush()
        conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    out = api.IQuantAgentClient(port=port, transport="tcp").ping()
    t.join(2)
    srv.close()
    assert out == {"ok": True, "echo": "ping"}


def test_agent_client_reports_unreachable() -> None:
    with pytest.raises(api.IQuantApiError):
        api.IQuantAgentClient(port=1, timeout=0.3, transport="tcp").ping()


# ---- heartbeat-carried port -----------------------------------------------

def test_resolve_agent_port_reads_heartbeat(tmp_path: Path) -> None:
    hb = tmp_path / "agent.json"
    hb.write_text(json.dumps({"port": 58684}), encoding="utf-8")
    assert api.resolve_agent_port(str(hb), default=59777) == 58684


def test_resolve_agent_port_ignores_stale_heartbeat(tmp_path: Path) -> None:
    hb = tmp_path / "agent.json"
    hb.write_text(json.dumps({"port": 58684}), encoding="utf-8")
    old = time.time() - 3600
    os.utime(str(hb), (old, old))
    assert api.resolve_agent_port(str(hb), default=59777) == 59777


def test_resolve_agent_port_falls_back_without_heartbeat(tmp_path: Path) -> None:
    assert api.resolve_agent_port(str(tmp_path / "nope.json"),
                                  default=59777) == 59777


def test_agent_client_cancel_and_last_order_shape() -> None:
    """The agent client must expose the official cancel/last-order commands."""
    sent = []

    class Recorder(api.IQuantAgentClient):
        def _request(self, payload):
            sent.append(payload)
            return {"ok": True}

    c = Recorder()
    c.cancel('ORDER_ID_EXAMPLE', account="ACCOUNT_STOCK")
    c.last_order_id("ACCOUNT_STOCK")
    c.can_cancel("ORDER_ID_EXAMPLE")
    assert sent[0] == {"cmd": "cancel", "order_id": "ORDER_ID_EXAMPLE",
                       "account": "ACCOUNT_STOCK", "account_type": "stock"}
    assert sent[1] == {"cmd": "last_order_id", "account": "ACCOUNT_STOCK",
                       "datatype": "order"}
    assert sent[2]["cmd"] == "can_cancel"


def test_readiness_shape(tmp_path: Path) -> None:
    rep = api.readiness(str(tmp_path))
    assert set(rep) >= {"root", "rpc", "agent", "stale_python_libs_path"}
    assert isinstance(rep["stale_python_libs_path"], list)


def test_agent_mailbox_roundtrip(tmp_path: Path) -> None:
    """The mailbox transport: client writes cmd_<id>.json, agent writes resp."""
    box = tmp_path / "agent_mailbox"
    box.mkdir()
    client = api.IQuantAgentClient(mailbox=str(box), timeout=3.0)

    def fake_agent() -> None:
        # emulate the in-terminal timer: drain commands, answer them
        import time as _t

        deadline = _t.time() + 2.0
        while _t.time() < deadline:
            try:
                names = os.listdir(str(box))
            except OSError:
                names = []
            for name in names:
                if not (name.startswith("cmd_") and name.endswith(".json")):
                    continue
                p = box / name
                try:
                    req = json.loads(p.read_text(encoding="utf-8"))
                    rid = name[4:-5]
                    (box / ("resp_%s.json" % rid)).write_text(
                        json.dumps({"ok": True, "cmd": req["cmd"]}),
                        encoding="utf-8")
                    p.unlink()
                except OSError:
                    continue
                return
            _t.sleep(0.02)

    th = threading.Thread(target=fake_agent, daemon=True)
    th.start()
    out = client.ping()
    th.join(3)
    assert out == {"ok": True, "cmd": "ping"}


def test_agent_mailbox_timeout(tmp_path: Path) -> None:
    box = tmp_path / "agent_mailbox"
    box.mkdir()
    with pytest.raises(api.IQuantApiError):
        api.IQuantAgentClient(mailbox=str(box), timeout=0.4).ping()


def test_discover_formula_finds_live_id(client) -> None:
    # fake server: only the id ending in _0003007 answers with rows
    class LiveClient(FakeClient):
        def callFormula(self, rid, cmd, payload):
            body = json.loads(payload.decode())
            key = rid.decode("gbk", "replace") if isinstance(rid, bytes) else rid
            self.calls.append((key, cmd, body))
            if cmd == "gettradedetail" and key.endswith("_0003007"):
                return FakeBson.encode({"result": [{"m_strAccountID": body["accountid"]}]})
            return FakeBson.encode({})

    live = LiveClient()
    client._client = live
    rid = client.discover_formula(py_path=r"F:\x\NAUTILUS_QMT_ENTRY.py",
                                  stock_code="000300", max_seq=12,
                                  account_id="ACCOUNT_STOCK")
    assert rid is not None
    key = rid.decode("gbk", "replace") if isinstance(rid, bytes) else rid
    assert key.endswith("_0003007")
    assert client.session == rid


def test_discover_formula_returns_none_when_idle(client) -> None:
    class Silent(FakeClient):
        def callFormula(self, rid, cmd, payload):
            return FakeBson.encode({})

    client._client = Silent()
    assert client.discover_formula(py_path=r"F:\x\NAUTILUS_QMT_ENTRY.py",
                                   stock_code="000300", max_seq=5) is None


def test_latency_probe_reports_shape(client) -> None:
    client.session = "rid"
    out = client.latency_probe(rounds=3, account_id="ACCOUNT_STOCK")
    assert out["rounds"] == 3
    assert out["rows"] == 1
    assert 0 <= out["min_ms"] <= out["median_ms"] <= out["max_ms"]
