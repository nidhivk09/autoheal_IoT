#!/bin/bash
# Builds the offline firmware (flash image + the two OTA images the hub serves).
set -euo pipefail
cd "$(dirname "$0")"
PIO=.venv/bin/pio
$PIO run -d firmware -e esp32dev -e esp32dev_next -e esp32dev_bad
mkdir -p firmware_bin
cp firmware/.pio/build/esp32dev_next/firmware.bin firmware_bin/firmware-1.2.0.bin
cp firmware/.pio/build/esp32dev_bad/firmware.bin  firmware_bin/firmware-1.2.1-bad.bin
cat > firmware_bin/releases.json <<'JSON'
[
  {"blob_name": "firmware-1.2.0.bin", "version": "1.2.0", "variant": "good"},
  {"blob_name": "firmware-1.2.1-bad.bin", "version": "1.2.1-bad", "variant": "bad"}
]
JSON
echo "firmware ready: flash image firmware/.pio/build/esp32dev (1.1.0), OTA images in firmware_bin/"
