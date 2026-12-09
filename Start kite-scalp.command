#!/bin/bash
# kite-scalp launcher for macOS and Linux. Mac: double-click it in Finder.
# Linux: run it from a terminal:  ./"Start kite-scalp.command"
# First run creates the Python environment, installs requirements and a DRY RUN .env.
cd "$(dirname "$0")" || exit 1

pause_exit() { echo; read -r -p "Press Enter to close this window." _; exit "${1:-1}"; }

if [ ! -x .venv/bin/python ]; then
  echo "First run: setting up the Python environment..."
  if command -v uv >/dev/null 2>&1; then
    uv venv --python 3.12 .venv || pause_exit 1
  else
    PY=""
    for c in python3.12 /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 /Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12; do
      command -v "$c" >/dev/null 2>&1 && { PY="$c"; break; }
    done
    [ -n "$PY" ] || { echo "Python 3.12 is needed. Install it from https://www.python.org/downloads/ and double-click this file again."; pause_exit 1; }
    "$PY" -m venv .venv || pause_exit 1
  fi
fi

# Install requirements on first run and whenever requirements.txt changes.
STAMP=.venv/.requirements.sha256
if command -v sha256sum >/dev/null 2>&1; then NEW=$(sha256sum requirements.txt | cut -d' ' -f1)
else NEW=$(shasum -a 256 requirements.txt | cut -d' ' -f1); fi
if [ "$(cat "$STAMP" 2>/dev/null)" != "$NEW" ]; then
  echo "Installing requirements..."
  if command -v uv >/dev/null 2>&1; then
    uv pip install -q --python .venv/bin/python -r requirements.txt || pause_exit 1
  else
    .venv/bin/python -m pip install -q --retries 10 --timeout 60 -r requirements.txt || pause_exit 1
  fi
  echo "$NEW" > "$STAMP"
fi

if [ ! -f .env ]; then
  cp .env.example .env && chmod 600 .env
  echo "Created .env in DRY RUN mode. Add your Kite API key and secret on the Settings page."
fi

export KITE_SCALP_LAUNCHER=1
while true; do
  .venv/bin/python -m kite_scalp
  code=$?
  if [ "$code" -eq 3 ]; then echo "Restarting with the new settings..."; sleep 1; continue; fi
  break
done
[ "$code" -eq 0 ] || { echo "kite-scalp stopped with an error (code $code). See the messages above or logs/kite_scalp.log."; pause_exit "$code"; }
