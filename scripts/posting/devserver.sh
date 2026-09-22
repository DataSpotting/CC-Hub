#!/usr/bin/env bash
# Start/stop/restart the dev server. Usage: scripts/devserver.sh {start|stop|restart|log}
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PIDFILE="$ROOT/.devserver.pid"
LOGFILE="${DEVSERVER_LOG:-$ROOT/.devserver.log}"
HOST="${APP_HOST:-127.0.0.1}"
PORT="${APP_PORT:-8080}"

stop_server() {
  if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    kill "$(cat "$PIDFILE")" 2>/dev/null
    for _ in $(seq 1 10); do
      kill -0 "$(cat "$PIDFILE")" 2>/dev/null || break
      sleep 0.5
    done
  fi
  rm -f "$PIDFILE"
}

start_server() {
  cd "$ROOT" || exit 1
  # One worker on purpose: the scheduler lives in-process, and a second copy
  # would mean a second scheduler racing for the same posts.
  nohup "$ROOT/.venv/bin/uvicorn" app.main:app \
    --host "$HOST" --port "$PORT" --workers 1 > "$LOGFILE" 2>&1 &
  echo $! > "$PIDFILE"

  for _ in $(seq 1 30); do
    if curl -sf -o /dev/null "http://$HOST:$PORT/health" 2>/dev/null; then
      echo "Dev server up on http://$HOST:$PORT (pid $(cat "$PIDFILE"))"
      return 0
    fi
    sleep 1
  done

  echo "Dev server failed to start. Last lines of $LOGFILE:" >&2
  tail -25 "$LOGFILE" >&2
  return 1
}

case "${1:-restart}" in
  start)   start_server ;;
  stop)    stop_server && echo "Stopped." ;;
  restart) stop_server; start_server ;;
  log)     tail -n "${2:-40}" "$LOGFILE" ;;
  *)       echo "Usage: $0 {start|stop|restart|log [lines]}" >&2; exit 2 ;;
esac
