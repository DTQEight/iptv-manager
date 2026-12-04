#!/bin/sh
# 一个容器里跑两个进程：udpxy（组播转 HTTP-TS） + 管理页（Flask + waitress）
set -e

log() { echo "[iptv] $*"; }

if [ "${UDPXY_ENABLE:-1}" != "0" ]; then
  UDPXY_PORT="${UDPXY_PORT:-4022}"
  set -- -p "$UDPXY_PORT" -T -c "${UDPXY_CLIENTS:-10}" -B "${UDPXY_BUFSIZE:-65536}" -M "${UDPXY_BUFFERS:-32}"
  [ -n "${UDPXY_IFACE}" ] && set -- "$@" -m "$UDPXY_IFACE"
  [ -n "${UDPXY_BIND}" ] && set -- "$@" -a "$UDPXY_BIND"
  log "启动 udpxy: udpxy $*"
  # udpxy 崩了就自动重起，别让整个容器跟着挂
  (
    while :; do
      if /usr/local/bin/udpxy "$@"; then
        rc=0
      else
        rc=$?
      fi
      log "udpxy 退出（code $rc），3 秒后重启"
      sleep 3
    done
  ) &
else
  log "UDPXY_ENABLE=0，跳过 udpxy"
fi

log "启动管理页: port ${PORT:-8080}"
exec python -m app.server
