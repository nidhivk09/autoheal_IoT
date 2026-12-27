#!/bin/bash
# One-time setup (needs internet once, for pip/PlatformIO). After this the
# demo runs fully offline. Safe to re-run.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3.11 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python gen_cert.py
./build_firmware.sh
.venv/bin/python seed.py
echo
echo "setup done. Start the demo with ./start.sh"
