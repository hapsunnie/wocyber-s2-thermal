#!/usr/bin/env bash
#S2PKG:type=orchestrator ver=1.0.8 root=1 form=single-sh
# =============================================================================
# S2 迁移总控 1.0.8 —— 一条链把老用户从旧自愈族搬到 base + 自愈 2.x
#
#   ① 摘旧甲   S2旧补丁清理-<ver>.sh --apply --yes
#   ② 闸门 A   --verify-old-clean 必须返回 0（旧族单元 0 / 旧族入口 0），否则当场停
#   ③ 铺底     s2-base-pkg-<ver>.run --apply        （r2 dtb + board.json + fdtfile + rtc + scsi）
#   ④ 闸门 B   s2-base-pkg --status 必须返回 0
#   ⑤ 装自愈   S2自愈-<ver>.run --mode=c            （A 开机 + B 关机前 + C 实时 + 每日巡检）
#   ⑥ 闸门 C   S2自愈 --status / --audit 必须返回 0
#   ⑦ 终验     --verify-old-clean 再来一次 + 提示 reboot
#
# 每一步失败即停（fail-fast），不带着半套往下走；停下的地方会打印“到哪一步了 + 怎么退”。
#
# 组件不在本脚本里：从脚本所在目录自动找同目录的最新版，也可以用参数显式指定。
#   找的顺序：S2旧补丁清理-*.sh（取版本最大）、s2-base-pkg-*.run（排除 -img / 窗口版）、
#             S2自愈-*.run，没有再找 S2自愈-*.sh；都按 sort -V 取最大，
#             所以出 2.1 / 3.x 不用再改这行。自动发现只认 2.0 及以上，
#             目录里只剩旧族（S2自愈-1.x）就忽略并提示，免得把旧甲装回去。
#   base 还会去 /var/lib/s2-ref/ 找已经装进库的那份（装过一次 base 的机器不用再带包）。
#
# 已迁移保护：机器上 base 库 + s2-heal.sh + s2-heal-base.service 三件都在，说明已经是新架构，
#   本脚本拒绝再跑一遍（退出码 11），只给复核命令；确实要重来才加 --force-migrate。
#
# 用法：
#   sudo bash S2迁移总控-1.0.8.sh               # 数字菜单（脚本窗口用这个）
#   sudo bash S2迁移总控-1.0.8.sh --plan        # 只打印要做什么，不改任何东西
#   sudo bash S2迁移总控-1.0.8.sh --status      # 只读现状（三件套各自的判定）
#   sudo bash S2迁移总控-1.0.8.sh --apply --yes # 直接跑完整条链
#   sudo bash S2迁移总控-1.0.8.sh --apply --mode=c --no-reboot
#   sudo bash S2迁移总控-1.0.8.sh --rollback    # 尽力回退：自愈 --revert + 旧甲 --rollback
#   bash S2迁移总控-1.0.8.sh --check            # 只校验总控自身与三组件包体
#
#   --cleanup=路径  --base=路径  --heal=路径   # 显式指定组件，跳过自动发现
#   --force-migrate                            # 已在新架构也照样重跑（慎用）
# =============================================================================
set -u

VER='1.0.8'
SELF="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"
SDIR="$(dirname "$SELF")"
MODE='c'
NO_REBOOT=0
YES=0
FORCE=0
ROOT="${S2_ROOT:-}"                               # 仅测试用：沙箱根，真机为空
REFLIB="$ROOT/var/lib/s2-ref"
TAB="$(printf '\t')"

CLEANUP=''
BASE=''
HEAL=''
HEAL_BAD=''
LOG=''

say()  { printf '%s\n' "$*"; }
ok()   { printf '✅ %s\n' "$*"; }
warn() { printf '⚠  %s\n' "$*" >&2; }
err()  { printf '❌ %s\n' "$*" >&2; }
hr()   { say '============================================================'; }
sha_of(){ [ -f "$1" ] && sha256sum "$1" 2>/dev/null | awk '{print $1}'; }

# ------------------------------------------------------------------ 组件发现
pick_latest() {                                   # 参数=候选文件（glob 在调用处展开）
  local f best=''
  for f in "$@"; do
    [ -f "$f" ] || continue
    case "$f" in *-img-*|*窗口版*) continue ;; esac
    if [ -z "$best" ]; then best="$f"; continue; fi
    best="$(printf '%s\n%s\n' "$best" "$f" | sort -V | tail -n1)"
  done
  printf '%s' "$best"
}

discover() {
  [ -n "$CLEANUP" ] || CLEANUP="$(pick_latest "$SDIR"/S2旧补丁清理-*.sh)"
  [ -n "$BASE" ]    || BASE="$(pick_latest "$SDIR"/s2-base-pkg-*.run)"
  [ -n "$BASE" ]    || BASE="$(pick_latest "$SDIR"/s2-base-pkg/out/s2-base-pkg-*.run)"
  [ -n "$BASE" ]    || BASE="$(pick_latest "$REFLIB"/s2-base-pkg-*.run)"
  [ -n "$HEAL" ]    || HEAL="$(pick_heal "$SDIR")"
  # 目录里只剩旧族（S2自愈-1.x）时不能就这么装回去，那不是迁移是倒退：
  # 只拦自动发现，--heal= 显式指定不拦（那是你自己确认过的）
  if [ -n "$HEAL" ] && ! heal_ver_ok "$HEAL"; then HEAL_BAD="$HEAL"; HEAL=''; fi
  # 旧甲复核的参数名：清理脚本 >= 1.2.9 叫 --verify-old-clean，更早的只认 --verify-bare。
  # 按脚本里有没有这个字串决定，不按版本号猜——脚本可以被改名。
  VCHK='--verify-old-clean'
  [ -f "$CLEANUP" ] && ! grep -q -- '--verify-old-clean' "$CLEANUP" && VCHK='--verify-bare'
}

heal_ver() {                                      # 版本串：优先读 #S2PKG 头，读不到退回文件名
  local v
  v="$(ver_of "$1")"
  case "$v" in ''|'?'|*[!0-9.]*) v="$(basename "$1" | sed -n 's/^S2自愈-\([0-9][0-9.]*\).*/\1/p')" ;; esac
  printf '%s' "$v"
}

pick_heal() {                                     # 目录="$1"：.run 和 .sh 一起比版本，不按后缀分组
  local f k bk='' bf=''              # 同版本时 .run 优先（key 第二段 1 压 0）
  for f in "$1"/S2自愈-*.run "$1"/S2自愈-*.sh; do
    [ -f "$f" ] || continue
    case "$f" in *-img-*|*窗口版*) continue ;; esac
    k="$(heal_ver "$f")|$(case "$f" in *.run) printf 1 ;; *) printf 0 ;; esac)"
    if [ -z "$bf" ] || [ "$(printf '%s\n%s\n' "$bk" "$k" | sort -V | tail -n1)" = "$k" ]; then
      bk="$k"; bf="$f"
    fi
  done
  printf '%s' "$bf"
}

ver_of() {                                        # 从 #S2PKG 头里抠 ver=
  [ -f "$1" ] || { printf '?'; return; }
  sed -n '1,3p' "$1" 2>/dev/null | grep -o 'ver=[0-9][^ ]*' | head -n1 | cut -d= -f2 || printf '?'
}

heal_ver_ok() {                                   # 自愈包 >= 2.0 才算新族（1.x 是旧甲）
  local v
  v="$(heal_ver "$1")"
  case "${v%%.*}" in ''|*[!0-9]*) return 1 ;; esac
  [ "${v%%.*}" -ge 2 ]
}

# ------------------------------------------------------------------ 运行器
run_step() {                                      # $1=标题  其余=命令
  local title="$1"; shift
  hr
  say "▶ $title"
  say "  \$ $*"
  local rc
  if [ -n "$LOG" ]; then
    "$@" 2>&1 | tee -a "$LOG"
    rc="${PIPESTATUS[0]}"
  else
    "$@"; rc=$?
  fi
  return "$rc"
}

abort() {                                         # $1=退出码 $2=原因
  local code="$1" why="$2"
  say ''
  hr
  err "已停止：$why（退出码 $code）"
  say ''
  say '现在机器处在什么状态：'
  say '  · 旧甲若已摘净，机器就是「旧自愈零残留」：启动面还是旧的 r1 dtb，功能不缺，只是没人看守'
  say '  · base 若已装完，启动面是新 r2 dtb；此时还没自愈，重启也能起来'
  say '  · 自愈若已装完，它只认 /var/lib/s2-ref/active/manifest.json，不会乱动东西'
  say ''
  say '怎么退（按已走到哪一步选，都不用改 /boot）：'
  [ -n "$HEAL" ] && [ -f "$HEAL" ] && \
    say "  · 撤掉新自愈      sudo bash $HEAL --revert"
  [ -n "$CLEANUP" ] && [ -f "$CLEANUP" ] && \
    say "  · 把旧甲放回去    sudo bash $CLEANUP --rollback --yes"
  say '  · base 装完不回退（基础包是基石，回退等于回到旧 r1 dtb，没必要）；真要去 r1 只能重刷镜像'
  [ -n "$LOG" ] && say "  · 本次日志        $LOG"
  say ''
  say '把日志发我，我按退出码定位到具体哪一行。'
  exit "$code"
}

# ------------------------------------------------------------------ 前置检查
precheck() {
  local bad=0 f
  hr
  say "前置检查（总控 $VER）"
  if [ "$(id -u)" != 0 ]; then err '需要 root：sudo bash 本脚本'; exit 10; fi
  ok 'root'
  _chk() {                                       # $1=中文名 $2=参数名 $3=路径
    if [ -z "${3:-}" ] || [ ! -f "$3" ]; then
      err "$1 组件没找到（同目录下应有对应文件，或用 --$2=路径 指定）"; bad=$((bad+1)); return 1
    fi
    ok "$1：$(basename "$3")  ver=$(ver_of "$3")  sha=$(sha_of "$3" | cut -c1-12)…"
  }
  _chk 清理 cleanup "$CLEANUP"
  _chk base base "$BASE"
  _chk 自愈 heal "$HEAL"
  [ "$bad" = 0 ] || exit 10

  # 三个组件各自的包体自检
  local rc
  bash "$CLEANUP" --check >/dev/null 2>&1; rc=$?
  [ "$rc" = 0 ] && ok '清理脚本自检通过' || { err "清理脚本自检失败（rc=$rc）"; bad=$((bad+1)); }
  bash "$BASE" --check >/dev/null 2>&1; rc=$?
  [ "$rc" = 0 ] && ok 'base 包体完整' || { err "base --check 失败（rc=$rc）"; bad=$((bad+1)); }
  bash "$HEAL" --check >/dev/null 2>&1; rc=$?
  [ "$rc" = 0 ] && ok '自愈包体完整' || { err "自愈 --check 失败（rc=$rc）"; bad=$((bad+1)); }

  # 空间：/boot 要放 74 KB dtb + 备份，/ 要解包
  local bf rf
  bf="$(df -Pk /boot 2>/dev/null | awk 'NR==2{print $4}')"
  rf="$(df -Pk / 2>/dev/null | awk 'NR==2{print $4}')"
  [ -n "${bf:-}" ] && [ "$bf" -gt 5120 ] 2>/dev/null && ok "/boot 可用 ${bf} KB" || warn "/boot 可用 ${bf:-?} KB，偏紧（需要 ≥5 MB）"
  [ -n "${rf:-}" ] && [ "$rf" -gt 20480 ] 2>/dev/null && ok "/ 可用 ${rf} KB"   || warn "/ 可用 ${rf:-?} KB，偏紧（需要 ≥20 MB）"

  [ "$bad" = 0 ] || exit 10
  return 0
}

# ------------------------------------------------------------------ 现状
show_state() {
  local rc
  hr
  say "现状（只读，总控 $VER）"
  discover
  say ''
  if [ -f "$CLEANUP" ]; then
    say '── 旧甲 ──'
    if [ -n "$LOG" ]; then bash "$CLEANUP" --status 2>&1 | tee -a "$LOG"; else bash "$CLEANUP" --status; fi
    bash "$CLEANUP" "$VCHK" >/dev/null 2>&1; rc=$?
    say ''; [ "$rc" = 0 ] && ok '旧甲判定：旧自愈零残留（新族自愈另算，见下）' || warn "旧甲判定：旧自愈还有入口（rc=$rc）"
  else
    err '找不到清理脚本'; fi
  say ''
  if [ -f "$BASE" ]; then
    say '── base ──'
    bash "$BASE" --status; rc=$?
    say ''; [ "$rc" = 0 ] && ok 'base 判定：落点全对' || warn "base 判定：有偏差（rc=$rc）"
  else
    err '找不到 base 包（同目录、s2-base-pkg/out/、/var/lib/s2-ref 都没有；用 --base=路径 指定）'; fi
  say ''
  if [ -f "$HEAL" ]; then
    say "── 自愈 $(heal_ver "$HEAL") ──"
    bash "$HEAL" --status; rc=$?
    say ''; [ "$rc" = 0 ] && ok '自愈判定：与库一致' || warn "自愈判定：有偏差（rc=$rc）"
  else
    warn '找不到自愈包（还没到那一步就正常）'; fi
  say ''
  say '下一步：--plan 看计划，--apply --yes 直接跑'
}

# ------------------------------------------------------------------ 计划
show_plan() {
  hr
  say "迁移计划（总控 $VER，mode=$MODE）—— 只说，不做"
  say ''
  say "1) 摘旧甲    $(basename "${CLEANUP:-?}")  --apply --yes"
  say "   · 停/禁/挪出 fix-fnenv、s2-boot-watch.*、s2-dtb-guard.* 及早期代残留"
  say '   · 注释 cron / rc.local / rc*.d / udev(/etc) / profile.d / bashrc / at 作业，终止在跑的旧脚本'
  say '   · 收走 claim 与 50-s2-dtb-guard.conf；脚本本体、conf、dtb.ref、/boot 一个字节不动'
  say ''
  say "2) 闸门 A    $VCHK 必须 0（旧族单元 0 / 旧族入口 0），否则停在这里"
  say ''
  say "3) 铺底      $(basename "${BASE:-?}")  --apply"
  say '   · 落 r2 dtb（74,788 B，db5c54bd…）、board.json、rtc conf、scsi unit，fnEnv 只改 fdtfile 一行'
  say ''
  say '4) 闸门 B    base --status 必须 0'
  say ''
  say "5) 装自愈    $(basename "${HEAL:-?}")  --mode=$MODE"
  say '   · A 开机修 + B 关机前修 + C 运行期实时 + 每日巡检；引擎只调库内 base --apply'
  say ''
  say '6) 闸门 C    自愈 --status / --audit 必须 0'
  say ''
  say "7) 终验      $VCHK 再来一次；最后提示 reboot$([ "$NO_REBOOT" = 1 ] && echo '（本次 --no-reboot，只提示不自启）')"
  say ''
  say '全程失败即停，停下时打印“到哪一步 + 怎么退”。日志落 /var/log/s2-migrate-*.log'
}

# ------------------------------------------------------------------ 已迁移保护
migrated() {                                      # 新架构三件是否都在
  local n=0
  [ -f "$REFLIB/active/manifest.json" ]                 && n=$((n+1))
  [ -f "$ROOT/usr/local/sbin/s2-heal.sh" ]              && n=$((n+1))
  [ -f "$ROOT/etc/systemd/system/s2-heal-base.service" ] && n=$((n+1))
  [ "$n" = 3 ]
}

guard_migrated() {                                # 已在 2.0.x 架构上就别再迁移一遍
  migrated || return 0
  if [ "$FORCE" = 1 ]; then warn '已在新架构，但指定了 --force-migrate，继续'; return 0; fi
  hr
  ok '这台机器已经是新架构：/var/lib/s2-ref/active + s2-heal.sh + s2-heal-base.service 三件都在'
  say ''
  say '不需要再迁移。要确认它现在是好的，跑：'
  say '  · 现况     sudo sh /usr/local/sbin/s2-heal.sh --status'
  say '  · 只读巡检 sudo sh /usr/local/sbin/s2-heal.sh --audit'
  say '  · 库内解析 sudo sh /usr/local/sbin/s2-heal.sh --where'
  say ''
  say '确实要推倒重来（例如怀疑装坏了）：加 --force-migrate 再来一次 --apply'
  exit 11
}

# ------------------------------------------------------------------ 执行
do_apply() {
  local rc ts
  guard_migrated
  discover
  precheck

  if [ "$YES" != 1 ]; then
    say ''
    hr
    say "即将依次执行：摘旧甲 → 闸门A → 铺底 → 闸门B → 装自愈 mode=$MODE → 闸门C → 终验"
    say '过程中会动：/etc/systemd/system 的旧单元、cron/rc/udev/profile 里指向旧脚本的行（注释保留原文）、'
    say '/boot 的 dtb 与 fnEnv(fdtfile 一行)、/etc/systemd/system 新自愈单元。'
    printf '确认执行？输入 Y 继续，其他键取消 [Y/N]: '
    local a; IFS= read -r a || a=''
    case "$a" in y|Y|yes|YES) : ;; *) say '已取消，未改任何东西'; return 3 ;; esac
  fi

  ts="$(date +%Y%m%d-%H%M%S)"
  LOG="/var/log/s2-migrate-$ts.log"
  : > "$LOG" 2>/dev/null || { warn "写不了 $LOG，改用 /tmp"; LOG="/tmp/s2-migrate-$ts.log"; : > "$LOG"; }
  say ''
  ok "日志：$LOG"

  run_step '① 摘旧甲' bash "$CLEANUP" --apply --yes; rc=$?
  [ "$rc" = 0 ] || abort 20 '清理没跑干净'

  run_step "② 闸门 A：旧甲必须已净" bash "$CLEANUP" "$VCHK"; rc=$?
  [ "$rc" = 0 ] || abort 21 '入口面没清干净，不能带着旧甲装新包'

  run_step '③ 铺底：base --apply' bash "$BASE" --apply; rc=$?
  [ "$rc" = 0 ] || abort 30 'base 安装/修复失败'

  run_step '④ 闸门 B：base --status' bash "$BASE" --status; rc=$?
  [ "$rc" = 0 ] || abort 31 'base 落点与清单不一致'

  run_step "⑤ 装自愈：--mode=$MODE" bash "$HEAL" --mode="$MODE"; rc=$?
  [ "$rc" = 0 ] || abort 40 '自愈收敛失败'

  run_step '⑥ 闸门 C：自愈 --status' bash "$HEAL" --status; rc=$?
  [ "$rc" = 0 ] || abort 41 '自愈与库不一致'

  run_step '⑥b 闸门 C：自愈 --audit' bash "$HEAL" --audit; rc=$?
  [ "$rc" = 0 ] || abort 42 '巡检发现不一致'

  run_step "⑦ 终验：旧甲仍净（新族不算旧甲）" bash "$CLEANUP" "$VCHK"; rc=$?
  [ "$rc" = 0 ] || abort 50 '新族落完但仍有旧入口，需要人工看一眼'

  hr
  ok '全链通过：旧甲已摘净、base 已就位、自愈已收敛到 mode='"$MODE"
  say ''
  say '重启后自检（照这个顺序看，任何一条不对就回滚）：'
  say '  1) cat /proc/device-tree/model               # 应为 WOCYBER S2'
  say '  2) grep fdtfile /boot/fnEnv.txt              # 应为 rockchip/rk3568-wocyber-s2-r2.dtb'
  say '  3) sha256sum /boot/dtb/rockchip/rk3568-wocyber-s2-r2.dtb   # db5c54bd…'
  say '  4) systemctl status s2-heal-base.service --no-pager'
  say '  5) bash S2自愈-<ver>.run --audit'
  say "日志：$LOG"

  if [ "$NO_REBOOT" = 1 ]; then
    say ''
    warn '--no-reboot：不自动重启。dtb 属启动面，必须重启才算验收。'
    return 0
  fi
  say ''
  printf '现在重启验收？[Y/N]: '
  local b; IFS= read -r b || b=''
  case "$b" in
    y|Y|yes|YES) say '正在重启…'; sync; systemctl reboot 2>/dev/null || reboot ;;
    *) say '未重启。稍后手动：sudo reboot' ;;
  esac
  return 0
}

# ------------------------------------------------------------------ 回退
do_rollback() {
  local rc
  discover
  [ "$(id -u)" = 0 ] || { err '需要 root'; exit 10; }
  hr
  say '回退（尽力而为，按“后装的先撤”顺序）'
  if [ -f "$HEAL" ]; then
    say ''
    say '① 撤新自愈'
    if [ "$YES" = 1 ]; then bash "$HEAL" --revert; else bash "$HEAL" --revert; fi
    rc=$?; [ "$rc" = 0 ] && ok '自愈已撤' || warn "自愈 --revert 返回 $rc"
  else
    warn '找不到自愈包，跳过'
  fi
  if [ -f "$CLEANUP" ]; then
    say ''
    say '② 旧甲放回'
    bash "$CLEANUP" --rollback --yes; rc=$?
    [ "$rc" = 0 ] && ok '旧甲已按快照放回' || warn "清理 --rollback 返回 $rc"
  fi
  say ''
  warn 'base 不回退（基础包是基石，卸载等于回旧 r1 dtb）。回退后启动面仍是 r2 dtb，这是安全的。'
  say '回退完建议 reboot 一次，让旧 watcher / guard 重新按旧判据上岗。'
  return 0
}

# ------------------------------------------------------------------ 自检
do_check() {
  local miss=0 c
  say "==== S2 迁移总控 $VER · 自检 ===="
  if grep -q $'\r' "$SELF" 2>/dev/null; then err '文件含 CRLF'; miss=$((miss+1)); else ok '换行符 LF'; fi
  if bash -n "$SELF" 2>/tmp/.s2orc-syn.$$; then ok '语法通过（bash -n）'; else
    err '语法错误：'; sed 's/^/    /' /tmp/.s2orc-syn.$$; miss=$((miss+1)); fi
  rm -f /tmp/.s2orc-syn.$$
  for c in bash sha256sum sed grep awk cut sort df tee dirname; do
    if command -v "$c" >/dev/null 2>&1; then ok "命令 $c"; else err "缺命令 $c"; miss=$((miss+1)); fi
  done
  discover
  say ''
  if [ -n "$CLEANUP" ]; then ok "清理组件：$(basename "$CLEANUP")"; else err '清理组件未找到（--cleanup=路径）'; miss=$((miss+1)); fi
  if [ -n "$BASE" ];    then ok "base 组件：$(basename "$BASE")";    else err 'base 组件未找到（--base=路径）';    miss=$((miss+1)); fi
  if [ -n "$HEAL" ];    then ok "自愈组件：$(basename "$HEAL")";    else err '自愈组件未找到（--heal=路径）';    miss=$((miss+1)); fi

  # 组件包体自检（只读，不需要 root）
  [ -n "$CLEANUP" ] && { bash "$CLEANUP" --check >/dev/null 2>&1 && ok '清理脚本 --check 通过' || { err '清理脚本 --check 失败'; miss=$((miss+1)); }; }
  [ -n "$BASE" ]    && { bash "$BASE"    --check >/dev/null 2>&1 && ok 'base 包体完整'      || { err 'base --check 失败';    miss=$((miss+1)); }; }
  [ -n "$HEAL" ]    && { bash "$HEAL"    --check >/dev/null 2>&1 && ok '自愈包体完整'      || { err '自愈 --check 失败';    miss=$((miss+1)); }; }
  say ''
  [ "$miss" = 0 ] && { ok '自检通过'; return 0; }
  err "自检 $miss 处问题"; return 1
}

# ------------------------------------------------------------------ 交互
HAVE_TTY=0
if ( : < /dev/tty ) 2>/dev/null; then HAVE_TTY=1; fi
rdin() { if [ "$HAVE_TTY" = 1 ]; then IFS= read -r RDLINE </dev/tty; else IFS= read -r RDLINE; fi; }

menu() {
  cat <<EOF2
──────────────────────────────────────────────────────────────
 S2 迁移总控 $VER       mode=$MODE
 清理：$(basename "${CLEANUP:-未找到}")   base：$(basename "${BASE:-未找到}")   自愈：$(basename "${HEAL:-未找到}")
──────────────────────────────────────────────────────────────
EOF2
  # 缺件时把“放哪儿”说清楚，省得对着“未找到”猜
  [ -n "$CLEANUP" ] || say " ⚠ 清理缺件：把 S2旧补丁清理-*.sh 放到本脚本同目录（$SDIR），或 --cleanup=路径"
  [ -n "$BASE" ]    || say " ⚠ base 缺件：把 s2-base-pkg-*.run 放到本脚本同目录（$SDIR），或 --base=路径"
  [ -n "$HEAL" ]    || say " ⚠ 自愈缺件：把 S2自愈-*.run（或 .sh，2.0 及以上）放到本脚本同目录（$SDIR），或 --heal=路径"
  [ -z "$HEAL_BAD" ] || say " ⚠ 同目录里版本最高的是 $(basename "$HEAL_BAD")，属旧族 1.x，已忽略；本链只装 2.0 及以上"
  cat <<EOF2
   1) 现状        三件套各自判定，只读
   2) 计划        打印整条链，不做
   3) 执行        摘旧甲 → 闸门 → 铺底 → 闸门 → 装自愈 → 闸门 → 终验
   4) 回退        撤新自愈 + 旧甲按快照放回
   0) 退出

 失败即停；停在哪一步、怎么退，都会打出来。
EOF2
}

after_action() {
  printf '\n输入 m 返回菜单，0 结束：'
  if rdin; then case "${RDLINE:-}" in 0|q|Q) say '结束'; exit 0 ;; *) : ;; esac
  else say ''; say '（无交互输入，结束）'; exit 0; fi
}

interactive() {
  local ans
  discover
  while :; do
    say ''; menu
    printf '选择 [1/2/3/4/0]（m 重绘，0 结束）: '
    if ! rdin; then
      say ''; say '无可用交互输入。非交互用法：--plan / --status / --apply --yes / --rollback / --check'
      exit 0
    fi
    ans="${RDLINE:-}"
    case "$ans" in
      1) show_state; after_action ;;
      2) show_plan; after_action ;;
      3) do_apply; after_action ;;
      4) do_rollback; after_action ;;
      m|M|'') : ;;
      0|q|Q) say '结束'; exit 0 ;;
      *) warn "无效选择：$ans" ;;
    esac
  done
}

# ------------------------------------------------------------------ 入口
ARGS="$*"
ACTION=''
for a in "$@"; do
  case "$a" in
    --plan)      ACTION='plan' ;;
    --status)    ACTION='status' ;;
    --apply)     ACTION='apply' ;;
    --rollback)  ACTION='rollback' ;;
    --check)     ACTION='check' ;;
    --yes)       YES=1 ;;
    --force-migrate) FORCE=1 ;;
    --no-reboot) NO_REBOOT=1 ;;
    --mode=*)    MODE="${a#--mode=}" ;;
    --cleanup=*) CLEANUP="${a#--cleanup=}" ;;
    --base=*)    BASE="${a#--base=}" ;;
    --heal=*)    HEAL="${a#--heal=}" ;;
    -h|--help)   sed -n '3,40p' "$0"; exit 0 ;;
    *)           err "未知参数：$a"; exit 2 ;;
  esac
done

case "${MODE,,}" in
  a|b|c) MODE="${MODE,,}" ;;
  *) err "mode 只能是 a / b / c（收到：$MODE）"; exit 2 ;;
esac

case "$ACTION" in
  plan)     discover; show_plan ;;
  status)   show_state ;;
  apply)    do_apply; exit $? ;;
  rollback) do_rollback ;;
  check)    do_check; exit $? ;;
  '')       interactive ;;
esac
exit 0