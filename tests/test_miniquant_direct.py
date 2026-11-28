"""Offline tests for the direct miniQMT order client (miniqmt_direct).

These tests never touch a live QMT client: the native xtquant package is
replaced by a fake install tree in a tmp dir, and a fake trader class
records every call.  Pinned behaviour:

* ``bootstrap_xtquant`` loads the REAL native package and purges an
  already-loaded repo-venv shim (the shadowing hazard);
* the Guosen build's int-session constructor requirement and the
  deterministic string-session coercion;
* the 1:1 passorder<->order_stock mapping (op_type 23/24, price types);
* side/volume validation and cancel/query plumbing;
* normalizers for the native ``m_*`` wire structs;
* the 58600/58610 transport constants and the TCP readiness probe.
"""

from __future__ import annotations

import socket
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_runtime.infrastructure.qmt_transport import miniqmt_direct as mq


# --- fake native install tree ------------------------------------------------

FAKE_XTCONSTANT = '''
FUTURE_ACCOUNT = 1
SECURITY_ACCOUNT = 2
CREDIT_ACCOUNT = 3
HUGANGTONG_ACCOUNT = 7
SHENGANGTONG_ACCOUNT = 11
STOCK_BUY = 23
STOCK_SELL = 24
LATEST_PRICE = 5
FIX_PRICE = 11
MARKET_SH_CONVERT_5_CANCEL = 42
MARKET_SH_CONVERT_5_LIMIT = 43
MARKET_PEER_PRICE_FIRST = 44
MARKET_MINE_PRICE_FIRST = 45
MARKET_SZ_INSTBUSI_RESTCANCEL = 46
MARKET_SZ_CONVERT_5_CANCEL = 47
MARKET_SZ_FULL_OR_CANCEL = 48
'''

FAKE_XTTYPE = '''
class StockAccount(object):
    def __new__(cls, account_id, account_type="STOCK"):
        return object.__new__(cls)

    def __init__(self, account_id, account_type="STOCK"):
        if not isinstance(account_id, str):
            raise TypeError("account_id must be str")
        account_type = account_type.upper()
        from xtquant import xtconstant

        if account_type == "CREDIT":
            self.account_type = xtconstant.CREDIT_ACCOUNT
        elif account_type == "FUTURE":
            self.account_type = xtconstant.FUTURE_ACCOUNT
        else:
            self.account_type = xtconstant.SECURITY_ACCOUNT
        self.account_id = account_id
'''

FAKE_XTTRADER = '''
from xtquant.xttype import StockAccount


class XtQuantTraderCallback(object):
    pass


class XtQuantTrader(object):
    def __init__(self, path, session):
        # Mirror the Guosen build: session must be an int.
        if isinstance(session, bool) or not isinstance(session, int):
            raise TypeError("session must be int")
        self.path = path
        self.session = session
        self.connected = False
        self.started = False
        self.stopped = False
        self.callback = None
        self.calls = []
        self.subscribe_account = None

    def register_callback(self, cb):
        self.callback = cb

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True
        self.connected = False

    def connect(self):
        self.connected = True
        return 0

    def subscribe(self, account):
        self.subscribe_account = account
        self.calls.append(("subscribe", account.account_id))
        return 0

    def unsubscribe(self, account):
        self.calls.append(("unsubscribe", account.account_id))
        return 0

    def order_stock(self, account, stock_code, order_type, volume, price_type,
                    price, strategy_name, order_remark):
        self.calls.append((
            "order_stock",
            {
                "account_id": account.account_id,
                "code": stock_code,
                "order_type": order_type,
                "volume": volume,
                "price_type": price_type,
                "price": price,
                "strategy_name": strategy_name,
                "order_remark": order_remark,
            },
        ))
        return 1001

    def order_stock_async(self, account, stock_code, order_type, volume,
                          price_type, price, strategy_name, order_remark):
        self.calls.append((
            "order_stock_async",
            {
                "account_id": account.account_id,
                "code": stock_code,
                "order_type": order_type,
                "volume": volume,
                "price_type": price_type,
            },
        ))
        return 7

    def cancel_order_stock(self, account, order_id):
        self.calls.append(("cancel_order_stock", order_id))
        return 0

    def cancel_order_stock_sysid(self, account, market, order_sysid):
        self.calls.append(("cancel_order_stock_sysid", (market, order_sysid)))
        return 0

    def query_stock_asset(self, account):
        self.calls.append(("query_stock_asset", account.account_id))
        return None

    def query_stock_positions(self, account):
        return []

    def query_stock_orders(self, account, cancelable_only=False):
        return []

    def query_stock_trades(self, account):
        return []

    def query_account_status(self):
        return []

    def query_account_infos(self):
        return []
'''


@pytest.fixture()
def clean_native_imports(tmp_path: Path):
    """Save/restore xtquant sys.modules entries and sys.path across a test."""
    saved_modules = {
        name: mod
        for name, mod in sys.modules.items()
        if name == "xtquant" or name.startswith("xtquant.")
    }
    saved_path = list(sys.path)
    yield
    sys.path[:] = saved_path
    for name in list(sys.modules):
        if name == "xtquant" or name.startswith("xtquant."):
            sys.modules.pop(name)
    sys.modules.update(saved_modules)


@pytest.fixture()
def fake_root(tmp_path: Path, clean_native_imports: Any) -> Path:
    """A fake iQuant install with the native xtquant package layout."""
    pkg = tmp_path / "bin.x64" / "Lib" / "site-packages" / "xtquant"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "xtpythonclient.cp311-win_amd64.pyd").write_bytes(b"")
    (pkg / "xtconstant.py").write_text(FAKE_XTCONSTANT, encoding="utf-8")
    (pkg / "xttype.py").write_text(FAKE_XTTYPE, encoding="utf-8")
    (pkg / "xttrader.py").write_text(FAKE_XTTRADER, encoding="utf-8")
    (tmp_path / "userdata_mini").mkdir()
    return tmp_path


def _make_trader(root: Path, **kw: Any) -> mq.MiniQmtDirectTrader:
    return mq.MiniQmtDirectTrader(
        account_id=str(kw.get("account_id") or "ACCOUNT_STOCK"),
        account_type=str(kw.get("account_type") or "STOCK"),
        session=kw.get("session", 123456),
        userdata=str(kw.get("userdata") or (root / "userdata_mini")),
        iquant_root=str(root),
        strategy_name=str(kw.get("strategy_name") or ""),
    )


# --- bootstrap ---------------------------------------------------------------


def test_bootstrap_loads_native_package_and_purges_loaded_shim(
    fake_root: Path,
) -> None:
    # Simulate the repo venv shim having been imported first (it is on the
    # venv's own sys.path), i.e. the shadowing hazard.
    try:
        import xtquant as preloaded  # noqa: F401
    except Exception:
        preloaded = None

    xttrader_mod, xtconstant_mod, trader_cls = mq.bootstrap_xtquant(
        str(fake_root)
    )

    native_pkg = sys.modules["xtquant"].__file__
    assert str(fake_root) in native_pkg
    assert str(fake_root) in xttrader_mod.__file__
    assert str(fake_root) in xtconstant_mod.__file__
    assert trader_cls.__name__ == "XtQuantTrader"
    if preloaded is not None:
        # The previously loaded shim must be gone from sys.modules.
        assert sys.modules["xtquant"] is not preloaded
        assert preloaded.__file__ not in (xttrader_mod.__file__,)


def test_bootstrap_missing_root_raises(tmp_path: Path, clean_native_imports: Any) -> None:
    with pytest.raises(mq.XtquantBootstrapError, match="site_packages_missing"):
        mq.bootstrap_xtquant(str(tmp_path / "nope"))


# --- session coercion ---------------------------------------------------------


def test_session_to_int() -> None:
    assert mq.session_to_int(123456) == 123456
    assert mq.session_to_int("987654") == 987654
    expected = zlib.crc32(b"miniqmt-direct") & 0x7FFFFFFF
    assert mq.session_to_int("miniqmt-direct") == expected
    # stable across calls
    assert mq.session_to_int("miniqmt-direct") == expected
    with pytest.raises(mq.MiniQmtDirectError, match="bool"):
        mq.session_to_int(True)
    with pytest.raises(mq.MiniQmtDirectError, match="session_required"):
        mq.session_to_int("   ")
    with pytest.raises(mq.MiniQmtDirectError, match="session_required"):
        mq.session_to_int(None)


def test_trader_passes_int_session_to_native_ctor(fake_root: Path) -> None:
    trader = _make_trader(fake_root, session=424242)
    native = trader._trader  # fake XtQuantTrader
    assert isinstance(native.session, int)
    assert native.session == 424242
    assert native.path == str(fake_root / "userdata_mini")

    string_trader = _make_trader(fake_root, session="abc")
    assert string_trader._trader.session == (zlib.crc32(b"abc") & 0x7FFFFFFF)


# --- constants ----------------------------------------------------------------


def test_transport_and_order_constants_match_native_package(fake_root: Path) -> None:
    _, xtconstant, _ = mq.bootstrap_xtquant(str(fake_root))
    assert mq.TRADE_PORT == 58600
    assert mq.DATA_PORT == 58610
    assert mq.QUOTECENTER_PORT == 58341
    assert mq.ORDER_TYPE_BUY == xtconstant.STOCK_BUY == 23
    assert mq.ORDER_TYPE_SELL == xtconstant.STOCK_SELL == 24
    assert mq.PRICE_TYPE_LATEST == xtconstant.LATEST_PRICE == 5
    assert mq.PRICE_TYPE_FIX == xtconstant.FIX_PRICE == 11
    assert (
        mq.PRICE_TYPE_PEER_PRICE_FIRST
        == xtconstant.MARKET_PEER_PRICE_FIRST
        == 44
    )
    # passorder op_type 23/24 == xtquant order_type (the 1:1 mapping).
    assert mq.ORDER_TYPE_BUY == 23 and mq.ORDER_TYPE_SELL == 24


# --- trader construction -------------------------------------------------------


def test_trader_requires_account(fake_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("QMT_STOCK_ACCOUNT", "BIGQMT_ACCOUNT_ID", "QMT_ACCOUNT_ID"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(mq.MiniQmtDirectError, match="account_id_required"):
        mq.MiniQmtDirectTrader(
            account_id="",
            session=1,
            userdata=str(fake_root / "userdata_mini"),
            iquant_root=str(fake_root),
        )


def test_stock_account_uses_security_account_type(fake_root: Path) -> None:
    trader = _make_trader(fake_root)
    trader.subscribe()
    native = trader._trader
    assert native.subscribe_account is not None
    assert native.subscribe_account.account_type == 2  # SECURITY_ACCOUNT
    assert native.subscribe_account.account_id == "ACCOUNT_STOCK"


# --- 一般下单 mapping (passorder op_type/price_type -> order_stock) ------------


def test_order_stock_maps_side_and_price_type_1_to_1(fake_root: Path) -> None:
    trader = _make_trader(fake_root)
    order_id = trader.order_stock(
        "600519.SH",
        "BUY",
        100,
        1500.0,
        price_type="LATEST_PRICE",
        strategy_name="re-test",
        order_remark="user-1",
    )
    assert order_id == 1001
    call = trader._trader.calls[-1]
    assert call[0] == "order_stock"
    kw = call[1]
    assert kw["account_id"] == "ACCOUNT_STOCK"
    assert kw["code"] == "600519.SH"
    assert kw["order_type"] == 23  # STOCK_BUY == passorder op_type 23
    assert kw["volume"] == 100
    assert kw["price_type"] == 5  # LATEST_PRICE
    assert kw["price"] == 1500.0
    assert kw["strategy_name"] == "re-test"
    assert kw["order_remark"] == "user-1"

    # SELL side maps to op_type 24.
    trader.order_stock("600519.SH", "SELL", 100, 1500.0)
    kw = trader._trader.calls[-1][1]
    assert kw["order_type"] == 24  # STOCK_SELL == passorder op_type 24
    assert kw["price_type"] == 11  # default FIX_PRICE
    assert kw["price"] == 1500.0


@pytest.mark.parametrize(
    ("side", "expected"),
    [
        ("BUY", 23),
        ("buy", 23),
        ("B", 23),
        ("买入", 23),
        ("SELL", 24),
        ("sell", 24),
        ("S", 24),
        ("卖出", 24),
    ],
)
def test_order_stock_side_aliases(fake_root: Path, side: str, expected: int) -> None:
    trader = _make_trader(fake_root)
    trader.order_stock("600519.SH", side, 100, 10.0)
    assert trader._trader.calls[-1][1]["order_type"] == expected


def test_order_stock_price_type_resolution(fake_root: Path) -> None:
    trader = _make_trader(fake_root)
    cases = [
        ("FIX_PRICE", 11),
        ("LATEST_PRICE", 5),
        ("MARKET_PEER_PRICE_FIRST", 44),
        ("44", 44),
        (47, 47),
        (None, 11),  # default -> FIX_PRICE
        ("", 11),
    ]
    for value, expected in cases:
        trader.order_stock("600519.SH", "BUY", 100, 0.0, price_type=value)
        assert (
            trader._trader.calls[-1][1]["price_type"] == expected
        ), value
    with pytest.raises(mq.MiniQmtDirectError, match="price_type_unknown"):
        trader.order_stock("600519.SH", "BUY", 100, 0.0, price_type="WEIRD")


def test_order_stock_validation(fake_root: Path) -> None:
    trader = _make_trader(fake_root)
    with pytest.raises(mq.MiniQmtDirectError, match="stock_code_required"):
        trader.order_stock("  ", "BUY", 100, 1.0)
    with pytest.raises(mq.MiniQmtDirectError, match="side_must_be_buy_or_sell"):
        trader.order_stock("600519.SH", "HOLD", 100, 1.0)
    with pytest.raises(mq.MiniQmtDirectError, match="volume_must_be_positive"):
        trader.order_stock("600519.SH", "BUY", 0, 1.0)
    with pytest.raises(mq.MiniQmtDirectError, match="volume_must_be_positive"):
        trader.order_stock("600519.SH", "BUY", -100, 1.0)


def test_order_stock_async_and_cancel(fake_root: Path) -> None:
    trader = _make_trader(fake_root)
    seq = trader.order_stock_async("600519.SH", "BUY", 100, 10.0)
    assert seq == 7
    assert trader._trader.calls[-1][0] == "order_stock_async"

    assert trader.cancel_order_stock(1001) == 0
    assert trader._trader.calls[-1] == ("cancel_order_stock", 1001)

    assert trader.cancel_order_stock_sysid(1, "SYS123") == 0
    assert trader._trader.calls[-1] == ("cancel_order_stock_sysid", (1, "SYS123"))


def test_connect_subscribe_close_lifecycle(fake_root: Path) -> None:
    trader = _make_trader(fake_root)
    assert not trader.connected
    assert trader.connect(timeout=5.0) == 0
    assert trader.connected
    trader.subscribe()
    trader.close()
    assert trader._trader.stopped
    # close() is idempotent
    trader.close()


# --- normalizers ---------------------------------------------------------------


class _Row:
    """Stand-in for the native m_* pybind structs."""

    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


def test_normalize_order_maps_m_star_struct() -> None:
    row = _Row(
        m_nOrderID=9,
        m_strOrderSysID="SYS-9",
        m_strAccountID="ACCOUNT_STOCK",
        m_strStockCode="600519.SH",
        m_nOrderType=23,
        m_nOrderVolume=200,
        m_nTradedVolume=100,
        m_dPrice=1500.0,
        m_dTradedPrice=1501.0,
        m_nPriceType=11,
        m_nOrderTime=1234567890,
        m_nOrderStatus=54,
        m_strStatusMsg="OK",
        m_strStrategyName="s",
        m_strOrderRemark="r",
    )
    norm = mq.normalize_order(row)
    assert norm["order_id"] == 9
    assert norm["order_sysid"] == "SYS-9"
    assert norm["stock_code"] == "600519.SH"
    assert norm["side"] == "BUY"
    assert norm["volume"] == 200
    assert norm["traded_volume"] == 100
    assert norm["price"] == 1500.0
    assert norm["price_type"] == 11
    assert norm["status"] == 54
    assert norm["status_name"] == "CANCELED"
    assert norm["order_remark"] == "r"

    sell = mq.normalize_order(_Row(m_nOrderType=24, m_nOrderStatus=56))
    assert sell["side"] == "SELL"
    assert sell["status_name"] == "SUCCEEDED"

    # dict rows are accepted too (forward compatibility).
    d = mq.normalize_order({"order_id": 5, "order_status": 50})
    assert d["order_id"] == 5
    assert d["status_name"] == "REPORTED"


def test_normalize_trade_asset_position() -> None:
    t = mq.normalize_trade(
        _Row(
            m_strTradedID="T1",
            m_nOrderID=9,
            m_strOrderSysID="SYS-9",
            m_strAccountID="ACCOUNT_STOCK",
            m_strStockCode="600519.SH",
            m_nOrderType=23,
            m_nTradedVolume=100,
            m_dTradedPrice=1501.0,
            m_dTradedAmount=150100.0,
            m_nTradedTime=123,
        )
    )
    assert t["traded_id"] == "T1"
    assert t["traded_volume"] == 100
    assert t["traded_price"] == 1501.0
    assert t["traded_amount"] == 150100.0

    a = mq.normalize_asset(
        _Row(
            m_strAccountID="ACCOUNT_STOCK",
            m_dCash=1000.0,
            m_dFrozenCash=10.0,
            m_dMarketValue=50.0,
            m_dTotalAsset=1060.0,
        )
    )
    assert a["cash"] == 1000.0
    assert a["total_asset"] == 1060.0

    p = mq.normalize_position(
        _Row(
            m_strAccountID="ACCOUNT_STOCK",
            m_strStockCode="600519.SH",
            m_nVolume=300,
            m_nCanUseVolume=200,
            m_nFrozenVolume=100,
            m_nYesterdayVolume=300,
            m_dOpenPrice=1400.0,
            m_dMarketValue=450000.0,
        )
    )
    assert p["volume"] == 300
    assert p["can_use_volume"] == 200
    assert p["yesterday_volume"] == 300
    assert p["market_value"] == 450000.0


# --- snapshot / queries ---------------------------------------------------------


def test_snapshot_shape_with_empty_queries(fake_root: Path) -> None:
    trader = _make_trader(fake_root)
    trader.connect(timeout=5.0)
    snap = trader.snapshot()
    assert snap["schema"] == "miniqmt.direct.snapshot.v1"
    assert snap["account_id"] == "ACCOUNT_STOCK"
    assert snap["connected"] is True
    assert snap["asset"] == {}  # native query returned None
    assert snap["positions"] == []
    assert snap["orders"] == []
    assert isinstance(snap["observed_at"], int)

    infos = trader.query_account_infos()
    statuses = trader.query_account_status()
    assert infos == [] and statuses == []


# --- readiness probe ------------------------------------------------------------


def test_trade_port_open_detects_live_listener() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    try:
        assert mq.trade_port_open(port=port, timeout=1.0) is True
    finally:
        srv.close()
    assert mq.trade_port_open(port=port, timeout=0.3) is False


# --- path resolution -------------------------------------------------------------


def test_resolve_iquant_root_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MINIQMT_XTQUANT_ROOT", "D:\\other\\iquant")
    assert mq.resolve_iquant_root() == "D:\\other\\iquant"
    monkeypatch.delenv("MINIQMT_XTQUANT_ROOT")
    monkeypatch.setenv("QMT_IQUANT_ROOT", "E:\\another")
    assert mq.resolve_iquant_root() == "E:\\another"
    monkeypatch.delenv("QMT_IQUANT_ROOT")
    monkeypatch.setenv("QMT_USERDATA_MINI", "D:\\explicit\\userdata_mini")
    assert mq.resolve_userdata_mini() == "D:\\explicit\\userdata_mini"
    monkeypatch.delenv("QMT_USERDATA_MINI")
    # A QMT_PATH that is the Big QMT userdata must NOT be handed to the mini
    # client -- fall back to the install root's userdata_mini.
    monkeypatch.setenv("QMT_PATH", "<REPO_ROOT>\\.tools\\runtime\\iquant_portable\\userdata")
    assert (
        mq.resolve_userdata_mini("C:\\iquant")
        == str(Path("C:\\iquant") / "userdata_mini")
    )
    # ...unless it already points at a miniQMT folder.
    monkeypatch.setenv(
        "QMT_PATH", "<REPO_ROOT>\\.tools\\runtime\\iquant_portable\\userdata_mini"
    )
    assert (
        mq.resolve_userdata_mini()
        == "<REPO_ROOT>\\.tools\\runtime\\iquant_portable\\userdata_mini"
    )
    monkeypatch.delenv("QMT_PATH")
    resolved = mq.resolve_userdata_mini("C:\\iquant")
    assert resolved == str(Path("C:\\iquant") / "userdata_mini")


# --- shared-memory ring queue transport (verified 2026-11-28) ----------------


def test_queue_geometry_constants_match_the_wire() -> None:
    # 0x118 header + 131072 x 64B ring + 1048576 x 64B pool.
    assert mq.QUEUE_HEADER_SIZE == 0x118
    assert mq.QUEUE_SLOT_SIZE == 64
    assert mq.QUEUE_RING_SLOTS == 0x20000
    assert mq.QUEUE_POOL_SLOTS == 0x100000
    assert mq.QUEUE_RING_OFFSET == 0x118
    assert mq.QUEUE_POOL_OFFSET == 0x800118
    assert mq.QUEUE_FILE_SIZE == 0x4800118
    assert mq.QUEUE_FILE_SIZE == 75497752
    assert mq.QUEUE_ENV_SIZE == 48
    assert mq.QUEUE_FREE_MARK == b"\xff" * 8


def test_build_connect_req_is_byte_identical_to_capture() -> None:
    # Captured live from xtpythonclient: session 0xbdb50 (777040), pid
    # 0x12f9c (77724), 256-byte message.
    req = mq.build_connect_req(777040, pid=77724)
    assert len(req) == 0x100
    assert req[:48].hex() == (
        "0000000000000000"
        "0100000000000000"
        "11270000" "00010000"
        "50db0b0000000000"
        "50db0b0000000000"
        "9c2f010000000000"
    )
    assert req[48:] == b"\x00" * (0x100 - 48)
    env = mq.parse_envelope(req)
    assert env["type"] == mq.QUEUE_MSG_CONNECT_REQ == 10001
    assert env["size"] == 0x100
    assert env["session"] == env["session_echo"] == 777040
    assert env["pid"] == 77724
    assert env["sequence"] == 0
    assert env["action"] == 1


def test_parse_envelope_rejects_short_blocks() -> None:
    with pytest.raises(mq.MiniQmtDirectError):
        mq.parse_envelope(b"\x00" * 8)


def test_queue_paths_follow_client_naming(tmp_path: Path) -> None:
    paths = mq.queue_paths(str(tmp_path), "k32p1")
    sess = mq.session_to_int("k32p1")
    assert paths.session == sess
    assert paths.up_queue == str(tmp_path / "up_queue_xtquant")
    assert paths.down_queue == str(tmp_path / ("down_queue_%d" % sess))
    assert paths.down_mutex == paths.down_queue + "__mutex"
    assert paths.up_mutex == paths.up_queue + "__mutex"


def test_read_queue_header_parses_synthetic_header(tmp_path: Path) -> None:
    import struct

    head = bytearray(mq.QUEUE_HEADER_SIZE)
    head[0:4] = mq.QUEUE_MAGIC
    struct.pack_into("<I", head, mq.QUEUE_OFF_RING_RECORD, 0x200)
    struct.pack_into("<I", head, mq.QUEUE_OFF_RING_SLOTS, mq.QUEUE_RING_SLOTS)
    struct.pack_into("<I", head, mq.QUEUE_OFF_FLAGS, 1)
    struct.pack_into("<I", head, mq.QUEUE_OFF_KIND, 2)
    struct.pack_into("<I", head, mq.QUEUE_OFF_WRITE_CURSOR, 83)
    struct.pack_into("<I", head, mq.QUEUE_OFF_READ_CURSOR, 0)
    head[mq.QUEUE_OFF_WRITER:mq.QUEUE_OFF_WRITER + 8] = mq.QUEUE_WRITER_MAGIC
    p = tmp_path / "up_queue_xtquant"
    p.write_bytes(bytes(head))
    info = mq.read_queue_header(str(p))
    assert info["header_ok"] is True
    assert info["sized_ok"] is False  # only the header was written
    assert info["write_cursor"] == 83
    assert info["read_cursor"] == 0
    assert info["flags"] == 1 and info["kind"] == 2


def test_read_queue_header_short_file_does_not_raise(tmp_path: Path) -> None:
    p = tmp_path / "down_queue_1"
    p.write_bytes(b"\x00")
    info = mq.read_queue_header(str(p))
    assert info["size"] == 1
    assert "magic" not in info


def test_activation_report_names_the_missing_server(tmp_path: Path) -> None:
    report = mq.activation_report(str(tmp_path), 123456)
    checks = report["checks"]
    assert checks["up_queue_present"] is False
    assert checks["down_queue_present"] is False
    assert report["verdict"].startswith("no_up_queue")
    assert report["paths"]["session"] == 123456
    assert report["messages"] == []


def test_queue_cursors_none_when_up_queue_missing(tmp_path: Path) -> None:
    assert mq.queue_cursors(str(tmp_path), 42) == {"write": None, "read": None}
