#!/usr/bin/env python3
"""Bandwidth stats from the services' traffic logs (logs/traffic-YYYY-MM-DD.jsonl).

Usage:
  python3 traffic_stats.py                 # last 24 h
  python3 traffic_stats.py 48h             # last 48 h  (also: 30m, 7d, today, all)
  python3 traffic_stats.py 7d --svc vinted
  python3 traffic_stats.py today --lines   # add the per-proxy-line table

Bytes are what came over the wire (compressed), i.e. what the proxy bills, minus TLS/CONNECT overhead
(headers excluded for vinted and leboncoin, included for ubereats).
"""

from __future__ import annotations

import argparse
import json
import os
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

LOG_DIR = Path(os.environ.get("TRAFFIC_LOG_DIR") or Path(__file__).resolve().parent / "logs")


def parse_since(value: str) -> datetime | None:
    now = datetime.now(UTC)
    if value == "all":
        return None
    if value == "today":
        local_midnight = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        return local_midnight.astimezone(UTC)
    m = re.fullmatch(r"(\d+)([mhd])", value)
    if not m:
        raise SystemExit(f"période inconnue : {value} (ex. 30m, 24h, 7d, today, all)")
    n, unit = int(m[1]), m[2]
    return now - {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n)}[unit]


def load(since: datetime | None, svc: str | None) -> list[dict]:
    rows = []
    for file in sorted(LOG_DIR.glob("traffic-*.jsonl")):
        day = file.stem.removeprefix("traffic-")
        if since and day < (since - timedelta(days=1)).strftime("%Y-%m-%d"):
            continue
        for line in file.read_text(encoding="utf-8", errors="ignore").splitlines():
            try:
                row = json.loads(line)
                row["_ts"] = datetime.fromisoformat(row["ts"])
            except Exception:
                continue
            if since and row["_ts"] < since:
                continue
            if svc and row.get("svc") != svc:
                continue
            rows.append(row)
    return rows


def mb(n: float) -> str:
    return f"{n / 1e6:,.2f} Mo".replace(",", " ")


def kb(n: float) -> str:
    return f"{n / 1e3:,.1f} Ko".replace(",", " ")


def table(headers: list[str], rows: list[list], aligns: str | None = None) -> None:
    widths = [max(len(str(h)), *(len(str(r[i])) for r in rows)) if rows else len(str(h)) for i, h in enumerate(headers)]
    aligns = aligns or "l" + "r" * (len(headers) - 1)
    fmt = lambda cells: "  ".join(str(c).ljust(w) if a == "l" else str(c).rjust(w) for c, w, a in zip(cells, widths, aligns))
    print("  " + fmt(headers))
    print("  " + "  ".join("-" * w for w in widths))
    for r in rows:
        print("  " + fmt(r))


def status_bucket(status) -> str:
    if status == "cache":
        return "cache"
    try:
        code = int(status)
    except (TypeError, ValueError):
        return str(status) if status else "?"
    if code in (403, 429, 404, 401):
        return str(code)
    return f"{code // 100}xx"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("since", nargs="?", default="24h")
    ap.add_argument("--svc", choices=["vinted", "leboncoin", "ubereats", "youtube", "lacentrale"])
    ap.add_argument("--lines", action="store_true", help="détail par ligne proxy")
    args = ap.parse_args()

    since = parse_since(args.since)
    rows = load(since, args.svc)
    net = [r for r in rows if r["status"] != "cache"]
    hits = [r for r in rows if r["status"] == "cache"]
    total = sum(r["bytes"] for r in net)
    span = f"depuis {since.astimezone():%d/%m %H:%M}" if since else "depuis le début des logs"
    print(f"\nTrafic amont {span}  ({LOG_DIR})")
    if not rows:
        print("  aucune donnée.\n")
        return
    first, last = min(r["_ts"] for r in rows), max(r["_ts"] for r in rows)
    hours = (last - first).total_seconds() / 3600
    rate = f"  |  ~{mb(total / hours)}/h sur la période active" if hours >= 1 / 6 else ""
    print(f"  TOTAL : {mb(total)} en {len(net)} requêtes  |  {len(hits)} réponses servies par le cache{rate}")

    # per service / kind
    by_kind = defaultdict(lambda: {"n": 0, "b": 0, "comp": 0, "ms": [], "hits": 0})
    for r in net:
        k = by_kind[(r["svc"], r["kind"])]
        k["n"] += 1
        k["b"] += r["bytes"]
        k["comp"] += r.get("enc", "-") != "-" or r["bytes"] < 2000
        if r.get("ms") is not None:
            k["ms"].append(r["ms"])
    for r in hits:
        by_kind[(r["svc"], r["kind"])]["hits"] += 1
    print("\nPar service et type")
    out = []
    saved_total = 0
    for (svc, kind), k in sorted(by_kind.items(), key=lambda kv: -kv[1]["b"]):
        avg = k["b"] / k["n"] if k["n"] else 0
        saved = avg * k["hits"]
        saved_total += saved
        ms = sorted(k["ms"])
        out.append([svc, kind, k["n"], mb(k["b"]), f"{100 * k['b'] / total:.0f} %" if total else "-", kb(avg),
                    f"{100 * k['comp'] / k['n']:.0f} %" if k["n"] else "-", ms[len(ms) // 2] if ms else "-",
                    k["hits"], mb(saved) if k["hits"] and avg else "-"])
    table(["service", "type", "req", "volume", "part", "moy/req", "compressé", "ms méd.", "cache", "économisé~"], out, "llrrrrrrrr")
    if saved_total:
        print(f"  Le cache a évité environ {mb(saved_total)} (estimation : hits x taille moyenne du même type).")

    # statuses
    print("\nPar statut")
    st = defaultdict(lambda: [0, 0])
    for r in rows:
        s = st[(r["svc"], status_bucket(r["status"]))]
        s[0] += 1
        s[1] += r["bytes"]
    table(["service", "statut", "req", "volume"], [[a, b, v[0], mb(v[1])] for (a, b), v in sorted(st.items())], "llrr")

    # hourly
    print("\nPar heure (heure locale)")
    hourly = defaultdict(lambda: [0, 0])
    for r in net:
        h = hourly[r["_ts"].astimezone().strftime("%d/%m %Hh")]
        h[0] += 1
        h[1] += r["bytes"]
    peak = max(v[1] for v in hourly.values()) or 1
    table(["heure", "req", "volume", ""], [[h, v[0], mb(v[1]), "#" * max(1, round(30 * v[1] / peak))] for h, v in sorted(hourly.items())], "lrrl")

    # proxy lines
    via = defaultdict(lambda: {"n": 0, "b": 0, "bad": 0})
    for r in net:
        v = via[r.get("via", "direct")]
        v["n"] += 1
        v["b"] += r["bytes"]
        v["bad"] += status_bucket(r["status"]) in ("403", "429")
    direct = via.get("direct", {"n": 0, "b": 0})
    proxied = total - direct["b"]
    print(f"\nPar sortie : proxy {mb(proxied)} ({len(via) - (1 if 'direct' in via else 0)} lignes utilisées), direct {mb(direct['b'])}")
    if args.lines:
        table(["ligne", "req", "volume", "403/429"],
              [[k, v["n"], mb(v["b"]), v["bad"]] for k, v in sorted(via.items(), key=lambda kv: -kv[1]["b"])], "lrrr")
    else:
        burnt = sorted(((k, v) for k, v in via.items() if v["bad"]), key=lambda kv: -kv[1]["bad"])[:5]
        if burnt:
            print("  Lignes avec 403/429 : " + ", ".join(f"{k} ({v['bad']})" for k, v in burnt))
        print("  (--lines pour le détail par ligne)")
    print()


if __name__ == "__main__":
    main()
