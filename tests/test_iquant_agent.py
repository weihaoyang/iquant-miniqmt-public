# -*- coding: utf-8 -*-
"""Offline tests for the in-terminal agent's command path.

The platform only calls the agent on market events; these tests exercise the
exact code that runs on those events: accept -> read JSON line -> dispatch ->
reply, with fake in-process trade backends standing in for passorder /
get_trade_detail_data.
"""
from __future__ import annotations

import importlib.util
import json
import socket
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGENT_PATH = (ROOT / "quant_runtime" / "infrastructure" / "qmt_transport"
              / "iquant_agent_strategy.py")


def load_agent():
    spec = importlib.util.spec_from_file_location("iquant_agent_test",
                                                  str(AGENT_PATH))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = load_agent()
    mod.HEARTBEAT = str(tmp_path / "agent.json")
    mod.BASE = str(tmp_path)
    mod._CONNS = []
    calls = []

    def fake_passorder(*args):
        calls.append(args)

    class Row(object):
        def __init__(self):
            self.m_strAccountID = "ACCOUNT_STOCK"
            self.m_dAvailable = 0.0

    def fake_detail(account, account_type, datatype, strategy=""):
        return [Row()]

    mod.passorder = fake_passorder
    mod.get_trade_detail_data = fake_detail
    mod.STATE["C"] = object()
    mod._calls = calls
    yield mod
    try:
        if mod._SRV is not None:
            mod._SRV.close()
    except Exception:
        pass
    mod._SRV = None
    for sock, _buf, _t in list(mod._CONNS):
        try:
            sock.close()
        except Exception:
            pass
    mod._CONNS = []


def _serve(mod, request: dict, expect: int = 1) -> dict:
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.setblocking(False)
    mod._SRV = srv
    port = srv.getsockname()[1]
    cli = socket.create_connection(("127.0.0.1", port), timeout=5)
    cli.sendall((json.dumps(request) + "\n").encode())
    time.sleep(0.05)
    resp = None
    for _ in range(20):
        mod._serve_once()
        cli.settimeout(0.3)
        try:
            line = cli.makefile("rb").readline()
        except Exception:
            line = b""
        if line:
            resp = json.loads(line.decode())
            break
        time.sleep(0.05)
    cli.close()
    srv.close()
    mod._SRV = None
    assert resp is not None, "agent did not answer"
    return resp


def test_ping(agent) -> None:
    out = _serve(agent, {"cmd": "ping"})
    assert out["ok"] is True
    assert out["account"] == agent.ACCOUNT


def test_account_query_uses_native_detail(agent) -> None:
    out = _serve(agent, {"cmd": "account", "account": "ACCOUNT_STOCK"})
    assert out["ok"] is True
    assert out["rows"][0]["m_strAccountID"] == "ACCOUNT_STOCK"
    assert out["rows"][0]["m_dAvailable"] == 0.0


def test_order_calls_native_passorder(agent) -> None:
    out = _serve(agent, {"cmd": "order", "code": "600519.SH", "side": "buy",
                         "volume": 100, "price": 0.01, "price_type": 11})
    assert out["ok"] is True
    assert agent._calls, "passorder was not called"
    args = agent._calls[0]
    assert args[0] == 23          # opType buy
    assert args[1] == 1101        # stock account
    assert args[3] == "600519.SH"
    assert args[4] == 11          # fixed price
    assert args[5] == 0.01
    assert args[6] == 100


def test_sell_maps_op_type_24(agent) -> None:
    out = _serve(agent, {"cmd": "order", "code": "600519.SH", "side": "sell",
                         "volume": 200, "price": 1600.0})
    assert out["ok"] is True
    assert agent._calls[0][0] == 24


def test_unknown_command_is_rejected(agent) -> None:
    out = _serve(agent, {"cmd": "nope"})
    assert out["ok"] is False
    assert "unknown cmd" in out["error"]


def test_heartbeat_is_written(agent, tmp_path: Path) -> None:
    agent._heartbeat(phase="test")
    data = json.loads((tmp_path / "agent.json").read_text(encoding="utf-8"))
    assert data["phase"] == "test"
    assert data["account"] == agent.ACCOUNT


# ---- row flattening / cancel / auxiliary commands ---------------------------

def test_row_to_dict_reads_platform_attributes() -> None:
    """Platform rows are C++ wrappers: vars() is empty, fields are attributes.

    This mirrors the live shape observed on 2026-11-28 (``m_dAvailable``,
    ``m_strAccountID``) and the junk names dir() also returns.
    """
    mod = load_agent()

    class Wrapper(object):
        m_strAccountID = "ACCOUNT_STOCK"
        m_dAvailable = 0.0
        m_bEnable = True

        def __dir__(self):
            return ["m_strAccountID", "m_dAvailable", "m_bEnable", "1", "-1",
                    "someMethod"]

        def someMethod(self):
            return 1

    row = mod._row_to_dict(Wrapper())
    assert row == {"m_strAccountID": "ACCOUNT_STOCK",
                   "m_dAvailable": 0.0,
                   "m_bEnable": True}


def test_cancel_uses_native_cancel(agent) -> None:
    seen = []

    def fake_cancel(order_id, account, account_type, ctx):
        seen.append((order_id, account, account_type, ctx))

    agent.cancel = fake_cancel
    out = _serve(agent, {"cmd": "cancel", "order_id": 'ORDER_ID_EXAMPLE'})
    assert out["ok"] is True
    assert seen and seen[0][0] == "ORDER_ID_EXAMPLE"
    assert seen[0][1] == "ACCOUNT_STOCK"
    assert seen[0][2] == "stock"


def test_cancel_requires_order_id(agent) -> None:
    out = _serve(agent, {"cmd": "cancel"})
    assert out["ok"] is False
    assert "order_id" in out["error"]


def test_last_order_id_command(agent) -> None:
    agent.get_last_order_id = lambda acct, atype, dt: "ORDER_ID_EXAMPLE"
    out = _serve(agent, {"cmd": "last_order_id"})
    assert out["ok"] is True
    assert out["order_id"] == "ORDER_ID_EXAMPLE"


def test_can_cancel_command(agent) -> None:
    agent.can_cancel_order = lambda oid, acct, atype: True
    out = _serve(agent, {"cmd": "can_cancel", "order_id": "ORDER_ID_EXAMPLE"})
    assert out["ok"] is True
    assert out["can_cancel"] is True


# ---- serving window ---------------------------------------------------------

def _fake_localtime(weekday: int, hh: int, mm: int):
    # struct_time carries tm_hour/tm_min/tm_wday as attributes.
    return time.struct_time((2026, 11, 28, hh, mm, 0, weekday, 330, 0))


def test_window_is_zero_during_session(monkeypatch) -> None:
    mod = load_agent()
    monkeypatch.delenv("IQUANT_AGENT_WINDOW_S", raising=False)
    monkeypatch.setattr(mod.time, "localtime",
                        lambda *a: _fake_localtime(0, 10, 30))
    mod.STATE["ticks"] = 5          # not the first callback
    assert mod._window_seconds() == 0.0


def test_first_tick_always_opens_a_window(monkeypatch) -> None:
    """Even mid-session, the first callback must be reachable by a client."""
    mod = load_agent()
    monkeypatch.delenv("IQUANT_AGENT_WINDOW_S", raising=False)
    monkeypatch.setattr(mod.time, "localtime",
                        lambda *a: _fake_localtime(0, 10, 30))
    mod.STATE["ticks"] = 1
    assert mod._window_seconds() > 0


def test_window_blocks_off_session(monkeypatch) -> None:
    mod = load_agent()
    monkeypatch.delenv("IQUANT_AGENT_WINDOW_S", raising=False)
    monkeypatch.setattr(mod.time, "localtime",
                        lambda *a: _fake_localtime(5, 3, 20))
    mod.STATE["ticks"] = 3
    assert mod._window_seconds() > 0


def test_window_env_override(monkeypatch) -> None:
    mod = load_agent()
    monkeypatch.setenv("IQUANT_AGENT_WINDOW_S", "5")
    assert mod._window_seconds() == 5.0
