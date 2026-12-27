#!/bin/bash
# Stops the hub, the dashboard and the bundled Postgres.
cd "$(dirname "$0")"
for name in hub django; do
  if [ -f data/$name.pid ]; then
    pid=$(cat data/$name.pid)
    pkill -P "$pid" 2>/dev/null; kill "$pid" 2>/dev/null
    rm -f data/$name.pid
  fi
done
pkill -f "offline_demo/run_hub.py" 2>/dev/null
pkill -f "run_hub.py" 2>/dev/null
pkill -f "manage.py runserver 0.0.0.0:8000" 2>/dev/null
if [ "${1:-}" != "--quiet" ]; then
  [ -d data/pg ] && .venv/bin/python -c "
import pgserver, demo_common
try:
    pgserver.get_server(demo_common.PG_DIR, cleanup_mode='stop').cleanup()
except Exception as e: print(e)
" 2>/dev/null
  echo "stopped"
fi
exit 0
