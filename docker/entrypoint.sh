#!/usr/bin/env bash
set -euo pipefail

# Clean any stale Chromium Singleton* locks left behind by a previous container restart/recreate
rm -f /app/browser_profile/SingletonLock /app/browser_profile/SingletonSocket /app/browser_profile/SingletonCookie 2>/dev/null || true

if [ "${ENABLE_NOVNC:-false}" = "true" ]; then
  echo "[vaga-agent] Starting Xvfb + Fluxbox + x11vnc + noVNC on port ${NOVNC_PORT:-6080}..."
  Xvfb :99 -screen 0 1366x860x24 -ac +extension GLX +render -noreset >/tmp/xvfb.log 2>&1 &
  sleep 1
  fluxbox >/tmp/fluxbox.log 2>&1 &
  if [ -n "${VNC_PASSWORD:-}" ]; then
    x11vnc -storepasswd "${VNC_PASSWORD}" /tmp/vncpass >/dev/null 2>&1
    x11vnc -display :99 -forever -shared -rfbauth /tmp/vncpass -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
  else
    x11vnc -display :99 -forever -shared -nopw -rfbport 5900 >/tmp/x11vnc.log 2>&1 &
  fi
  websockify --web=/usr/share/novnc "${NOVNC_PORT:-6080}" localhost:5900 >/tmp/novnc.log 2>&1 &
fi

exec "$@"
