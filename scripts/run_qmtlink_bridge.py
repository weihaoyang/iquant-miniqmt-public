# coding=utf-8
"""Launch a standard QmtLink v1 loopback HTTP bridge over local miniQMT / XtQuant."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from quant_runtime.infrastructure.qmt_transport.qmtlink_bridge import (  # noqa: E402
    MiniQmtBridgeBackend,
    create_qmtlink_server,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run a loopback QmtLink v1 HTTP bridge for QuantStudio and miniQMT clients."
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000)")
    parser.add_argument(
        "--account",
        default=os.environ.get("QMT_ACCOUNT", ""),
        required=not os.environ.get("QMT_ACCOUNT"),
        help="Broker stock account ID",
    )
    parser.add_argument(
        "--userdata",
        default=os.environ.get("QMT_USERDATA", ""),
        help="Path to standard miniQMT userdata_mini (or terminal userdata) directory",
    )
    parser.add_argument(
        "--account-type",
        default="STOCK",
        help="Account type (STOCK, CREDIT, or numeric id)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("QMTLINK_API_KEY", ""),
        help="Optional X-API-Key header secret for local clients",
    )
    args = parser.parse_args()

    backend = MiniQmtBridgeBackend.from_userdata(
        account=args.account,
        userdata=args.userdata,
        account_type=int(args.account_type) if str(args.account_type).isdigit() else args.account_type,
        auto_entitlement=False,
    )
    server = create_qmtlink_server(backend, host=args.host, port=args.port, api_key=args.api_key)
    print(f"QmtLink v1 bridge listening on http://{args.host}:{args.port} (account={args.account})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        backend.client.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
