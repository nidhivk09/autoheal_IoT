#!/bin/bash
# Starts the whole offline demo: bundled Postgres, the local hub (IoT Hub +
# ingestion + remediation + 5 simulated ESP32s) and the Django dashboard.
# Logs: data/logs/. Stop with ./stop.sh
#   ./start.sh             all 6 devices simulated (default)
#   ./start.sh --real-esp  esp32-01 is the real board over Wi-Fi + 5 simulated
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p data/logs
./stop.sh --quiet || true

export DEMO_SIMULATE_REAL=1
if [ "${1:-}" = "--real-esp" ]; then
  echo "esp32-01: waiting for the real board on Wi-Fi"
  export DEMO_SIMULATE_REAL=0
fi
.venv/bin/python run_hub.py > data/logs/hub.log 2>&1 &
echo $! > data/hub.pid

export PYTHONPATH="$PWD:$PWD/../webapp:$PWD/.."
export DJANGO_SETTINGS_MODULE=django_demo.settings
.venv/bin/python ../webapp/manage.py runserver 0.0.0.0:8000 > data/logs/django.log 2>&1 &
echo $! > data/django.pid

printf "starting"
for i in $(seq 1 60); do
  if curl -s -o /dev/null http://127.0.0.1:8000/ && curl -s -o /dev/null http://127.0.0.1:8080/; then
    echo " up."
    echo
    echo "  Dashboard:    http://localhost:8000      (login: admin / autoheal-demo)"
    echo "  Hub console:  http://localhost:8080"
    HOST=$(scutil --get LocalHostName 2>/dev/null || hostname)
    echo "  ESP32 MQTT:   ${HOST}.local:1884   or  $(ifconfig | awk '/inet / && $2!="127.0.0.1"{printf "%s ", $2}')"
    echo "  Logs:         offline_demo/data/logs/hub.log, django.log"
    open http://localhost:8080 >/dev/null 2>&1 || true
    open http://localhost:8000 >/dev/null 2>&1 || true
    exit 0
  fi
  printf "."; sleep 1
done
echo " failed to start; see data/logs/"; tail -20 data/logs/hub.log data/logs/django.log; exit 1
