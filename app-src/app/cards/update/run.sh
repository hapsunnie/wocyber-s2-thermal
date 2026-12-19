#!/bin/bash
# 「在线更新」卡片执行端：动作全部转给 server/s2update_card.py。
# 卡片 run.sh 有 20 秒硬超时，status/check 都控制在 2×4 秒内返回，重活由 update 派后台。
set -u
OP="${1:-status}"
PJ="${2-}"
[ -z "$PJ" ] && PJ='{}'

for APP in /var/apps/s2hwctl/target /vol1/@appcenter/s2hwctl; do
  [ -f "$APP/server/s2update_card.py" ] && break
done
PY="${S2_PY:-/usr/bin/python3}"
[ -x "$PY" ] || PY="$(command -v python3 || echo /usr/bin/python3)"

ERR=/var/apps/s2hwctl/var/update/card.err
mkdir -p "$(dirname "$ERR")" 2>/dev/null || ERR=/tmp/s2upcheck-card.err

fail() { printf '{"ok":false,"msg":"%s"}\n' "$(printf '%s' "$1" | sed 's/["\\]/ /g')"; exit 0; }

[ -f "$APP/server/s2update_card.py" ] || fail "找不到 s2update_card.py（应用目录异常）"

case "$OP" in
  status|check|enable|disable|update)
    "$PY" "$APP/server/s2update_card.py" "$OP" "$PJ" 2>>"$ERR" \
      || fail "执行失败，详见 $ERR"
    ;;
  *) fail "不支持的 op：$OP" ;;
esac
