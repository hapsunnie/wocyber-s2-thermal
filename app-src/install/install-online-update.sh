#!/bin/bash
# S2 硬件管家 —— 「在线升级」卡片安装器（s2update-install-1.2.14）
#
# 作用：给已安装的 S2 硬件管家补上「在线升级」卡片（2.0.4 这类还没有它的老版本用）。
#       装完之后在卡片里点「升级」，由卡片下载整包 fpk 并交给应用中心自己安装，
#       版本号 / 状态 / 更新说明全部由应用中心写，本安装器不碰数据库。
#
# 只写四处：
#   /vol1/@appcenter/s2hwctl/server/{s2update*.py,ed25519.py,s2update_pubkey.txt}
#   /usr/local/share/s2-cards/update/                 （卡片）
#   /vol1/@appcenter/s2hwctl/server/public/{index.html,cards.js}  （仅当宿主缺「槽」时补，增量插入）
#   /vol1/@appdata/s2hwctl/update/install-<ts>/        （本次备份）
# 不重写整个前端、不碰 server.py / cmd/* / VERSION —— VERSION 保持应用中心那一份，
# 免得卡片以为已是新版而永远不提示更新。
#
# 用法（NAS 上 root 执行）：
#   bash install-online-update.sh --dry-run
#   bash install-online-update.sh --yes
#   bash install-online-update.sh --restore <备份目录>

set -uo pipefail

APP="${S2_APP_ROOT:-/vol1/@appcenter/s2hwctl}"
APPSYS="${S2_APP_SYS:-/var/apps/s2hwctl}"
ETC="${S2_APP_ETC:-$APPSYS/etc}"
DATA="${S2_APP_DATA:-/vol1/@appdata/s2hwctl}"
CARDS="${S2_CARDS_DIR:-/usr/local/share/s2-cards}"
HERE="$(cd "$(dirname "$0")" && pwd)"
PAYLOAD="${PAYLOAD:-$HERE/../app}"
TS="$(date +%Y%m%d-%H%M%S)"
BK="$DATA/update/install-$TS"
MODE="install"

for a in "$@"; do
  case "$a" in
    --dry-run) MODE="dry" ;;
    --yes|-y)  MODE="yes" ;;
    --restore) MODE="restore" ;;
    --restore=*) MODE="restore"; BK="${a#*=}" ;;
    -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
  esac
done

say() { printf '\033[1;36m[online-update]\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m[online-update] %s\033[0m\n' "$*" >&2; exit 1; }

[ -f "$APP/server/server.py" ] || die "找不到 $APP/server/server.py，s2hwctl 装在哪？"
if [ "$MODE" != "dry" ] && [ "$(id -u)" != "0" ]; then die "需要 root：sudo bash $0 $*"; fi

FILES="server/s2update.py server/s2update_apply.py server/s2update_card.py server/ed25519.py server/s2update_pubkey.txt server/public/cards.js cards/update/card.json cards/update/card.html cards/update/card.js cards/update/run.sh"

# 卡片协议（wocyber_S2-接口协议规范-v1.0 §4）里，控制区的「槽」由宿主声明：
#   ① index.html 里每个子类一段 <section class="card" data-s2c-anchor="<subclass>"> 作锚点
#   ② cards.js 里 `TITLE_OF_SUB` 给标题、`sectionOf()` 按标题找那段
# 2.0.5+ 的宿主两者都有；2.0.4 及更早两者都缺。槽用增量插入补（不动宿主别的段落）；
# cards.js 按函数特征判定：缺 hydrateControl / mountPlain 说明是旧组件，整份换成随包这份
# （它就是同一个前端组件的当前版本，备份在案、可 --restore 还原）。
PUB="$APP/server/public"
IDX="$PUB/index.html"
CJS="$PUB/cards.js"
NEED_SLOT=0
NEED_CARDS_JS=0
[ -f "$IDX" ] && ! grep -q 'data-s2c-anchor="update"' "$IDX" && NEED_SLOT=1
if [ -f "$CJS" ]; then
  if ! grep -q "'update':" "$CJS" || ! grep -q "function hydrateControl" "$CJS" \
     || ! grep -q "function mountPlain" "$CJS"; then
    NEED_CARDS_JS=1
  fi
fi

for f in $FILES; do
  [ -f "$PAYLOAD/$f" ] || die "payload 缺文件：$f"
done

port() {
  local p
  p="$(sed -n 's/^[[:space:]]*PORT[[:space:]]*=[[:space:]]*\([0-9]\+\).*/\1/p' "$ETC/settings.conf" 2>/dev/null | head -1)"
  printf '%s' "${p:-18899}"
}

health() {
  for _ in $(seq 1 30); do
    curl -fsS --max-time 2 "http://127.0.0.1:$(port)/" >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

restart_detached() {
  # 本脚本是应用进程的 pty 子进程，直接重启会把自己一起带走 → 甩到独立会话里做
  setsid nohup bash -c "sleep 1; bash '$APPSYS/cmd/main' stop >/dev/null 2>&1; sleep 2; bash '$APPSYS/cmd/main' start >/dev/null 2>&1" \
    >/dev/null 2>&1 </dev/null &
  sleep 3
}

if [ "$MODE" = "restore" ]; then
  [ -d "$BK" ] || die "备份目录不存在：$BK"
  say "回滚自 $BK"
  cp -a "$BK/server/." "$APP/server/" 2>/dev/null || true
  rm -rf "$CARDS/update"
  [ -d "$BK/cards/update" ] && cp -a "$BK/cards/update" "$CARDS/update"
  restart_detached
  health && say "回滚完成" || say "已安排重启，请到应用中心确认"
  exit 0
fi

say "目标应用：$APP"
say "备份目录：$BK"
for f in $FILES; do printf '    %-34s %s 字节\n' "$f" "$(wc -c < "$PAYLOAD/$f")"; done
if [ "$MODE" = "dry" ]; then say "dry-run：未做任何写入"; exit 0; fi
# 不再询问 y/N：安装是一次性、可 --restore 回滚的补丁，问一句只会挡路。
# 要"只看不改"用 --dry-run，要"回滚"用 --restore <备份目录>。
if [ "$MODE" != "yes" ]; then
  MODE="yes"
  say "直接安装（不再询问 y/N；只看不改请用 --dry-run）"
fi

mkdir -p "$BK/server" "$BK/cards/update"
for f in s2update.py s2update_apply.py s2update_card.py ed25519.py s2update_pubkey.txt; do
  [ -f "$APP/server/$f" ] && cp -a "$APP/server/$f" "$BK/server/$f"
done
if [ "$NEED_SLOT" = "1" ] || [ "$NEED_CARDS_JS" = "1" ]; then
  mkdir -p "$BK/server/public"
  [ -f "$IDX" ] && cp -a "$IDX" "$BK/server/public/index.html"
  [ -f "$CJS" ] && cp -a "$CJS" "$BK/server/public/cards.js"
fi
for f in card.json card.html card.js run.sh; do
  [ -f "$CARDS/update/$f" ] && cp -a "$CARDS/update/$f" "$BK/cards/update/$f"
done
say "已备份到 $BK"

rollback() {
  set +e
  say "出现异常，回滚 …"
  cp -a "$BK/server/." "$APP/server/" 2>/dev/null
  rm -rf "$CARDS/update"
  cp -a "$BK/cards/update" "$CARDS/update" 2>/dev/null
  python3 -m py_compile "$APP/server/s2update.py" 2>/dev/null
  restart_detached
  health && say "已回滚，服务恢复" || say "回滚后服务未响应，见 $APPSYS/var/server.log"
}
trap rollback ERR

# 给老宿主补「槽」：index.html 加 section 锚点（cards.js 缺功能时由随包那份整份替换）。
# 只做增量插入，不重写文件、不动任何已有段落；两个文件都已备份，回滚即还原。
patch_host_slot() {
  IDX="$IDX" NEED_SLOT="$NEED_SLOT" python3 - <<'PY'
import os, re, sys

idx = os.environ["IDX"]
need_slot = os.environ["NEED_SLOT"] == "1"
if not need_slot:
    sys.exit(0)

BLOCK = '''  <!-- ================= 在线升级 ================= -->
  <!-- data-s2c-anchor="update"：整块内容由「在线升级」卡片构成（/usr/local/share/s2-cards/update），
       卡片没装就整块隐藏，不留空壳。由在线升级安装器补入，--restore 时整段撤掉。 -->
  <section class="card col-12" data-s2c-anchor="update">
    <div class="card-hd">
      <i class="code">UPD</i><h2>在线升级</h2><span class="hd-line"></span>
      <span class="hd-dot"></span>
    </div>
  </section>
'''

if need_slot:
    s = open(idx, encoding="utf-8").read()
    m = re.search(r'^[ \t]*<section class="card[^"]*"[^>]*id="card-scripts"', s, re.M)
    if m:
        pos = m.start()
    else:
        m = re.search(r'^[ \t]*</main>', s, re.M)
        if not m:
            sys.exit("index.html 里既没有 #card-scripts 也没有 </main>，拒绝改")
        pos = m.start()
    s = s[:pos] + BLOCK + s[pos:]
    open(idx, "w", encoding="utf-8", newline="\n").write(s)
PY
  local rc=$?
  [ "$rc" -eq 0 ] || { say "补槽失败（python rc=$rc）"; return 1; }
  if [ "$NEED_SLOT" = "1" ]; then
    grep -q 'data-s2c-anchor="update"' "$IDX" || { say "补槽后校验失败"; return 1; }
    say "index.html 已补「在线升级」槽（§4 宿主声明，--restore 可撤）"
  fi
  return 0
}

for f in s2update.py s2update_apply.py s2update_card.py ed25519.py s2update_pubkey.txt; do
  install -m 0644 "$PAYLOAD/server/$f" "$APP/server/$f"
done
if [ "$NEED_SLOT" = "1" ] || [ "$NEED_CARDS_JS" = "1" ]; then
  patch_host_slot || { rollback; exit 1; }
fi
if [ "$NEED_CARDS_JS" = "1" ]; then
  install -m 0644 "$PAYLOAD/server/public/cards.js" "$APP/server/public/cards.js"
  say "cards.js 是旧组件（缺 hydrateControl / mountPlain），已换成随包这份"
fi
python3 -m py_compile "$APP/server/s2update.py" "$APP/server/s2update_apply.py" \
  "$APP/server/s2update_card.py" || { rollback; exit 1; }
find "$APP/server" -name __pycache__ -type d -prune -exec rm -rf {} + 2>/dev/null

say "安装「在线升级」卡片 → $CARDS/update"
mkdir -p "$CARDS/update"
for f in card.json card.html card.js run.sh; do
  install -m 0644 "$PAYLOAD/cards/update/$f" "$CARDS/update/$f"
done
chmod 0755 "$CARDS/update/run.sh"

mkdir -p "$DATA/update"
if [ ! -f "$ETC/update.conf" ]; then
  printf '%s\n' \
    '# S2 硬件管家 在线升级源（可写多个，按顺序尝试）' \
    'UPDATE_URLS=https://gitee.com/hapsunnie/wocyber-s2-thermal/raw/main/update/latest.json,https://github.com/hapsunnie/wocyber-s2-thermal/releases/latest/download/latest.json' \
    'UPDATE_TIMEOUT=4' 'AUTO_CHECK=1' > "$ETC/update.conf"
  say "已写入默认升级源 $ETC/update.conf"
fi
trap - ERR

# ---- 装上即开启：每次安装都把「每日自动检查」打开 ----
# 口径（1.2.11 起）：安装 = 默认启用，不做"上次关着就一直关"的惯性。
# auto.disabled 只作提示：说明上次是你手动停用的，本次安装把它开回来了，要关请再点一次。
if [ -f "$DATA/update/auto.disabled" ]; then
  say "在线升级：上次是手动停用的，本次安装按默认重新开启（要关请在卡片里再停用一次）"
fi
if python3 "$APP/server/s2update_card.py" enable >/dev/null 2>&1; then
  say "在线升级：每日自动检查已默认开启"
else
  systemctl daemon-reload >/dev/null 2>&1
  systemctl enable --no-block s2hw-update-check.timer >/dev/null 2>&1
  systemctl start --no-block s2hw-update-check.timer >/dev/null 2>&1
  if systemctl is-active --quiet s2hw-update-check.timer; then
    say "在线升级：每日自动检查已默认开启（兜底直接拉 timer）"
  else
    say "在线升级：timer 未能启动，可稍后在卡片里手动点「启用」"
  fi
fi

say "重启应用 …"
restart_detached
if health; then
  say "安装完成：打开硬件管家应看到「在线升级」卡片，点「检查更新」「升级」即可"
else
  say "已写入并安排重启，窗口断开属正常，请到应用中心确认卡片是否出现"
fi
