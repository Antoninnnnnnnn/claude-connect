#!/usr/bin/env bash
# Run offline tests, optionally scoped to one service and/or followed by live canaries.
# scripts/run_tests.sh [--service ecoledirecte] [--live]
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
ROOT=$(pwd)

declare -A VENVS=(
  [vinted]=".venv"
  [leboncoin]=".venv"
  [lacentrale]=".venv"
  [ecoledirecte]="venv"
  [youtube]=".venv"
  [github]=".venv"
  [ubereats]=".venv"
)
services=(vinted leboncoin ecoledirecte lacentrale youtube github ubereats)
selected=""
live=false
while [ "$#" -gt 0 ]; do
  case "$1" in
    --live) live=true; shift ;;
    --service)
      if [ "$#" -lt 2 ]; then echo "--service requires a name" >&2; exit 2; fi
      selected="$2"
      if [ -z "$selected" ] || [ -z "${VENVS[$selected]+exists}" ]; then echo "Unknown service: $selected" >&2; exit 2; fi
      services=("$selected")
      shift 2
      ;;
    --help|-h)
      echo "Usage: scripts/run_tests.sh [--service SERVICE] [--live]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

status=0
tested=0
for service in "${services[@]}"; do
  python="$ROOT/$service/${VENVS[$service]}/bin/python"
  if [ ! -x "$python" ]; then
    echo "== $service: SKIP (no venv at $service/${VENVS[$service]})"
    if [ -n "$selected" ]; then status=1; fi
    continue
  fi
  tested=$((tested + 1))
  echo "== $service"
  ( cd "$service" && "$python" -m pytest --disable-warnings ) || status=1
done
if [ "$tested" -eq 0 ]; then status=1; fi

if $live; then
  echo "== live upstream canaries"
  runner="${selected:-lacentrale}"
  python="$ROOT/$runner/${VENVS[$runner]}/bin/python"
  args=(tests_live -m live -rs --tb=short)
  if [ -n "$selected" ]; then args+=(-k "${selected/lacentrale/centrale}"); fi
  if [ "$selected" = "github" ]; then
    echo "No live canaries for GitHub" >&2
    status=1
  elif [ ! -x "$python" ]; then
    echo "Missing live-test environment: $python" >&2
    status=1
  else
    "$python" -m pytest "${args[@]}" || status=1
  fi
fi

if [ "$status" -eq 0 ]; then echo "ALL GREEN"; else echo "FAILURES ABOVE"; fi
exit "$status"
