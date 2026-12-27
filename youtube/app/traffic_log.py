"""Per-request upstream traffic log, for bandwidth stats (read with traffic_stats.py).

One JSON line per upstream request (and per local cache hit, with 0 bytes), appended to
`<TRAFFIC_LOG_DIR>/traffic-YYYY-MM-DD.jsonl`. Never raises.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

_DEFAULT_DIR = Path(__file__).resolve().parents[2] / "logs"
_LOCK = threading.Lock()


def log_traffic(
    svc: str,
    kind: str,
    status: int | str,
    nbytes: int,
    *,
    enc: str | None = None,
    via: str = "direct",
    ms: float | None = None,
) -> None:
    now = datetime.now(UTC)
    record = {
        "ts": now.isoformat(timespec="seconds"),
        "svc": svc,
        "kind": kind,
        "status": status,
        "bytes": int(nbytes or 0),
        "enc": enc or "-",
        "via": via,
        "ms": None if ms is None else int(ms),
    }
    try:
        with _LOCK:
            directory = Path(os.environ.get("TRAFFIC_LOG_DIR") or _DEFAULT_DIR)
            directory.mkdir(parents=True, exist_ok=True)
            with open(directory / f"traffic-{now:%Y-%m-%d}.jsonl", "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, separators=(",", ":")) + "\n")
    except Exception:
        pass
