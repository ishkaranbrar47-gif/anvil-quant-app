#!/bin/sh
# Anvil Quant app for Mac and Linux. On a Mac you can double-click start-mac.command instead.
# The first start sets everything up in a .venv folder next to this file.
cd "$(dirname "$0")" || exit 1
PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "Python 3.11 or newer is needed. Install it from https://www.python.org/downloads/ and start this again."
  [ "$(uname)" = "Darwin" ] && open "https://www.python.org/downloads/"
  exit 1
fi
if [ ! -x .venv/bin/python ]; then
  echo "First start: setting up the app, about a minute..."
  if ! "$PY" -m venv .venv; then
    rm -rf .venv
    echo "Could not set up the app. On Ubuntu or Debian, run:  sudo apt install python3-venv  and start this again."
    exit 1
  fi
fi
.venv/bin/python -m pip install -r requirements.txt --quiet --disable-pip-version-check || exit 1
exec .venv/bin/python -m anvil_connector
