"""Pool of sticky proxy lines with per-IP pacing.

Each line is one sticky residential session (one exit IP for ~30 min). The pool:
- always hands out the line that has been idle the longest, so the load spreads over every IP;
- never gives the same line twice within `min_gap` seconds (per-IP pacing), but never makes a caller
  wait more than `max_wait` seconds: past that the pool is saturated and the pacing is relaxed rather
  than queueing (an unbounded queue turns one burst into minutes of timeouts, because requests that
  already gave up still hold their slot);
- rests a line after a failure and skips it meanwhile, with a backoff: 1st strike `rest` seconds,
  then x3, capped at 15 min; any success on the line clears its strikes;
- reports when a line's sticky session has expired, so the caller drops its cookies: the
  provider then assigns a new IP, and cookies minted on the old one would look suspicious.

Thread-safe; it never sleeps itself (callers sleep, sync or async).
"""

from __future__ import annotations

import random
import re
import threading
import time
from pathlib import Path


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
    if len(parts) == 4:
        host, port, user, password = parts
        return f"{scheme}://{user}:{password}@{host}:{port}"
    return f"{scheme}://{rest}"


def load_proxy_file(path: str | None) -> list[str]:
    if not path:
        return []
    file = Path(path)
    if not file.is_file():
        return []
    lines = []
    for raw in file.read_text(encoding="utf-8").splitlines():
        url = parse_proxy_line(raw)
        if url and url not in lines:
            lines.append(url)
    return lines


def line_label(url: str | None) -> str:
    """Short, secret-free name for logs: the session id if any, else the host."""
    if not url:
        return "direct"
    if "session-" in url:
        after = url.rsplit("session-", 1)[1]
        token = re.split(r"[-:@_]", after, maxsplit=1)[0]
        if token:
            return "session-" + token[-6:]
    return url.rsplit("@", 1)[-1]


class ProxyPool:
    def __init__(self, lines: list[str], *, min_gap: float = 10.0, rest: float = 60.0, sticky_ttl: float = 1740.0,
                 max_wait: float = 5.0):
        self.lines = list(lines)
        self.min_gap = max(0.0, float(min_gap))
        self.max_wait = max(0.0, float(max_wait))
        self.rest_seconds = max(0.0, float(rest))
        self._strikes: dict[str, int] = {}
        self.saturated = 0
        self.sticky_ttl = max(0.0, float(sticky_ttl))
        self._lock = threading.Lock()
        self._next_ok: dict[str, float] = {line: 0.0 for line in self.lines}
        self._last_used: dict[str, float] = {}
        self._rest_until: dict[str, float] = {}
        self._born: dict[str, float] = {}
        self._uses: dict[str, int] = {line: 0 for line in self.lines}
        self.rests = 0

    def __bool__(self) -> bool:
        return bool(self.lines)

    def __len__(self) -> int:
        return len(self.lines)

    def acquire(self) -> tuple[str | None, float]:
        """Return (line, seconds to wait before using it). The slot is reserved immediately."""
        if not self.lines:
            return None, 0.0
        with self._lock:
            now = time.monotonic()
            awake = [line for line in self.lines if self._rest_until.get(line, 0.0) <= now]
            if awake:
                # Least recently used first; random tie-break so restarts do not always start on line 1.
                choice = min(awake, key=lambda line: (self._next_ok[line], random.random()))
                start = max(now, self._next_ok[choice])
            else:
                # Every line is resting: take the one that wakes up first, without waiting it out.
                choice = min(self.lines, key=lambda line: self._rest_until.get(line, 0.0))
                start = now
            if start - now > self.max_wait:
                # Saturated: every awake line is busy for longer than we accept to wait. Relax the per-IP
                # pacing instead of queueing, and tell the operator (stats) that more lines are needed.
                start = now + self.max_wait
                self.saturated += 1
            self._next_ok[choice] = start + self.min_gap
            self._last_used[choice] = start
            self._uses[choice] += 1
            self._born.setdefault(choice, start)
            return choice, max(0.0, start - now)

    def acquire_preferred(self, candidates: set[str], *, min_gap: float | None = None) -> str | None:
        """Pick the least-recently-used ready line from `candidates` without waiting, or None."""
        if not self.lines or not candidates:
            return None
        gap = self.min_gap if min_gap is None else max(0.0, float(min_gap))
        with self._lock:
            now = time.monotonic()
            ready = [
                line
                for line in candidates
                if line in self._next_ok
                and self._rest_until.get(line, 0.0) <= now
                and now - self._last_used.get(line, 0.0) >= gap
            ]
            if not ready:
                return None
            choice = min(ready, key=lambda line: self._last_used.get(line, 0.0))
            self._last_used[choice] = now
            self._next_ok[choice] = max(self._next_ok[choice], now + self.min_gap)
            self._uses[choice] += 1
            self._born.setdefault(choice, now)
            return choice

    def rest(self, line: str | None, seconds: float | None = None) -> None:
        """Rest a failing line (backoff by consecutive strikes), or `seconds` for a light, strike-free penalty."""
        if not line:
            return
        with self._lock:
            if seconds is None:
                strikes = self._strikes[line] = self._strikes.get(line, 0) + 1
                seconds = min(self.rest_seconds * 3 ** (strikes - 1), 900.0)
                self._born.pop(line, None)  # the IP is burnt: treat the next use as a new session
            self._rest_until[line] = max(self._rest_until.get(line, 0.0), time.monotonic() + seconds)
            self.rests += 1

    def ok(self, line: str | None) -> None:
        """A request succeeded on this line: clear its strikes."""
        if line and self._strikes.get(line):
            with self._lock:
                self._strikes.pop(line, None)

    def session_expired(self, line: str | None) -> bool:
        """True once per sticky period: the caller should drop that line's cookies/connection."""
        if not line or not self.sticky_ttl:
            return False
        with self._lock:
            born = self._born.get(line)
            if born is not None and time.monotonic() - born > self.sticky_ttl:
                self._born[line] = time.monotonic()
                return True
            return False

    def stats(self) -> dict[str, int]:
        with self._lock:
            now = time.monotonic()
            return {
                "lines": len(self.lines),
                "resting": sum(1 for until in self._rest_until.values() if until > now),
                "used": sum(1 for n in self._uses.values() if n),
                "rests": self.rests,
                "saturated": self.saturated,
            }
