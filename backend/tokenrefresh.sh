#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AUTH_VENV="${BROWN_GP_AUTH_VENV:-$HOME/.config/brown-gp/auth-venv}"
PYTHON_BIN="${PYTHON_BIN:-$AUTH_VENV/bin/python}"

if [[ ! -x "$PYTHON_BIN" ]]; then
  cat >&2 <<EOF
Brown GP auth environment not found.

Create it once with:

  python -m venv "$AUTH_VENV"
  "$AUTH_VENV/bin/python" -m pip install --upgrade pip
  "$AUTH_VENV/bin/python" -m pip install --upgrade fastf1

Then run this command again.
EOF
  exit 1
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/token-refresh.py"
