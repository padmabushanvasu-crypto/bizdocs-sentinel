"""Usage ledger admin commands (run through the sentinel-usage wrapper).

  show                       print the current usage summary (JSON)
  sync PROVIDER BALANCE [NOTE]
                             record the balance shown on the provider dashboard;
                             estimates continue from this figure
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .db import Store
from . import usage


def main(argv: list[str]) -> int:
    data_dir = Path(os.environ.get("SENTINEL_DATA_DIR", "/var/lib/bizdocs-sentinel"))
    tz = os.environ.get("SENTINEL_TZ", "Asia/Kolkata")
    if not argv or argv[0] not in ("show", "sync"):
        print(__doc__)
        return 1
    store = Store(data_dir / "sentinel.db")
    try:
        if argv[0] == "sync":
            if len(argv) < 3:
                print("Usage: sync PROVIDER BALANCE [NOTE]")
                return 1
            provider, balance = argv[1].lower(), float(argv[2])
            if provider not in {p for p, _ in usage.PRICES} or not 0 <= balance < 1e7:
                print(f"Unknown provider or bad balance: {provider} {balance}")
                return 1
            usage.Meter(store.conn).sync(provider, balance, " ".join(argv[3:]) or "dashboard reading")
            print(f"Recorded {provider} balance {balance:.2f}.")
        print(json.dumps(usage.summary(store.conn, tz_name=tz), indent=2, ensure_ascii=False))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
