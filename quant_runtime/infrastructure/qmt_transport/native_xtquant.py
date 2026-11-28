# coding=utf-8
"""Native miniQMT access to a running iQuant terminal (no strategy, no GUI).

The terminal hosts ``xtquantsdk::XtQuantServer`` (XtQuantServer_qmt.dll) and
serves it on ``<root>\\userdata\\up_queue_xtquant`` once an account is logged in
(log: ``Allow the XtQuantServer to start`` / ``start quant server thread``).
Foreign processes are rejected by
``TC::CStrategyTradeManager::checkProcessID`` unless the module entitlement
``mdl_auth_xtquant_no_pid_check`` is granted (``config\\modules.lua``); once it
is, any external process using the shipped ``xtquant`` package can query and
trade -- this is exactly the miniQMT surface.

This module holds the transport-independent helpers so they can be unit
tested without the terminal.
"""
from __future__ import annotations

import os
import re
import shutil
import time
from typing import Any, Dict, Optional

DEFAULT_ROOT = r"<IQUANT_ROOT>"

#: ``xtconstant.SH_MARKET`` / ``SZ_MARKET`` values used by the native client.
SH_MARKET = 0
SZ_MARKET = 1

#: QMT order state machine (subset).
STATUS_NAMES = {
    48: "未报", 49: "待报", 50: "已报", 51: "已报待撤", 52: "部成待撤",
    53: "部撤", 54: "已撤", 55: "部成", 56: "已成", 57: "废单",
}

CANCELLED = (53, 54)
ENTITLEMENT = "mdl_auth_xtquant_no_pid_check"
ANCHOR = "mdl_auth_xttrader_strict_connection_check = 1,"
BACKUP_SUFFIX = ".bak-native-api"


def modules_lua(root: Optional[str] = None) -> str:
    return os.path.join(resolve_root(root), "config", "modules.lua")


def discover_entitlement_key(root: Optional[str] = None) -> str:
    """Find the vendor's *actual* no-pid-check module key.

    Hard-coding one string makes the whole API break with a single vendor
    rename.  The key is a literal inside the shipped binaries, so discover it
    at runtime (known name first, then any ``mdl_auth_*no_pid_check*`` string).
    """
    discovered = []
    candidates = ["mdl_auth_xtquant_no_pid_check"]
    bin_dir = os.path.join(resolve_root(root), "bin.x64")
    for name in ("Formula.dll", "OrderService.dll", "se_base.dll",
                 "FormulaLib.dll"):
        try:
            with open(os.path.join(bin_dir, name), "rb") as fh:
                blob = fh.read()
        except OSError:
            continue
        for match in re.finditer(
                rb"[A-Za-z0-9_]*no_pid_check[A-Za-z0-9_]*", blob, re.I):
            key = match.group().decode("ascii", "ignore")
            if key.startswith("mdl_auth") and key not in discovered:
                discovered.append(key)
    return (discovered[0] if discovered else candidates[0])


def entitlement_state(root: Optional[str] = None,
                      key: Optional[str] = None) -> Dict[str, Any]:
    """Read the ``g_modules.mdl_auth`` entitlement from a Lua config file."""
    key = key or discover_entitlement_key(root)
    path = modules_lua(root)
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        return {"path": path, "exists": False, "enabled": False,
                "error": repr(exc), "key": key}
    m = re.search(r"^\s*%s\s*=\s*([01])" % re.escape(key), text, re.M)
    return {"path": path, "exists": True, "key": key,
            "enabled": bool(m and m.group(1) == "1"),
            "value": m.group(1) if m else None,
            "anchor_present": ANCHOR in text}


def ensure_entitlement(root: Optional[str] = None) -> Dict[str, Any]:
    """Grant the no-pid-check entitlement idempotently, with a backup.

    This is what makes a fresh install "just work": the external client calls
    it before connecting, so the user never has to edit a config by hand.
    Returns the resulting state; on failure the caller should report it.
    """
    key = discover_entitlement_key(root)
    state = entitlement_state(root, key)
    if not state.get("exists") or "error" in state:
        return dict(state, action="skipped")
    if state.get("enabled"):
        return dict(state, action="already-enabled")
    path = state["path"]
    backup = path + BACKUP_SUFFIX
    if not os.path.exists(backup):
        try:
            shutil.copy2(path, backup)
        except OSError as exc:
            return dict(state, action="failed", error="backup: %r" % (exc,))
    with open(path, encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    if key in text:
        text = re.sub(r"(%s\s*=\s*)0" % re.escape(key), r"\g<1>1", text)
    else:
        if state.get("anchor_present"):
            text = text.replace(ANCHOR,
                                ANCHOR + "\r\n        %s = 1," % key, 1)
        else:
            # Vendor renamed the anchor too: append to the mdl_auth table.
            table = re.search(r"(mdl_auth\s*=\s*\{)", text)
            if not table:
                return dict(state, action="failed", reason="mdl_auth table missing")
            pos = table.end()
            text = text[:pos] + "\r\n        %s = 1," % key + text[pos:]
    try:
        with open(path, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
    except OSError as exc:
        return dict(state, action="failed", error="write: %r" % (exc,))
    return dict(entitlement_state(root, key), action="enabled", backup=backup)


def resolve_root(root: Optional[str] = None) -> str:
    return str(root or os.environ.get("QMT_IQUANT_ROOT") or DEFAULT_ROOT)


def userdata_dir(root: Optional[str] = None) -> str:
    return os.path.join(resolve_root(root), "userdata")


def site_packages(root: Optional[str] = None) -> str:
    return os.path.join(resolve_root(root), "bin.x64", "Lib", "site-packages")


def market_of(code: str) -> int:
    """Market id for a QMT stock code (``600519.SH`` == SH_MARKET)."""
    text = str(code or "").strip().upper()
    if text.endswith(".SH"):
        return SH_MARKET
    if text.endswith(".SZ"):
        return SZ_MARKET
    num = text.split(".")[0]
    if num.startswith(("5", "6", "9")):
        return SH_MARKET
    return SZ_MARKET


def new_session() -> int:
    """Collision-free quant session id (two clients may start in one second).

    Reusing a session id makes both processes open the same
    ``down_queue_<session>`` and responses go to the wrong one -- the symptom
    is ``connect() == -1`` while the terminal logs ``onConnected ... connected``.
    """
    return int(time.time() * 1000) * 1024 + (os.getpid() & 1023)


def status_name(status: Any) -> str:
    return STATUS_NAMES.get(status, str(status))


def _pick(obj: Any, names) -> Optional[Any]:
    for n in names:
        if isinstance(obj, dict) and n in obj and obj[n] is not None:
            return obj[n]
        try:
            v = getattr(obj, n)
        except Exception:
            continue
        if v is not None:
            return v
    return None


def normalize_asset(obj: Any) -> Optional[Dict[str, Any]]:
    if obj is None:
        return None
    return {
        "account": _pick(obj, ("account_id",)),
        "cash": _pick(obj, ("cash",)),
        "frozen_cash": _pick(obj, ("frozen_cash",)),
        "market_value": _pick(obj, ("market_value",)),
        "total_asset": _pick(obj, ("total_asset",)),
    }


def normalize_status(obj: Any) -> Dict[str, Any]:
    """Account status/info rows expose ids and state, not asset balances."""
    return {
        "account": _pick(obj, ("account_id",)),
        "account_type": _pick(obj, ("account_type",)),
        "status": _pick(obj, ("status", "login_status")),
        "platform_id": _pick(obj, ("platform_id",)),
        "broker_id": _pick(obj, ("broker_id",)),
    }


def normalize_position(obj: Any) -> Dict[str, Any]:
    return {
        "code": _pick(obj, ("stock_code",)),
        "volume": _pick(obj, ("volume",)),
        "can_use_volume": _pick(obj, ("can_use_volume",)),
        "open_price": _pick(obj, ("open_price",)),
        "market_value": _pick(obj, ("market_value",)),
    }


def find_order(rows, sysid: Any):
    """Return the row whose broker order id matches ``sysid`` (or None)."""
    target = str(sysid)
    for row in rows or []:
        if str(_pick(row, ("order_sysid",))) == target:
            return row
    return None


def reached(order, statuses) -> bool:
    """True when an order row is in one of the requested states."""
    return order is not None and _pick(order, ("order_status", "status")) in tuple(statuses)


def normalize_credit(obj: Any) -> Dict[str, Any]:
    """Flatten broker credit rows (C++-backed wrappers, like orders)."""
    if isinstance(obj, dict):
        return obj
    out = {}
    for name in dir(obj):
        if name.startswith("_"):
            continue
        try:
            value = getattr(obj, name)
        except Exception:
            continue
        if isinstance(value, (int, float, str, bool)) or value is None:
            out[name] = value
    return out


def normalize_order(obj: Any) -> Dict[str, Any]:
    status = _pick(obj, ("order_status",))
    return {
        "order_id": _pick(obj, ("order_id",)),
        "order_sysid": _pick(obj, ("order_sysid",)),
        "code": _pick(obj, ("stock_code",)),
        "order_type": _pick(obj, ("order_type",)),
        "price": _pick(obj, ("price",)),
        "volume": _pick(obj, ("order_volume",)),
        "traded_volume": _pick(obj, ("traded_volume",)),
        "status": status,
        "status_name": status_name(status),
        "status_msg": _pick(obj, ("status_msg", "m_strStatusMsg")),
        "remark": _pick(obj, ("order_remark",)),
    }
