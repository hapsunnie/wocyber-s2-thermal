#!/bin/bash
# s2upcheck 模块入口：hwctl 以 `SCRIPT <子命令>` 调用，子命令 = ENABLE/DISABLE 序列项 + status/status-static。
# 每个子命令都必须快（op_patch 每个 30 秒、patch_view 15 秒），重活一律派后台 worker。
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
PY="${S2_PY:-/usr/bin/python3}"
[ -x "$PY" ] || PY="$(command -v python3 || echo /usr/bin/python3)"
WORK="${S2_UPCHECK_DIR:-/var/lib/s2upcheck}"
mkdir -p "$WORK" 2>/dev/null || WORK=/tmp

case "${1:-status}" in
  status|status-static|upgrade|rollback)
    exec "$PY" "$HERE/upcheck.py" "$1"
    ;;
  *)
    echo "未知子命令：$1（可用 status / status-static / upgrade / rollback）" >&2
    exit 2
    ;;
esac
