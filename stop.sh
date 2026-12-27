#!/bin/bash
set -eu
cd "$(dirname "$0")"
PID_FILE="runtime/server.pid"
if [ ! -f "$PID_FILE" ]; then
  echo "Pixel Office is not running (no pid file)."
  exit 0
fi
PID="$(cat "$PID_FILE" 2>/dev/null || true)"
if [ -z "$PID" ] || ! kill -0 "$PID" 2>/dev/null; then
  echo "Pixel Office is not running (stale pid file removed)."
  rm -f "$PID_FILE" runtime/session.json
  exit 0
fi
COMMAND="$(ps -p "$PID" -o command= 2>/dev/null || true)"
case "$COMMAND" in
  *pixel-office/app.py*) ;;
  *)
    echo "Refusing to stop pid $PID because it does not look like Pixel Office: $COMMAND" >&2
    exit 1
    ;;
esac
kill -TERM "$PID"
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if ! kill -0 "$PID" 2>/dev/null; then
    break
  fi
  sleep 0.3
done
if kill -0 "$PID" 2>/dev/null; then
  echo "Pixel Office did not stop after SIGTERM (pid $PID)." >&2
  exit 1
fi
rm -f "$PID_FILE" runtime/session.json
echo "Pixel Office stopped."
