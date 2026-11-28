# coding=utf-8
"""Install-time check/bootstrap for the native miniQMT API.

The entitlement is applied by ``NativeMiniQmtClient`` automatically on first
connect, so a fresh install needs no manual edit.  This CLI is the explicit,
pre-deploy equivalent (and a way to verify a fresh installation)::

    python scripts/install_native_api.py --root <install dir> --enable
    python scripts/install_native_api.py --root <install dir>      # verify
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from quant_runtime.infrastructure.qmt_transport import native_xtquant as nx  # noqa: E402


def verify_layout(root: str) -> dict:
    return {
        "root": root,
        "modules_lua": os.path.isfile(nx.modules_lua(root)),
        "userdata": os.path.isdir(nx.userdata_dir(root)),
        "native_xtquant_pyd": any(
            os.path.isfile(os.path.join(nx.site_packages(root), "xtquant", name))
            for name in ("xtpythonclient.cp311-win_amd64.pyd",
                         "xtpythonclient.cp36-win_amd64.pyd")),
        "up_queue_xtquant": os.path.isfile(
            os.path.join(nx.userdata_dir(root), "up_queue_xtquant")),
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=nx.DEFAULT_ROOT)
    p.add_argument("--enable", action="store_true")
    args = p.parse_args()

    if args.enable:
        state = nx.ensure_entitlement(args.root)
    else:
        state = nx.entitlement_state(args.root)
    report = {"layout": verify_layout(args.root), "entitlement": state}
    report["ok"] = (report["layout"]["modules_lua"]
                    and report["layout"]["native_xtquant_pyd"]
                    and state.get("enabled"))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
