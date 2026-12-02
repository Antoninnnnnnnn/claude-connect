#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
# Settings loads the shared .env and defaults to loopback, just like systemd.
exec ./venv/bin/python main.py
