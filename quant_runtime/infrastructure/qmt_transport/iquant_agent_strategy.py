#coding:utf-8
"""iQuant external command agent (millisecond-class, no files, no threads).

Why this shape
--------------
The terminal runs strategies in an embedded, single-threaded Python: worker
threads never get the GIL, and an idle strategy gets no callbacks.  A plain
``socket.accept()`` therefore stalls in CloseWait.  The only reliable driver
is the platform's own timer (``ContextInfo.schedule_run``), which runs our
callback with the GIL.

So the agent:

* creates a **non-blocking** TCP listener in ``init`` (127.0.0.1:59777),
* every timer tick (default 1 ms) accepts pending connections, reads whole
  JSON lines, executes the command against the live order service and writes
  the reply -- all non-blocking, so the terminal's Python is never stuck.

Latency is bounded by the scheduler tick, i.e. single-digit milliseconds,
and there is no file bridging anywhere.

Protocol: one JSON object per line, one JSON reply per line.

    {"cmd":"ping"} {"cmd":"account"} {"cmd":"positions"}
    {"cmd":"orders"} {"cmd":"deals"} {"cmd":"cancel","order_id":123}
    {"cmd":"order","code":"600519.SH","side":"buy","volume":100,
     "price":1500.0,"price_type":11,"account":"ACCOUNT_STOCK"}

Under Python 3.6: keep syntax/imports conservative.
"""
import json
import os
import socket
import time
import traceback

HOST = "127.0.0.1"
PORT = int(os.environ.get("IQUANT_AGENT_PORT", "0"))   # 0 -> ephemeral, announced via heartbeat
ACCOUNT = os.environ.get("IQUANT_AGENT_ACCOUNT", "ACCOUNT_STOCK")
STOCK = os.environ.get("IQUANT_AGENT_STOCK", "000300.SH")
BASE = os.environ.get("IQUANT_AGENT_DIR",
                      r"<EVIDENCE_DIR>")
HEARTBEAT = os.path.join(BASE, "iquant_agent.json")
TICK_MS = int(os.environ.get("IQUANT_AGENT_TICK_MS", "1000"))
HB_EVERY = 2000
# Outside market hours the platform delivers a single callback, so that one
# callback is turned into a bounded serving window (seconds).  Zero keeps the
# normal non-blocking per-tick behaviour used during a live session.
WINDOW_FILE = os.path.join(BASE, "agent_window.txt")

STATE = {"C": None, "reqid": "", "ticks": 0, "requests": 0, "errors": 0,
         "started": 0.0, "listen": "", "conns": 0, "last_rtt_us": 0}
_SRV = None
_CONNS = []          # [sock, bytearray, recv_time]
_MAX_CONNS = 32


def _heartbeat(**extra):
    payload = {
        "pid": os.getpid(),
        "reqid": STATE["reqid"],
        "account": ACCOUNT,
        "listen": STATE["listen"],
        "port": STATE.get("port"),
        "timer": STATE.get("timer"),
        "quote_sub": STATE.get("quote_sub"),
        "ticks": STATE["ticks"],
        "requests": STATE["requests"],
        "errors": STATE["errors"],
        "conns": len(_CONNS),
        "last_rtt_us": STATE["last_rtt_us"],
        "window_s": STATE.get("window_s"),"window_dbg": STATE.get("window_dbg"),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S") + ".%03d" % int((time.time() % 1) * 1000),
    }
    payload.update(extra)
    try:
        if BASE and not os.path.isdir(BASE):
            os.makedirs(BASE)
        tmp = HEARTBEAT + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(payload, fh, ensure_ascii=False)
        os.replace(tmp, HEARTBEAT)
    except Exception:
        pass
    return payload


def _row_to_dict(r):
    """Flatten a trade object.

    The platform's rows are C++-backed wrappers: ``vars()`` is empty and the
    fields are exposed as attributes (m_strAccountID, m_dAvailable, ...), so
    enumerate ``dir()`` and keep only scalars.
    """
    out = {}
    try:
        names = [n for n in dir(r) if not n.startswith("_")]
    except Exception:
        names = list(getattr(r, "__dict__", {}) or {})
    for n in names:
        if not n or not (n[0].isalpha() or n[0] == "_") or not n.replace("_", "").isalnum():
            continue
        try:
            v = getattr(r, n)
        except Exception:
            continue
        if callable(v):
            continue
        if isinstance(v, (int, float, str, bool)) or v is None:
            out[n] = v
    return out


def _trade_detail(account, account_type, datatype, strategy=""):
    fn = globals().get("get_trade_detail_data")
    if fn is None:
        return {"ok": False, "error": "get_trade_detail_data missing"}
    rows = fn(account, account_type, datatype, strategy)
    out = []
    for r in rows or []:
        out.append(_row_to_dict(r))
    return {"ok": True, "rows": out}


def _place_order(req, C):
    code = str(req.get("code", ""))
    side = str(req.get("side", "buy")).lower()
    optype = int(req.get("op_type") or (23 if side in ("buy", "b", "23") else 24))
    ordertype = int(req.get("order_type") or 1101)
    account = str(req.get("account") or ACCOUNT)
    prtype = int(req.get("price_type") or 11)
    price = float(req.get("price") or 0.0)
    volume = int(req.get("volume") or 0)
    strategy = str(req.get("strategy") or "")
    if not code or volume <= 0:
        return {"ok": False, "error": "code and positive volume required"}
    fn = globals().get("passorder")
    attempts = []
    if fn is not None:
        for args in ((optype, ordertype, account, code, prtype, price, volume,
                      strategy, 2, "", C),
                     (optype, ordertype, account, code, prtype, price, volume,
                      strategy, 2, ""),
                     (optype, ordertype, account, code, prtype, price, volume, C)):
            try:
                fn(*args)
                return {"ok": True, "sent": list(args[:7]), "form": len(args)}
            except Exception as exc:
                attempts.append("%d-arg: %r" % (len(args), exc))
        return {"ok": False, "error": "passorder failed", "attempts": attempts}
    m = getattr(C, "passorder", None)
    if m is None:
        return {"ok": False, "error": "passorder unavailable"}
    try:
        m(optype, ordertype, account, code, prtype, price, volume)
        return {"ok": True, "form": "context.passorder"}
    except Exception as exc:
        return {"ok": False, "error": repr(exc)}


def _cancel_order(req, C):
    """cancel(orderId, accountId, accountType, ContextInfo) -- official API."""
    oid = req.get("order_id")
    if oid in (None, ""):
        return {"ok": False, "error": "order_id required"}
    account = str(req.get("account") or ACCOUNT)
    atype = str(req.get("account_type") or "stock")
    fn = globals().get("cancel")
    attempts = []
    if fn is not None:
        candidates = [(str(oid), account, atype, C),
                      (str(oid), account, atype.upper(), C)]
        try:
            candidates.append((int(oid), account, atype, C))
        except (TypeError, ValueError):
            pass                    # brokers may use non-numeric order ids
        for args in candidates:
            try:
                fn(*args)
                return {"ok": True, "sent": [str(oid), account, atype]}
            except Exception as exc:
                attempts.append("%d-arg: %r" % (len(args), exc))
        return {"ok": False, "error": "cancel failed", "attempts": attempts}
    return _place_order(dict(req, op_type=req.get("op_type") or 30), C)


def _dispatch(req):
    cmd = str(req.get("cmd", "")).lower()
    C = STATE["C"]
    account = str(req.get("account") or ACCOUNT)
    if cmd == "ping":
        return {"ok": True, "reqid": STATE["reqid"], "ticks": STATE["ticks"],
                "account": account}
    if cmd in ("account", "positions", "orders", "deals"):
        dt = {"account": "account", "positions": "position",
              "orders": "order", "deals": "deal"}[cmd]
        return _trade_detail(account, req.get("account_type", "stock"), dt,
                             str(req.get("strategy") or ""))
    if cmd == "order":
        return _place_order(req, C)
    if cmd == "cancel":
        return _cancel_order(req, C)
    if cmd == "last_order_id":
        fn = globals().get("get_last_order_id")
        if fn is None:
            return {"ok": False, "error": "get_last_order_id missing"}
        dt = str(req.get("datatype") or "order")
        try:
            return {"ok": True, "order_id": str(fn(account, req.get("account_type", "stock"), dt))}
        except Exception as exc:
            return {"ok": False, "error": repr(exc)}
    if cmd == "can_cancel":
        fn = globals().get("can_cancel_order")
        if fn is None:
            return {"ok": False, "error": "can_cancel_order missing"}
        try:
            return {"ok": True, "can_cancel": bool(fn(str(req.get("order_id")), account,
                                                      req.get("account_type", "stock")))}
        except Exception as exc:
            return {"ok": False, "error": repr(exc)}
    if cmd == "state":
        return {"ok": True,
                "state": {k: v for k, v in STATE.items() if k not in ("C",)}}
    return {"ok": False, "error": "unknown cmd: %r" % cmd}


def _close(idx):
    try:
        _CONNS[idx][0].close()
    except Exception:
        pass
    del _CONNS[idx]


def _serve_once():
    # accept everything pending (non-blocking)
    while _SRV is not None and len(_CONNS) < _MAX_CONNS:
        try:
            conn, _ = _SRV.accept()
        except Exception as exc:
            STATE["accept_last"] = repr(exc)[:100]
            break
        STATE["accept_last"] = "ok"
        STATE["accepts"] = STATE.get("accepts", 0) + 1
        conn.setblocking(False)
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        _CONNS.append([conn, bytearray(), time.time()])
    # read / dispatch
    idx = len(_CONNS) - 1
    while idx >= 0:
        sock, buf, t0 = _CONNS[idx]
        try:
            chunk = sock.recv(65536)
        except Exception:
            chunk = None
            if time.time() - t0 > 30:
                _close(idx)
                idx -= 1
                continue
        if chunk == b"":
            _close(idx)
            idx -= 1
            continue
        if chunk:
            buf.extend(chunk)
            while b"\n" in buf:
                line, _, rest = bytes(buf).partition(b"\n")
                buf[:] = rest
                if not line.strip():
                    continue
                try:
                    req = json.loads(line.decode("utf-8"))
                    resp = _dispatch(req)
                except Exception as exc:
                    STATE["errors"] += 1
                    resp = {"ok": False, "error": repr(exc),
                            "trace": traceback.format_exc()[:800]}
                STATE["requests"] += 1
                try:
                    sock.sendall((json.dumps(resp, ensure_ascii=False) + "\n")
                                 .encode("utf-8"))
                except Exception:
                    break
        idx -= 1


def _window_seconds():
    """Serving window length for the current callback.

    Outside trading hours the platform delivers a single callback, so that one
    callback becomes a blocking serving window; inside the session every tick
    stays non-blocking (millisecond latency, no interference).

    The in-terminal Python sandbox refuses external file reads
    (``PermissionError('Foribdden FileIO')``), so this is decided from the
    clock and an optional environment override -- never from a file.
    """
    env = os.environ.get("IQUANT_AGENT_WINDOW_S")
    if env:
        try:
            return float(env)
        except Exception:
            pass
    # The first callback after start always opens a window: whoever starts the
    # strategy (auto-run or a human) gets a reachable API immediately, before
    # the platform's own event cadence takes over.
    if int(STATE.get("ticks") or 0) <= 1:
        STATE["window_dbg"] = "first-tick:window"
        return 30.0
    now = time.localtime()
    hhmm = now.tm_hour * 100 + now.tm_min
    if now.tm_wday < 5 and 900 <= hhmm <= 1505:
        STATE["window_dbg"] = "session:nonblocking"
        return 0.0
    STATE["window_dbg"] = "off-session:window"
    return 90.0


def _serve_window(seconds):
    """Block inside a single platform callback and serve requests.

    The terminal gives strategy Python exactly one callback outside a live
    session; blocking here is what makes the agent reachable at night.  The
    loop is 1 ms, so latency stays in the single-digit-millisecond range.
    """
    end = time.time() + seconds
    STATE["window_until"] = end
    STATE["window_s"] = seconds
    _heartbeat(phase="window-start")
    iters = 0
    while time.time() < end:
        try:
            _serve_once()
        except Exception:
            STATE["errors"] += 1
        iters += 1
        if iters % 3000 == 0:
            _heartbeat(phase="window-mid", iters=iters,
                       accept_last=STATE.get("accept_last"),
                       accepts=STATE.get("accepts", 0))
        time.sleep(0.001)
    _heartbeat(phase="window-end", iters=iters,
               accept_last=STATE.get("accept_last"),
               accepts=STATE.get("accepts", 0))


def _tick(*args, **kwargs):
    STATE["ticks"] += 1
    window = _window_seconds()
    try:
        if window > 0:
            _serve_window(window)
        else:
            _serve_once()
    except Exception:
        STATE["errors"] += 1
    if STATE["ticks"] % HB_EVERY == 1:
        _heartbeat(phase="tick")


def _on_quote(data):
    """Quote callback: the platform drives this on every tick during sessions."""
    try:
        _serve_once()
    except Exception:
        STATE["errors"] += 1


# ---- strategy entry points -------------------------------------------------

def init(ContextInfo):
    global _SRV
    STATE["C"] = ContextInfo
    STATE["reqid"] = str(getattr(ContextInfo, "request_id", "") or "")
    STATE["started"] = time.time()
    try:
        ContextInfo.set_account(ACCOUNT)
    except Exception:
        pass
    try:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # Deliberately no SO_REUSEADDR: on Windows it lets a stale listener
        # from a stopped instance keep hijacking the fixed port, which leaves
        # accept() stuck on 10035 forever.  Bind an ephemeral port instead and
        # publish it through the heartbeat.
        srv.bind((HOST, PORT))
        srv.listen(64)
        srv.setblocking(False)
        _SRV = srv
        STATE["port"] = srv.getsockname()[1]
        STATE["listen"] = "%s:%d" % (HOST, STATE["port"])
    except Exception as exc:
        STATE["listen"] = "bind failed: %r" % (exc,)
    # 1) wall-clock timer (fires with the platform clock; may be sparse)
    try:
        ContextInfo.run_time("_tick", "%dnMilliSecond" % TICK_MS,
                             "2019-01-01 00:00:00", "SH")
        STATE["timer"] = "run_time/%dms" % TICK_MS
    except Exception as exc:
        STATE["timer"] = "run_time failed: %r" % (exc,)
    # 2) quote subscription: the reliable per-tick driver in a live session
    try:
        ContextInfo.subscribe_quote(STOCK, "tick", "none", "", _on_quote)
        STATE["quote_sub"] = STOCK
    except Exception as exc:
        STATE["quote_sub"] = "subscribe failed: %r" % (exc,)
    _heartbeat(phase="init")
    print("[iquant_agent] listen=%s timer=%s sub=%s reqid=%s"
          % (STATE["listen"], STATE.get("timer"), STATE.get("quote_sub"),
             STATE["reqid"]))


def handlebar(ContextInfo):
    STATE["C"] = ContextInfo
    try:
        _serve_once()
    except Exception:
        STATE["errors"] += 1
