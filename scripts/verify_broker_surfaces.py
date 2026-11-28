# coding=utf-8
"""Snapshot the remaining broker surfaces from the single AI CLI."""
import json
import os
import subprocess
import sys
import time

PY = sys.executable
CLI = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "run_iquant_api.py")
OUT = r"<EVIDENCE_DIR>\verify_broker_surfaces.json"


def run(*args):
    p = subprocess.run([PY, "-X", "utf8", CLI] + list(args),
                       capture_output=True, text=True, timeout=120)
    return json.loads(p.stdout) if p.returncode == 0 else {"error": p.stderr[:400]}


def main():
    out = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    for cmd in ("account-status", "account-infos", "credit", "ipo"):
        out[cmd] = run(cmd)
    out["credit_account"] = run("--account", "ACCOUNT_CREDIT",
                                "--account-type", "3", "credit")
    out["credit_asset"] = run("--account", "ACCOUNT_CREDIT",
                              "--account-type", "3", "account")
    out["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(OUT, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2, default=str)
    print(json.dumps({k: (len(v.get("accounts", [])) if "accounts" in v
                          else v.get("credit") or v.get("ipo_data"))
                      for k, v in out.items() if k not in ("started_at",
                                                            "finished_at")},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
