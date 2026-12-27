#!/bin/bash
set -eu
umask 077
cd "$(dirname "$0")"
mkdir -p runtime data tasks static
PORT="${PIXEL_OFFICE_PORT:-18765}"
PID_FILE="runtime/server.pid"
SESSION_FILE="runtime/session.json"
if [ -f "$PID_FILE" ]; then
  OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "Pixel Office is already running (pid $OLD_PID)."
    if [ -f "$SESSION_FILE" ]; then
      python3 -c 'import json; print(json.load(open("runtime/session.json"))["url"])'
    fi
    exit 0
  fi
fi
TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
PIXEL_OFFICE_TOKEN="$TOKEN" nohup python3 "$PWD/app.py" --port "$PORT" >runtime/server.log 2>&1 &
chmod 600 runtime/server.log 2>/dev/null || true
PID="$!"
echo "$PID" > "$PID_FILE"
chmod 600 "$PID_FILE" 2>/dev/null || true
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if [ -f "$SESSION_FILE" ] && kill -0 "$PID" 2>/dev/null; then
    break
  fi
  sleep 0.3
done
if ! kill -0 "$PID" 2>/dev/null; then
  echo "Pixel Office failed to start. Log:" >&2
  tail -n 30 runtime/server.log >&2 || true
  exit 1
fi
echo "Pixel Office started (pid $PID), listening only on 127.0.0.1:$PORT"
python3 -c 'import json; print(json.load(open("runtime/session.json"))["url"])'
