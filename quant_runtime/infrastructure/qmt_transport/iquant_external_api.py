# -*- coding: utf-8 -*-
"""External order/trade API for a single iQuant install ("make iQuant miniQMT").

Two transports are supported, both verified against the installed client:

1. **RPC** (``IQuantRpcClient``) -- the terminal's own ``IPythonApiServer``.
   ``xtquant.xtdata`` ships the client (``IPythonApiClient``); connecting to
   127.0.0.1:58600 (terminal) or :58610 (miniquote) gives the exact command
   surface the strategy API uses:

       passorder / algo_passorder / smart_algo_passorder
       cancel / cancel_task / canCancelOrder
       gettradedetail / setaccount / setautotradecallback / getcallbackcache

   ``passorder`` payload (BSON), copied from ``qmttools/functions.py``::

       {"optype": 23, "ordertype": 1101, "accountid": "...",
        "ordercode": "600519.SH", "prtype": 11, "modelprice": 1500.0,
        "volume": 100, "ordertime": <ms>}

   Dispatch requires a **running strategy instance** in the terminal
   (``FormulaManager``): without one every call returns ``{}`` and the client
   prints ``passorder cp, formula instance not found``.

2. **Agent** (``IQuantAgentClient``) -- a resident strategy (see
   ``iquant_agent_strategy.py``) inside the terminal that exposes the same
   operations over TCP 127.0.0.1:59777 as one-JSON-per-line.  This is the
   recommended production shape: the terminal keeps the account session and
   the order engine, external scripts just call the agent.

Both are standalone: nothing here is wired into ``BigQmtGateway``.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_IQUANT_ROOT = r"<IQUANT_ROOT>"

#: Terminal strategy RPC (se::IPythonApiServer in XtItClient.exe).
RPC_PORT_TERMINAL = 58600
#: miniquote copy of the same server.
RPC_PORT_MINIQUOTE = 58610
#: Preferred TCP port of the in-terminal agent strategy.  The agent binds an
#: ephemeral port when this one is taken and publishes the real one in the
#: heartbeat, so clients should resolve it through :func:`resolve_agent_port`.
AGENT_PORT = 59777
#: Artifact root shared with the in-terminal agent (heartbeat + mailbox).
AGENT_DIR = r"<EVIDENCE_DIR>"
AGENT_HEARTBEAT = AGENT_DIR + r"\iquant_agent.json"


def resolve_agent_port(heartbeat: str = AGENT_HEARTBEAT,
                       default: int = AGENT_PORT) -> int:
    """Port the live agent announced in its heartbeat.

    The strategy cannot read files (the terminal sandbox forbids it), but it can
    write the heartbeat, so the port travels one way and the client follows it.
    A stale heartbeat is ignored in favour of ``default``.
    """
    try:
        with open(heartbeat, "rb") as fh:
            raw = fh.read()
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return default
    port = data.get("port")
    if not isinstance(port, int) or not (1 <= port <= 65535):
        return default
    if time.time() - os.path.getmtime(heartbeat) > 900:
        return default
    return port

#: opType values (official Python API doc, iQuant v3.3.5).
OP_TYPE_STOCK_BUY = 23
OP_TYPE_STOCK_SELL = 24
OP_TYPE_STOCK_COMBO_BUY = 25
OP_TYPE_STOCK_COMBO_SELL = 26
OP_TYPE_CREDIT_BUY = 27
OP_TYPE_CREDIT_SELL = 28
OP_TYPE_OPTION_BUY_OPEN = 50
OP_TYPE_OPTION_SELL_CLOSE = 51
OP_TYPE_OPTION_SELL_OPEN = 52

#: orderType: 1101 = 股票 (stock) account, per the same doc.
ORDER_TYPE_STOCK = 1101

#: prType (price type) values used by the bridge/策略 API.
PR_TYPE_LATEST = 5
PR_TYPE_FIX = 11
PR_TYPE_SH_CONVERT_5_CANCEL = 42
PR_TYPE_SH_CONVERT_5_LIMIT = 43
PR_TYPE_PEER_PRICE_FIRST = 44
PR_TYPE_MINE_PRICE_FIRST = 45
PR_TYPE_SZ_INSTBUSI_RESTCANCEL = 46
PR_TYPE_SZ_CONVERT_5_CANCEL = 47
PR_TYPE_SZ_FULL_OR_CANCEL = 48


class IQuantApiError(RuntimeError):
    """External API could not be established or the call failed."""


@dataclass
class IQuantRpcClient:
    """RPC client for the terminal's IPythonApiServer (strategies' own channel)."""

    root: str = DEFAULT_IQUANT_ROOT
    port: int = RPC_PORT_TERMINAL
    session: str = ""
    _client: Any = field(default=None, init=False, repr=False)

    # -- bootstrap -----------------------------------------------------------
    def _site_packages(self) -> str:
        return os.path.join(self.root, "bin.x64", "Lib", "site-packages")

    def _bootstrap(self) -> Tuple[Any, Any]:
        sp = self._site_packages()
        pkg = os.path.join(sp, "xtquant")
        if not os.path.isdir(pkg):
            raise IQuantApiError("xtquant package not found under %s" % pkg)
        for d in (pkg, os.path.join(self.root, "bin.x64")):
            try:
                os.add_dll_directory(d)  # type: ignore[attr-defined]
            except Exception:
                pass
        for name in [m for m in list(sys.modules)
                     if m == "xtquant" or m.startswith("xtquant.")]:
            del sys.modules[name]
        if sp not in sys.path:
            sys.path.insert(0, sp)
        import xtquant.xtdata as xtdata  # type: ignore
        from xtquant import xtbson as bson  # type: ignore
        return xtdata, bson

    # -- connection ----------------------------------------------------------
    def connect(self, port: Optional[int] = None) -> "IQuantRpcClient":
        xtdata, bson = self._bootstrap()
        self._bson = bson
        self._xtdata = xtdata
        client = xtdata.get_client()
        target = int(port or self.port)
        if target:
            client.set_remote_addr("localhost", target)
            client.reset()
            client.connect_ex()
        if not client.is_connected():
            raise IQuantApiError("cannot reach IPythonApiServer on 127.0.0.1:%d"
                                 % target)
        self._client = client
        self.port = target
        return self

    @property
    def connected(self) -> bool:
        return bool(self._client is not None and self._client.is_connected())

    # -- helpers -------------------------------------------------------------
    def _ensure(self) -> None:
        if self._client is None:
            raise IQuantApiError("connect() first")

    def _call(self, cmd: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._ensure()
        raw = self._client.callFormula(
            self.session or "", cmd, self._bson.BSON.encode(payload))
        if not raw:
            return {}
        return self._bson.BSON.decode(raw) or {}

    # -- formula plumbing ----------------------------------------------------
    def create_formula(self, request_id: str, name: str = "") -> bool:
        self._ensure()
        self.session = request_id
        try:
            self._client.createFormula(
                request_id,
                self._bson.BSON.encode({"formulaname": name or request_id}))
            return True
        except Exception as exc:
            raise IQuantApiError("createFormula failed: %r" % (exc,))

    def register_trade_callback(self, callback_id: int = 0,
                               handler: Optional[Any] = None) -> bool:
        self._ensure()
        state = {"n": 0}

        def _cb(msg_type, data, error):
            state["n"] += 1
            if handler is not None:
                try:
                    decoded = self._bson.BSON.decode(data) if data else {}
                except Exception:
                    decoded = {}
                handler(msg_type, decoded, error)
            return True

        try:
            return bool(self._client.register_external_resp_callback(
                int(callback_id), _cb))
        except Exception as exc:
            raise IQuantApiError("register callback failed: %r" % (exc,))

    # -- trade API -----------------------------------------------------------
    def set_account(self, account_id: str) -> Dict[str, Any]:
        return self._call("setaccount", {"accountid": account_id})

    def trade_detail(self, account_id: str, datatype: str,
                     account_type: str = "stock",
                     strategy_name: str = "") -> List[Dict[str, Any]]:
        res = self._call("gettradedetail", {
            "accountid": account_id,
            "accounttype": account_type,
            "datatype": datatype,
            "strategyname": strategy_name,
        })
        return list(res.get("result") or [])

    def passorder(self, account_id: str, code: str, volume: int,
                  price: float = 0.0, op_type: int = OP_TYPE_STOCK_BUY,
                  order_type: int = ORDER_TYPE_STOCK,
                  pr_type: int = PR_TYPE_FIX) -> Dict[str, Any]:
        return self._call("passorder", {
            "optype": int(op_type),
            "ordertype": int(order_type),
            "accountid": account_id,
            "ordercode": code,
            "prtype": int(pr_type),
            "modelprice": float(price),
            "volume": int(volume),
            "ordertime": int(time.time() * 1000),
        })

    def buy(self, account_id: str, code: str, volume: int, price: float,
            pr_type: int = PR_TYPE_FIX) -> Dict[str, Any]:
        return self.passorder(account_id, code, volume, price,
                              OP_TYPE_STOCK_BUY, ORDER_TYPE_STOCK, pr_type)

    def sell(self, account_id: str, code: str, volume: int, price: float,
             pr_type: int = PR_TYPE_FIX) -> Dict[str, Any]:
        return self.passorder(account_id, code, volume, price,
                              OP_TYPE_STOCK_SELL, ORDER_TYPE_STOCK, pr_type)

    def cancel(self, account_id: str, order_id: int,
               account_type: str = "stock") -> Dict[str, Any]:
        return self._call("cancel", {
            "accountid": account_id,
            "orderid": int(order_id),
            "accounttype": account_type,
        })

    # -- live formula discovery ---------------------------------------------
    def discover_formula(self, py_path: Optional[str] = None,
                         stock_code: str = "000300",
                         max_seq: int = 64,
                         account_id: str = "") -> Optional[str]:
        """Find the request id of the strategy formula that is running now.

        The terminal names a running strategy formula
        ``0<py file path>_<stockcode><seq>`` and assigns a fresh ``seq`` per
        run, so the id cannot be cached.  Probing the small id space costs a
        few milliseconds in total and needs no GUI, no file and no agent.
        """
        self._ensure()
        py_path = py_path or os.path.join(self.root, "python",
                                          "NAUTILUS_QMT_ENTRY.py")
        base = "0" + py_path + "_" + stock_code
        probe = {"accountid": account_id or "", "accounttype": "stock",
                 "datatype": "account", "strategyname": ""}
        wire = self._bson.BSON.encode(probe)
        for seq in range(1, max_seq + 1):
            for rid in (base + str(seq), (base + str(seq)).encode("gbk")):
                try:
                    raw = self._client.callFormula(rid, "gettradedetail", wire)
                except Exception:
                    continue
                if not raw:
                    continue
                try:
                    dec = self._bson.BSON.decode(raw) or {}
                except Exception:
                    continue
                if isinstance(dec, dict) and "result" in dec:
                    self.session = rid
                    return rid
        return None

    def latency_probe(self, rounds: int = 10,
                      account_id: str = "") -> Dict[str, Any]:
        """Measure round-trip latency of one trade query on this channel."""
        self._ensure()
        probe = {"accountid": account_id or "", "accounttype": "stock",
                 "datatype": "account", "strategyname": ""}
        wire = self._bson.BSON.encode(probe)
        samples = []
        rows = 0
        for _ in range(max(1, rounds)):
            t0 = time.perf_counter()
            raw = self._client.callFormula(self.session, "gettradedetail", wire)
            samples.append((time.perf_counter() - t0) * 1000.0)
            try:
                dec = self._bson.BSON.decode(raw) if raw else {}
                rows = len((dec or {}).get("result") or [])
            except Exception:
                pass
        samples.sort()
        return {
            "rounds": len(samples),
            "rows": rows,
            "min_ms": round(samples[0], 3),
            "median_ms": round(samples[len(samples) // 2], 3),
            "max_ms": round(samples[-1], 3),
        }


@dataclass
class IQuantAgentClient:
    """Client for the in-terminal agent strategy.

    Default transport is the **file mailbox** (the terminal's embedded Python
    is single-threaded, so a timer-driven mailbox is the only reliable
    channel).  ``transport="tcp"`` keeps the socket variant for a host that
    does run Python threads.
    """

    host: str = "127.0.0.1"
    port: Optional[int] = None          # None -> follow the heartbeat
    timeout: float = 10.0
    mailbox: str = AGENT_DIR + r"\agent_mailbox"
    heartbeat: str = AGENT_HEARTBEAT
    transport: str = "mailbox"

    # -- mailbox transport ---------------------------------------------------
    def _mailbox_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        os.makedirs(self.mailbox, exist_ok=True)
        rid = "%d-%d" % (os.getpid(), int(time.time() * 1000) % 1000000000)
        cmd_path = os.path.join(self.mailbox, "cmd_%s.json" % rid)
        resp_path = os.path.join(self.mailbox, "resp_%s.json" % rid)
        body = dict(payload)
        body["id"] = rid
        tmp = cmd_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(body, fh, ensure_ascii=False)
        os.replace(tmp, cmd_path)
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            if os.path.exists(resp_path):
                with open(resp_path, encoding="utf-8") as fh:
                    data = json.load(fh)
                try:
                    os.remove(resp_path)
                except OSError:
                    pass
                return data
            time.sleep(0.05)
        try:
            os.remove(cmd_path)
        except OSError:
            pass
        raise IQuantApiError(
            "agent mailbox timeout (%s) -- is the agent strategy running?"
            % self.mailbox)

    # -- tcp transport -------------------------------------------------------
    def _tcp_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        port = self.port or resolve_agent_port(self.heartbeat)
        try:
            with socket.create_connection((self.host, port),
                                          timeout=self.timeout) as sock:
                f = sock.makefile("rwb")
                f.write((json.dumps(payload, ensure_ascii=False) + "\n")
                        .encode("utf-8"))
                f.flush()
                line = f.readline()
                if not line:
                    raise IQuantApiError("agent closed the connection")
                return json.loads(line.decode("utf-8"))
        except OSError as exc:
            raise IQuantApiError("agent not reachable on %s:%d (%r)"
                                 % (self.host, port, exc))

    def _request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.transport == "tcp":
            return self._tcp_request(payload)
        return self._mailbox_request(payload)

    def ping(self) -> Dict[str, Any]:
        return self._request({"cmd": "ping"})

    def account(self, account: str = "") -> Dict[str, Any]:
        return self._request({"cmd": "account", "account": account})

    def positions(self, account: str = "") -> Dict[str, Any]:
        return self._request({"cmd": "positions", "account": account})

    def orders(self, account: str = "") -> Dict[str, Any]:
        return self._request({"cmd": "orders", "account": account})

    def deals(self, account: str = "") -> Dict[str, Any]:
        return self._request({"cmd": "deals", "account": account})

    def cancel(self, order_id: Any, account: str = "",
               account_type: str = "stock") -> Dict[str, Any]:
        """cancel(orderId, accountId, accountType, ContextInfo) in-terminal."""
        return self._request({"cmd": "cancel", "order_id": str(order_id),
                              "account": account, "account_type": account_type})

    def last_order_id(self, account: str = "",
                      datatype: str = "order") -> Dict[str, Any]:
        return self._request({"cmd": "last_order_id", "account": account,
                              "datatype": datatype})

    def can_cancel(self, order_id: Any, account: str = "",
                   account_type: str = "stock") -> Dict[str, Any]:
        return self._request({"cmd": "can_cancel", "order_id": str(order_id),
                              "account": account, "account_type": account_type})

    def order(self, code: str, volume: int, price: float = 0.0,
              side: str = "buy", account: str = "",
              price_type: int = PR_TYPE_FIX,
              strategy: str = "") -> Dict[str, Any]:
        return self._request({
            "cmd": "order", "code": code, "volume": int(volume),
            "price": float(price), "side": side, "account": account,
            "price_type": int(price_type), "strategy": strategy,
        })


#: Machine-readable surface: every capability an AI may call, with the
#: transport that serves it. ``describe_api()`` returns this plus the live
#: readiness probe, so an agent can decide what to call without reading code.
CAPABILITIES: List[Dict[str, Any]] = [
    {"name": "status", "transport": "local",
     "summary": "transport readiness (RPC ports, agent heartbeat)"},
    {"name": "account", "transport": "rpc|agent",
     "summary": "account detail (gettradedetail datatype=account)",
     "args": {"account": "str"}},
    {"name": "positions", "transport": "rpc|agent",
     "summary": "positions", "args": {"account": "str"}},
    {"name": "orders", "transport": "rpc|agent",
     "summary": "orders", "args": {"account": "str"}},
    {"name": "deals", "transport": "rpc|agent",
     "summary": "deals", "args": {"account": "str"}},
    {"name": "buy", "transport": "rpc|agent",
     "summary": "stock buy (opType 23)",
     "args": {"code": "str", "volume": "int", "price": "float",
              "price_type": "int", "account": "str"}},
    {"name": "sell", "transport": "rpc|agent",
     "summary": "stock sell (opType 24)",
     "args": {"code": "str", "volume": "int", "price": "float",
              "price_type": "int", "account": "str"}},
    {"name": "cancel", "transport": "rpc|agent",
     "summary": "cancel by order id", "args": {"order_id": "int"}},
    {"name": "discover", "transport": "rpc",
     "summary": "find the running strategy formula id (request_id)"},
    {"name": "bench", "transport": "rpc",
     "summary": "RPC round-trip latency on the live formula"},
    {"name": "native", "transport": "native miniQMT",
     "summary": "terminal's own XtQuantServer over up_queue_xtquant; primary "
                "transport (no strategy, no GUI)",
     "class": "NativeMiniQmtClient"},
    {"name": "native-status", "transport": "native miniQMT",
     "summary": "deals / account_infos / account_status / wait(sysid,status)"},
]


def describe_api(root: str = DEFAULT_IQUANT_ROOT) -> Dict[str, Any]:
    """Everything an AI needs: capabilities, transports and live readiness."""
    return {
        "schema": "iquant.external_api.v1",
        "capabilities": CAPABILITIES,
        "ports": {"rpc_terminal": RPC_PORT_TERMINAL,
                  "rpc_miniquote": RPC_PORT_MINIQUOTE,
                  "agent_tcp": AGENT_PORT},
        "op_types": {"buy": OP_TYPE_STOCK_BUY, "sell": OP_TYPE_STOCK_SELL,
                     "credit_buy": OP_TYPE_CREDIT_BUY,
                     "credit_sell": OP_TYPE_CREDIT_SELL,
                     "option_buy_open": OP_TYPE_OPTION_BUY_OPEN},
        "price_types": {"latest": PR_TYPE_LATEST, "fix": PR_TYPE_FIX,
                        "sh_convert_5_cancel": PR_TYPE_SH_CONVERT_5_CANCEL,
                        "sh_convert_5_limit": PR_TYPE_SH_CONVERT_5_LIMIT,
                        "peer_price_first": PR_TYPE_PEER_PRICE_FIRST,
                        "mine_price_first": PR_TYPE_MINE_PRICE_FIRST,
                        "sz_instbusb_restcancel":
                            PR_TYPE_SZ_INSTBUSI_RESTCANCEL,
                        "sz_convert_5_cancel": PR_TYPE_SZ_CONVERT_5_CANCEL,
                        "sz_full_or_cancel": PR_TYPE_SZ_FULL_OR_CANCEL},
        "order_type_stock": ORDER_TYPE_STOCK,
        "readiness": readiness(root),
    }


def readiness(root: str = DEFAULT_IQUANT_ROOT) -> Dict[str, Any]:
    """Report which of the two transports is live on this machine."""
    out: Dict[str, Any] = {"root": root, "rpc": {}, "agent": {}}
    for label, port in (("terminal", RPC_PORT_TERMINAL),
                        ("miniquote", RPC_PORT_MINIQUOTE),
                        ("agent", AGENT_PORT)):
        probe = socket.socket()
        probe.settimeout(1.0)
        try:
            out["rpc" if label != "agent" else "agent"][label] = bool(
                probe.connect_ex(("127.0.0.1", port)) == 0)
        except OSError:
            out["rpc" if label != "agent" else "agent"][label] = False
        finally:
            probe.close()
    cfg = os.path.join(root, "userdata", "users")
    stale = []
    if os.path.isdir(cfg):
        for user in os.listdir(cfg):
            p = os.path.join(cfg, user, "Config.xml")
            try:
                text = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for line in text.splitlines():
                if "libs_path=" in line and "E:" in line:
                    stale.append(p)
    out["stale_python_libs_path"] = stale
    out["agent_recommended"] = out["agent"].get("agent", False)
    # native miniQMT transport (primary): queue + broker entitlement
    modules = os.path.join(root, "config", "modules.lua")
    enabled = False
    try:
        with open(modules, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if "mdl_auth_xtquant_no_pid_check" in line:
                    enabled = line.rstrip().rstrip(",").endswith("1")
                    break
    except OSError:
        pass
    out["native"] = {
        "queue": os.path.isfile(os.path.join(root, "userdata",
                                             "up_queue_xtquant")),
        "no_pid_check_entitlement": enabled,
        "recommended": True,
        "client": "quant_runtime.infrastructure.qmt_transport.native_client."
                  "NativeMiniQmtClient",
    }
    # in-terminal agent liveness (heartbeat written by the strategy)
    hb_path = os.path.join(AGENT_DIR, "iquant_agent.json")
    out["agent"]["heartbeat"] = None
    if os.path.exists(hb_path):
        try:
            raw = open(hb_path, "rb").read()
            try:
                hb = json.loads(raw.decode("utf-8"))
            except UnicodeDecodeError:
                hb = json.loads(raw.decode("latin1"))
            out["agent"]["heartbeat"] = {
                "pid": hb.get("pid"),
                "ticks": hb.get("ticks"),
                "requests": hb.get("requests"),
                "listen": hb.get("listen"),
                "updated_at": hb.get("updated_at"),
            }
            out["agent"]["live"] = True
        except Exception:
            out["agent"]["heartbeat"] = None
    return out
