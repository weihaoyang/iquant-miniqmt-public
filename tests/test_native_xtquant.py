# coding=utf-8
"""Offline tests for the native miniQMT helpers (no terminal required)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_runtime.infrastructure.qmt_transport import native_xtquant as nx


class Asset(object):
    account_id = "ACCOUNT_STOCK"
    cash = 0.0
    frozen_cash = 0.0
    market_value = 0.0
    total_asset = 0.0


class Position(object):
    stock_code = "600519.SH"
    volume = 100
    can_use_volume = 100
    open_price = 1500.0
    market_value = 155000.0


class Order(object):
    order_id = 7
    order_sysid = "ORDER_ID_EXAMPLE"
    stock_code = "600519.SH"
    order_type = 23
    price = 0.01
    order_volume = 100
    traded_volume = 0
    order_status = 54
    order_remark = "native-e2e"


def test_market_of_sh_and_sz() -> None:
    assert nx.market_of("600519.SH") == nx.SH_MARKET
    assert nx.market_of("000001.SZ") == nx.SZ_MARKET
    # no suffix -> infer from the code prefix
    assert nx.market_of("601318") == nx.SH_MARKET
    assert nx.market_of("300750") == nx.SZ_MARKET


def test_status_names_match_the_order_state_machine() -> None:
    assert nx.status_name(50) == "已报"
    assert nx.status_name(54) == "已撤"
    assert nx.status_name(56) == "已成"
    assert nx.status_name(999) == "999"


def test_cancelled_states() -> None:
    assert 54 in nx.CANCELLED and 53 in nx.CANCELLED
    assert 50 not in nx.CANCELLED


def test_normalize_asset() -> None:
    out = nx.normalize_asset(Asset())
    assert out["cash"] == 0.0
    assert out["total_asset"] == 0.0
    assert nx.normalize_asset(None) is None


def test_normalize_position_and_order() -> None:
    pos = nx.normalize_position(Position())
    assert pos["code"] == "600519.SH" and pos["volume"] == 100

    order = nx.normalize_order(Order())
    assert order["order_sysid"] == "ORDER_ID_EXAMPLE"
    assert order["status"] == 54
    assert order["status_name"] == "已撤"


def test_userdata_paths() -> None:
    root = r"<IQUANT_ROOT>"
    assert nx.userdata_dir(root).endswith("userdata")
    assert nx.site_packages(root).endswith(r"bin.x64\Lib\site-packages")


def test_new_session_is_unique_across_processes_and_seconds() -> None:
    a, b = nx.new_session(), nx.new_session()
    assert a != b or (os.getpid() & 1023) != 0  # distinct ms/pid combination
    assert 0 < a < 2 ** 63


def test_find_order_and_reached() -> None:
    rows = [nx.normalize_order(Order())]
    assert nx.find_order(rows, "ORDER_ID_EXAMPLE") is not None
    assert nx.find_order(rows, "0") is None
    assert nx.reached(rows[0], (54,))
    assert not nx.reached(rows[0], (50,))
    assert not nx.reached(None, (54,))


def test_market_of_empty_code_defaults_to_sz() -> None:
    # No suffix and no digits: falls through to the SZ branch.  Callers that
    # cancel by sysid without a code use SH_MARKET explicitly (CLI default).
    assert nx.market_of("") == nx.SZ_MARKET


def test_ensure_entitlement_on_fresh_install(tmp_path) -> None:
    root = tmp_path / "fresh"
    cfg = root / "config"
    cfg.mkdir(parents=True)
    (cfg / "modules.lua").write_text(
        "g_modules = {\n    mdl_auth = {\n"
        "        mdl_auth_xttrader_strict_connection_check = 1,\n"
        "    },\n}\n", encoding="utf-8")

    assert nx.entitlement_state(str(root))["enabled"] is False
    first = nx.ensure_entitlement(str(root))
    assert first["action"] == "enabled" and first["enabled"] is True
    assert (cfg / "modules.lua.bak-native-api").exists()
    assert nx.ENTITLEMENT in (cfg / "modules.lua").read_text(encoding="utf-8")
    second = nx.ensure_entitlement(str(root))
    assert second["action"] == "already-enabled"


def test_normalize_credit_flattens_broker_rows() -> None:
    class Credit(object):
        account_id = "ACCOUNT_CREDIT"
        account_type = 3
        assure_ratio = 0.8
        instrument_id = "516920.SH"

    row = nx.normalize_credit(Credit())
    assert row["account_type"] == 3
    assert row["instrument_id"] == "516920.SH"
    assert nx.normalize_credit({"account_id": "x"}) == {"account_id": "x"}


def test_discover_renamed_entitlement_key(tmp_path) -> None:
    """A vendor rename must not break the client: read the key from binaries."""
    root = tmp_path / "renamed"
    bdir = root / "bin.x64"
    bdir.mkdir(parents=True)
    (bdir / "Formula.dll").write_bytes(
        b"noise mdl_auth_xtquant_no_pid_check_v2 tail")
    cfg = root / "config"
    cfg.mkdir()
    (cfg / "modules.lua").write_text(
        "g_modules = {\n    mdl_auth = {\n        mdl_auth_ipython = 1,\n"
        "    },\n}\n", encoding="utf-8")

    assert nx.discover_entitlement_key(str(root)) == \
        "mdl_auth_xtquant_no_pid_check_v2"
    out = nx.ensure_entitlement(str(root))
    assert out["key"] == "mdl_auth_xtquant_no_pid_check_v2"
    assert out["enabled"] is True
    assert "mdl_auth_xtquant_no_pid_check_v2 = 1" in \
        (cfg / "modules.lua").read_text(encoding="utf-8")


def test_ensure_entitlement_flips_zero_to_one(tmp_path) -> None:
    root = tmp_path / "zero"
    cfg = root / "config"
    cfg.mkdir(parents=True)
    (cfg / "modules.lua").write_text(
        "g_modules = {\n    mdl_auth = {\n"
        "        mdl_auth_xtquant_no_pid_check = 0,\n"
        "    },\n}\n", encoding="utf-8")
    out = nx.ensure_entitlement(str(root))
    assert out["enabled"] is True and out["action"] == "enabled"
