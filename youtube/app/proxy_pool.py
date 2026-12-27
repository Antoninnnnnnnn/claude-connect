"""Pool of sticky proxy lines with per-scope cooldown and round-robin rotation.

Each line is one sticky residential session (one exit IP for ~30 min). YouTube's
bot defence behaves differently by endpoint: `/search` passes on almost every
residential IP, while `/player` flags a subset with `LOGIN_REQUIRED` ("Sign in
to confirm you're not a bot"). Resting lines per scope lets `/video` and
`/transcript` skip flagged IPs without starving `/search`, while hard blocks
(403/429/network errors) rest the line across every scope.

Thread-safe; never sleeps.
"""

from __future__ import annotations

import re
import threading
import time
from pathlib import Path


_SESSION_RE = re.compile(r"session-([^:@\-/]+)")


def parse_proxy_line(raw: str) -> str | None:
    """Accept `scheme://user:pass@host:port` or the provider format `scheme://host:port:user:pass`."""
    line = raw.strip()
    if not line or line.startswith("#"):
        return None
    if "://" not in line:
        line = "http://" + line
    scheme, rest = line.split("://", 1)
    if "@" in rest:
        return f"{scheme}://{rest}"
    parts = rest.split(":", 3)
    if len(parts) == 4 and parts[1].isdigit():
        host, port, user, password = parts
        return f"{scheme}://{user}:{password}@{host}:{port}"
    return f"{scheme}://{rest}"


def load_proxy_file(path: str | None) -> list[str]:
    if not path:
        return []
    file = Path(path)
    if not file.is_file():
        return []
    lines: list[str] = []
    for raw in file.read_text(encoding="utf-8").splitlines():
        url = parse_proxy_line(raw)
        if url and url not in lines:
            lines.append(url)
    return lines


def line_label(url: str | None) -> str:
    """Short, secret-free name for logs: the session id if any, else host:port."""
    if not url:
        return "direct"
    if "@" in url:
        userinfo = url.split("://", 1)[-1].rsplit("@", 1)[0]
        username = userinfo.split(":", 1)[0]
        match = _SESSION_RE.search(username)
        if match:
            return f"session-{match.group(1)}"
        return url.rsplit("@", 1)[-1]
    match = _SESSION_RE.search(url)
    if match:
        return f"session-{match.group(1)}"
    return url.split("://", 1)[-1]


class ProxyPool:
    def __init__(self, lines: list[str], *, rest: float = 300.0, max_rest: float = 1800.0):
        self.lines = list(lines)
        self.rest_seconds = max(0.0, float(rest))
        self.max_rest = max(self.rest_seconds, float(max_rest))
        self._lock = threading.Lock()
        self._cursor = 0
        # Keyed by (scope, line); scope "all" applies to every scope.
        self._rest_until: dict[tuple[str, str], float] = {}
        self._strikes: dict[tuple[str, str], int] = {}
        self._uses: dict[str, int] = {line: 0 for line in self.lines}
        self.rests = 0

    def __bool__(self) -> bool:
        return bool(self.lines)

    def __len__(self) -> int:
        return len(self.lines)

    def _until(self, line: str, scope: str) -> float:
        return max(self._rest_until.get(("all", line), 0.0), self._rest_until.get((scope, line), 0.0))

    def pick(self, scope: str = "all", exclude: set[str] | None = None) -> str | None:
        """Pick the next awake line in round-robin order, skipping resting and excluded lines.

        If every line is resting (or already in `exclude`), falls back to the one waking
        up earliest so retries still run when the pool is small.
        """
        if not self.lines:
            return None
        excluded = exclude or set()
        with self._lock:
            now = time.monotonic()
            n = len(self.lines)
            ordered = [self.lines[(self._cursor + offset) % n] for offset in range(n)]
            candidates = [line for line in ordered if line not in excluded]
            if not candidates:
                candidates = ordered
            awake = [line for line in candidates if self._until(line, scope) <= now]
            if awake:
                choice = awake[0]
            else:
                choice = min(candidates, key=lambda line: self._until(line, scope))
            self._cursor = (self.lines.index(choice) + 1) % n
            self._uses[choice] = self._uses.get(choice, 0) + 1
            return choice

    def rest(self, line: str | None, *, scope: str = "all", seconds: float | None = None) -> None:
        """Rest a failing line for `scope` (exponential backoff capped at `max_rest`)."""
        if not line:
            return
        with self._lock:
            key = (scope, line)
            if seconds is None:
                strikes = self._strikes[key] = self._strikes.get(key, 0) + 1
                seconds = min(self.rest_seconds * 3 ** (strikes - 1), self.max_rest)
            self._rest_until[key] = max(self._rest_until.get(key, 0.0), time.monotonic() + seconds)
            self.rests += 1

    def ok(self, line: str | None, *, scope: str = "all") -> None:
        """Clear failure strikes for this line on `scope` and `"all"`."""
        if not line:
            return
        with self._lock:
            self._strikes.pop((scope, line), None)
            self._strikes.pop(("all", line), None)
            self._rest_until.pop((scope, line), None)
            self._rest_until.pop(("all", line), None)

    def stats(self) -> dict[str, int]:
        with self._lock:
            now = time.monotonic()
            resting_all = {line for (scope, line), until in self._rest_until.items() if scope == "all" and until > now}
            resting_player = {
                line for (scope, line), until in self._rest_until.items() if scope in ("all", "player") and until > now
            }
            return {
                "lines": len(self.lines),
                "used": sum(1 for n in self._uses.values() if n),
                "resting": len(resting_all),
                "resting_player": len(resting_player),
                "rests": self.rests,
            }
