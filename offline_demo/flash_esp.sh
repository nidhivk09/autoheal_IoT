#!/bin/bash
# Flashes the offline-demo firmware onto the ESP32 over USB and provisions it
# to join a Wi-Fi network and talk to THIS laptop's hub.
#
#   ./flash_esp.sh --ssid "Hotspot name" [--password ...] [--host 192.168.x.y] [--port /dev/cu.usbserial-0001]
#
# --host defaults to <this Mac>.local (found over mDNS, survives IP changes).
# If the ESP logs "could not resolve hub host", re-run with --host <laptop IP>
# (shown by ./start.sh and on the hub console). Provisioning only, no flashing:
#   .venv/bin/python provision_esp.py --ssid ... [--host ...]
set -euo pipefail
cd "$(dirname "$0")"
PORT_ARGS=()
for ((i=1; i<=$#; i++)); do
  if [ "${!i}" = "--port" ]; then j=$((i+1)); PORT_ARGS=(--upload-port "${!j}"); fi
done
.venv/bin/pio run -d firmware -e esp32dev -t upload "${PORT_ARGS[@]}"
sleep 2
.venv/bin/python provision_esp.py "$@"
