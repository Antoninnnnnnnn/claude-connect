#!/usr/bin/env python3
"""Unified health and bandwidth report across all 7 claude-connect services.

Usage:
  python3 scripts/health_report.py                # human-readable table (today's traffic)
  python3 scripts/health_report.py --since 24h    # last 24h traffic window
  python3 scripts/health_report.py --json         # machine-readable JSON output
  python3 scripts/health_report.py --check        # exit 1 if any service is down or degraded
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_PORTS = {
    "vinted": ("VINTED_PORT", 8091),
    "leboncoin": ("LBC_PORT", 8092),
    "ecoledirecte": ("ED_PORT", 8093),
    "lacentrale": ("CENTRALE_PORT", 8094),
    "youtube": ("YT_PORT", 8095),
    "github": ("GH_PORT", 8096),
    "ubereats": ("UBEREATS_PORT", 8097),
}


def _load_env_ports() -> dict[str, int]:
    env_vals: dict[str, str] = {}
    env_file = ROOT / ".env"
    if env_file.is_file():
        for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env_vals[k.strip()] = v.strip()
    ports: dict[str, int] = {}
    for svc, (var, default) in DEFAULT_PORTS.items():
        raw = os.environ.get(var) or env_vals.get(var)
        try:
            ports[svc] = int(raw) if raw else default
        except ValueError:
            ports[svc] = default
    return ports


def _probe_health(svc: str, port: int, timeout: float = 3.0) -> dict[str, Any]:
    url = f"http://127.0.0.1:{port}/health"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            data = payload.get("data") if isinstance(payload, dict) else {}
            ok = bool(isinstance(payload, dict) and payload.get("ok") and isinstance(data, dict) and data.get("status") == "up")
            return {"service": svc, "port": port, "up": ok, "data": data or {}, "error": None}
    except Exception as exc:
        return {"service": svc, "port": port, "up": False, "data": {}, "error": f"{type(exc).__name__}: {exc}"}


def _parse_since(spec: str) -> datetime:
    now = datetime.now(UTC)
    if spec == "today":
        local_now = datetime.now().astimezone()
        return local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    if spec == "all":
        return datetime(1970, 1, 1, tzinfo=UTC)
    unit = spec[-1].lower()
    amount = int(spec[:-1])
    delta = {"m": timedelta(minutes=amount), "h": timedelta(hours=amount), "d": timedelta(days=amount)}[unit]
    return now - delta


def _load_traffic(since: datetime) -> dict[str, dict[str, Any]]:
    log_dir = Path(os.environ.get("TRAFFIC_LOG_DIR") or (ROOT / "logs"))
    stats: dict[str, dict[str, Any]] = {}
    if not log_dir.is_dir():
        return stats
    for path in sorted(log_dir.glob("traffic-*.jsonl")):
        try:
            file_date = datetime.strptime(path.stem, "traffic-%Y-%m-%d").replace(tzinfo=UTC)
            if file_date + timedelta(days=1) < since:
                continue
        except ValueError:
            pass
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
                ts = datetime.fromisoformat(row["ts"])
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                if ts < since:
                    continue
            except Exception:
                continue
            svc = str(row.get("svc") or "unknown")
            bucket = stats.setdefault(
                svc,
                {"net_reqs": 0, "cache_hits": 0, "proxy_bytes": 0, "direct_bytes": 0, "blocked": 0, "errors": 0},
            )
            status = row.get("status")
            if status == "cache":
                bucket["cache_hits"] += 1
                continue
            bucket["net_reqs"] += 1
            nbytes = int(row.get("bytes") or 0)
            if row.get("via") == "direct":
                bucket["direct_bytes"] += nbytes
            else:
                bucket["proxy_bytes"] += nbytes
            if status in (403, 429):
                bucket["blocked"] += 1
            elif status in ("error", "timeout") or (isinstance(status, int) and status >= 500):
                bucket["errors"] += 1
    return stats


def _fmt_bytes(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.2f} Mo"
    if n >= 1024:
        return f"{n / 1024:.1f} Ko"
    return f"{n} o"


def build_report(since_spec: str = "today", timeout: float = 3.0) -> dict[str, Any]:
    ports = _load_env_ports()
    since = _parse_since(since_spec)
    traffic = _load_traffic(since)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ports)) as pool:
        futures = {pool.submit(_probe_health, svc, port, timeout): svc for svc, port in ports.items()}
        health_map = {futures[f]: f.result() for f in concurrent.futures.as_completed(futures)}

    services: list[dict[str, Any]] = []
    alerts: list[str] = []
    for svc in DEFAULT_PORTS:
        h = health_map[svc]
        t = traffic.get(svc, {"net_reqs": 0, "cache_hits": 0, "proxy_bytes": 0, "direct_bytes": 0, "blocked": 0, "errors": 0})
        pool_info = h["data"].get("proxy_pool") if isinstance(h["data"].get("proxy_pool"), dict) else {}
        resting = int(pool_info.get("resting", 0) or 0)
        lines = int(pool_info.get("lines", 0) or 0)
        total_calls = t["net_reqs"] + t["cache_hits"]
        cache_pct = round(100.0 * t["cache_hits"] / total_calls, 1) if total_calls else 0.0
        entry = {
            "service": svc,
            "port": h["port"],
            "up": h["up"],
            "error": h["error"],
            "proxy_lines": lines,
            "proxy_resting": resting,
            "net_reqs": t["net_reqs"],
            "cache_hits": t["cache_hits"],
            "cache_hit_pct": cache_pct,
            "proxy_bytes": t["proxy_bytes"],
            "direct_bytes": t["direct_bytes"],
            "blocked": t["blocked"],
            "errors": t["errors"],
        }
        services.append(entry)
        if not h["up"]:
            alerts.append(f"{svc} (:{h['port']}) DOWN: {h['error'] or 'unhealthy'}")
        elif lines and resting >= max(1, int(lines * 0.5)):
            alerts.append(f"{svc}: {resting}/{lines} proxy lines resting")
        if t["net_reqs"] >= 10 and (t["errors"] / t["net_reqs"]) > 0.25:
            alerts.append(f"{svc}: high error rate ({t['errors']}/{t['net_reqs']})")

    total_proxy = sum(s["proxy_bytes"] for s in services)
    total_direct = sum(s["direct_bytes"] for s in services)
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "since": since_spec,
        "all_up": all(s["up"] for s in services),
        "total_proxy_bytes": total_proxy,
        "total_direct_bytes": total_direct,
        "alerts": alerts,
        "services": services,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="today", help="Traffic window: today, 24h, 7d, all (default: today)")
    ap.add_argument("--timeout", type=float, default=3.0, help="Per-service /health timeout in seconds")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    ap.add_argument("--check", action="store_true", help="Exit 1 if any service is down or has alerts")
    args = ap.parse_args(argv)

    report = build_report(since_spec=args.since, timeout=args.timeout)
    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"claude-connect health & traffic ({report['since']})  —  proxy: {_fmt_bytes(report['total_proxy_bytes'])} | direct: {_fmt_bytes(report['total_direct_bytes'])}")
        print()
        print(f"  {'service':13s} {'port':5s} {'état':5s} {'proxy':9s} {'direct':9s} {'req':5s} {'cache':7s} {'403/err':8s} {'pool':9s}")
        print(f"  {'-'*13} {'-'*5} {'-'*5} {'-'*9} {'-'*9} {'-'*5} {'-'*7} {'-'*8} {'-'*9}")
        for s in report["services"]:
            state = "UP" if s["up"] else "DOWN"
            pool_str = f"{s['proxy_lines'] - s['proxy_resting']}/{s['proxy_lines']}" if s["proxy_lines"] else "-"
            cache_str = f"{s['cache_hits']} ({s['cache_hit_pct']:.0f}%)" if (s["cache_hits"] or s["net_reqs"]) else "-"
            err_str = f"{s['blocked']}/{s['errors']}" if (s["blocked"] or s["errors"]) else "-"
            print(
                f"  {s['service']:13s} {s['port']:<5d} {state:5s} {_fmt_bytes(s['proxy_bytes']):>9s} "
                f"{_fmt_bytes(s['direct_bytes']):>9s} {s['net_reqs']:>5d} {cache_str:>7s} {err_str:>8s} {pool_str:>9s}"
            )
        if report["alerts"]:
            print("\nALERTES:")
            for alert in report["alerts"]:
                print(f"  ! {alert}")

    if args.check and (not report["all_up"] or report["alerts"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
