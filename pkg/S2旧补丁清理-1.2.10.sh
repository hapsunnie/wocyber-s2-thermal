#!/usr/bin/env bash
#S2PKG:type=cleanup ver=1.2.10 root=1 form=single-sh
# =============================================================================
# S2 旧补丁清理 1.2.8 —— 把 1.1.17 r10..r14 / 1.0.x 自愈旧族的“甲”彻底摘掉
#
# 只干一件事：让旧族再也拉不起来。装什么、换什么由 base / 自愈 2.0.x 负责。
#
# 覆盖范围（按落点反推，不信版本号）：
#   1.0.0 / 1.0.1    fix-fnenv.service                     无 conf、无 dtb.ref，判据写在脚本里
#   1.0.2            + /var/lib/s2-dtb-guard/dtb.ref       开机自修 + 回填源
#   1.0.3 / 1.0.4    + s2-boot-watch.path/.service         运行期实时监测
#   1.0.5            同 1.0.4，但装的是 r2 dtb（db5c54bd）
#   1.0.6 / 2.0.0    s2-heal-base.service + s2-heal.sh     新族：本脚本不碰，只摘同机的旧件
#   1.1.17-r10..r12  fix-fnenv + s2-dtb-guard.{service,path} + claim / drop-in
#   1.1.17-r13/r14   上列再加 s2-boot-watch.*（r14 装完即 start）
#
# 清理的“甲”（八类入口，缺一类就不算干净）：
#   1) 单元本体      fix-fnenv / s2-boot-watch.* / s2-dtb-guard.* + 早期代残留
#   2) 其它单元      名字不认识、但内容里调用了旧脚本的 .service/.timer/.path/.socket
#   3) 软链          *.wants/*、/etc/rc*.d/* 指向旧单元或旧脚本的
#   4) cron          /etc/crontab、/etc/cron.d/*、crontab 用户表、cron.{hourly,daily,weekly,monthly}
#   5) rc.local      /etc/rc.local、/etc/rc.d/rc.local
#   6) udev 规则     /etc/udev/rules.d/*.rules
#   7) 登录钩子      /etc/profile.d/*.sh、/etc/bash.bashrc、/root/.bashrc、/root/.profile
#   8) at 作业 / 进程 /var/spool/cron/atjobs/*、正在跑的旧脚本进程
#   另：守卫 claim /etc/s2-dtb-takeover 与它写的 50-s2-dtb-guard.conf drop-in
#
# 做法：
#   · 单元、软链、at 作业 → 摘掉（单元 mv 进隔离区，软链记录后删除）
#   · 配置文件里的活引用 → 原地注释成 “#S2CLEANUP-DISABLED# 原行”，不留可执行入口
#   · 脚本本体一个字节都不动：/usr/local/sbin/*.sh、conf、dtb.ref、/boot 全部保留
#   · 所有改动先进快照 /var/lib/s2-migrate/<时间戳>/，--rollback 可原样还原（含注释前的原文）
#
# 1.2.4：安装窗口标记带身份。落标记时写本进程 pid（与 base 1.0.4 同构），收尾只删自己的，
#        与 base 安装撞车时不会互相覆盖/误删；被 kill -9 留下的残标，自愈 2.0.2 的引擎
#        一次 kill -0 就能判死并清掉，不用再等 mtime 老化 600 秒。
# 1.2.5：只改文案。“新架构”三行在“在/无”后面补一句中文说明，让人不用查文档就知道
#        这三样东西各是干什么的。判定与动作逻辑一行未动。
# 1.2.6：“判据与实物”里不再把 /boot/dtb/rockchip 下几十个 dtb 全列出来，只列名字带
#        wocyber / witxiaohui 的那几个（本机真正的 dtb）。
# 1.2.7：库里没有命中的 dtb，就直说“需要先装 base”，不再分空库/只剩官方两种说法。
# 1.2.8：删掉命中时那句“另有 N 个，省略”——库里的来源写不准（fnOS 自带、第三方都有），
#        这句话在命中的情况下也没有信息量。
# 1.2.10：屏显提示里的自愈版本号改成 <ver>，不再写死，避免换代后失真。
# 1.2.9：把“裸态”这个词从本脚本里彻底拿掉。裸态按约定只指“无任何自愈”，而这套判据
#        查的只是“旧甲（旧族单元 + 旧族入口）清没清干净”，新族 2.x 在位时照样返回 0。
#        于是菜单 5 改为“旧甲复核”，参数改名为 --verify-old-clean，--verify-bare 保留
#        作隐藏别名（老调用不会断）。判定条件与动作逻辑一行未动。
#
# 用法：
#   sudo bash S2旧补丁清理-1.2.10.sh                  # 数字菜单（脚本窗口用这个）
#   sudo bash S2旧补丁清理-1.2.10.sh --status         # 只读现状（含入口面）
#   sudo bash S2旧补丁清理-1.2.10.sh --dry-run        # 预演，不改任何东西
#   sudo bash S2旧补丁清理-1.2.10.sh --apply --yes    # 执行清理
#   sudo bash S2旧补丁清理-1.2.10.sh --rollback [目录] # 放回最近一次
#   bash S2旧补丁清理-1.2.10.sh --verify-old-clean    # 只复核旧甲：旧族单元 0、入口 0 返回 0，否则返回 2
#                                                   # （旧名 --verify-bare 仍可用，仅作兼容别名）
#   bash S2旧补丁清理-1.2.10.sh --check               # 只校验脚本自身
# =============================================================================
set -u

VER='1.2.10'
R="${S2_ROOT:-}"                                  # 沙箱根；真机为空
SELF="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"
MIGBASE="$R/var/lib/s2-migrate"
UNITDIR="$R/etc/systemd/system"
CLAIM="$R/etc/s2-dtb-takeover"
GUARD="$R/usr/local/sbin/s2-dtb-guard.sh"
CONF="$R/etc/s2-dtb-guard.conf"
STATE="$R/var/lib/s2-dtb-guard"
FNENV="$R/boot/fnEnv.txt"
MARKER="$R/run/s2-heal-installing"

PRIMARY_UNITS='fix-fnenv.service s2-boot-watch.service s2-boot-watch.path s2-dtb-guard.service s2-dtb-guard.path s2-dtb-guard-realize.service'
EXTRA_UNITS='s2-guard.service s2-guard.timer selfheal.service selfheal-hourly.service selfheal-hourly.timer s2-fix-on-shutdown.service dtb-check.service'
PATH_UNITS='s2-dtb-guard.path s2-boot-watch.path'

# 旧族的名字特征：出现在配置文件里就当活引用处理
OLDRE='fix-fnenv|s2-boot-watch|s2-dtb-guard|s2-guard|selfheal|s2-fix-on-shutdown|dtb-check'
# 进程只认绝对路径，避免把用户的 grep / vim 误杀
PROCRE='/usr/local/sbin/(fix-fnenv|s2-boot-watch|s2-dtb-guard|s2-guard|selfheal|s2-fix-on-shutdown|dtb-check)'

DRY=0
MARKER_SET=0
D=''
VEC_BAD=0
CRON_TOUCH=0
UDEV_TOUCH=0
TAB="$(printf '\t')"

# ------------------------------------------------------------------ 受保护落点
# base / 新自愈的落点一律不碰：这些文件的注释里可能写着 fix-fnenv 之类的旧名，
# 但它们是新架构的资产（scsi-rescan.service 就是这样被误收过一次）。
PROTECT=''
load_protect() {
  local m="$R/var/lib/s2-ref/active/manifest.json" p
  PROTECT='/etc/systemd/system/scsi-rescan.service
scsi-rescan.service
/etc/modules-load.d/s2-rtc-first.conf
/boot/board.json
/boot/dtb'
  [ -f "$m" ] || return 0
  for p in $(grep -o '"/[^"]*"' "$m" 2>/dev/null | tr -d '"' | sort -u); do
    case "$PROTECT" in
      *"
$p"*) ;;
      *) PROTECT="$PROTECT
$p" ;;
    esac
  done
  return 0
}

is_protected() {                                  # $1=绝对路径或单元名
  local x="${1:-}" base
  [ -n "$x" ] || return 1
  [ -n "$PROTECT" ] || return 1
  base="${x#$R}"
  printf '%s\n' "$PROTECT" | grep -Fxq -- "$base" && return 0
  printf '%s\n' "$PROTECT" | grep -Fxq -- "$(basename "$base")" && return 0
  return 1
}

say()  { printf '%s\n' "$*"; }
ok()   { printf '✅ %s\n' "$*"; }
warn() { printf '⚠  %s\n' "$*"; }
err()  { printf '❌ %s\n' "$*" >&2; }
hr()   { say '------------------------------------------------------------'; }
sha_of(){ [ -f "$1" ] && sha256sum "$1" 2>/dev/null | awk '{print $1}'; }

need_root() {
  [ "$(id -u)" = 0 ] || { err "需要 root：sudo bash $SELF"; exit 1; }
}

sysq() {
  if [ "$DRY" = 1 ]; then printf '      [dry] systemctl %s\n' "$*" >&2; return 0; fi
  systemctl "$@"
}

u_known()  { systemctl list-unit-files --no-legend "$1" 2>/dev/null | grep -q "^$1"; }
u_file()   { [ -f "$UNITDIR/$1" ] || [ -f "$R/usr/lib/systemd/system/$1" ] || [ -f "$R/lib/systemd/system/$1" ]; }
u_exists() { u_known "$1" || u_file "$1"; }
u_enabled(){ systemctl is-enabled "$1" >/dev/null 2>&1; }
u_active() { systemctl is-active "$1" >/dev/null 2>&1; }
st_en() { local s; s="$(systemctl is-enabled "$1" 2>/dev/null | head -n1 || true)"; printf '%s' "${s:-unknown}"; }
st_ac() { local s; s="$(systemctl is-active  "$1" 2>/dev/null | head -n1 || true)"; printf '%s' "${s:-unknown}"; }

cleanup_marker() {
  # 只删自己落的那个：首行 pid 必须还是本进程，别把 base 安装器的窗口删掉
  if [ "$MARKER_SET" = 1 ] && [ -f "$MARKER" ] \
     && [ "$(head -n 1 "$MARKER" 2>/dev/null)" = "$$" ]; then
    rm -f "$MARKER" 2>/dev/null && MARKER_SET=0
  fi
  return 0
}
trap cleanup_marker EXIT

# 已有标记、且首行那个 pid 还活着、又不是自己 → 说明别人（base 安装器）正在装
marker_owner_alive() {
  local p
  [ -f "$MARKER" ] || return 1
  p="$(head -n 1 "$MARKER" 2>/dev/null | tr -cd '0-9')"
  [ -n "$p" ] || return 1
  [ "$p" = "$$" ] && return 1
  kill -0 "$p" 2>/dev/null && return 0
  return 1
}

collect_units() {
  local u
  for u in $PRIMARY_UNITS $EXTRA_UNITS; do
    u_exists "$u" && printf '%s\n' "$u"
  done
  return 0
}

detect_new() {
  local n=0
  [ -f "$R/var/lib/s2-ref/active/manifest.json" ] && n=$((n+1))
  [ -f "$R/usr/local/sbin/s2-heal.sh" ] && n=$((n+1))
  u_file s2-heal-base.service && n=$((n+1))
  printf '%s' "$n"
}

gen_of() {
  local fix=0 watch=0 guard=0 ref=0 cur sha
  u_file fix-fnenv.service && fix=1
  u_file s2-boot-watch.path && watch=1
  u_file s2-dtb-guard.path && guard=1
  [ -f "$STATE/dtb.ref" ] && ref=1
  [ -f "$UNITDIR/s2-heal-base.service" ] && { printf '1.0.6 / 2.0.0（新族）'; return 0; }
  [ "$guard" = 1 ] && { printf '1.1.17-r12/r13/r14（含守卫）'; return 0; }
  [ "$fix" = 0 ] && { printf '无旧自愈'; return 0; }
  cur="$(grep -m1 '^fdtfile=' "$FNENV" 2>/dev/null | cut -d= -f2-)"
  sha="$(sha_of "$R/boot/dtb/$cur")"
  if [ "$watch" = 1 ]; then
    case "$sha" in
      db5c54bdd74c5ab02ff39d886b537846a91f3fe2241d4e7302e678f83e40a785) printf '1.0.5（r2 dtb + 实时监测）' ;;
      *) printf '1.0.3 / 1.0.4（实时监测，无守卫）' ;;
    esac
    return 0
  fi
  [ "$ref" = 1 ] && { printf '1.0.2（开机自修 + dtb.ref）'; return 0; }
  printf '1.0.0 / 1.0.1（仅开机自修，判据写死在脚本里）'
}

# ------------------------------------------------------------ 入口面扫描
vec_files() {
  local f
  for f in "$R/etc/crontab" \
           "$R"/etc/cron.d/* "$R"/var/spool/cron/crontabs/* "$R"/var/spool/cron/* \
           "$R"/etc/cron.hourly/* "$R"/etc/cron.daily/* "$R"/etc/cron.weekly/* "$R"/etc/cron.monthly/* \
           "$R/etc/rc.local" "$R/etc/rc.d/rc.local" \
           "$R"/etc/profile.d/*.sh "$R/etc/bash.bashrc" "$R/root/.bashrc" "$R/root/.profile" \
           "$R"/etc/udev/rules.d/*.rules "$R"/lib/udev/rules.d/*.rules "$R"/usr/lib/udev/rules.d/*.rules; do
    [ -f "$f" ] && printf '%s\n' "$f"
  done
  return 0
}

vec_scan() {                                  # 对外：再过滤掉新架构受保护落点
  local k fp no t
  vec_scan_raw | while IFS="$TAB" read -r k fp no t; do
    case "$k" in
      LINE|LINK|UNITREF|ATJOB)
        if is_protected "$fp" || is_protected "$t"; then continue; fi ;;
    esac
    printf '%s\t%s\t%s\t%s\n' "$k" "$fp" "$no" "$t"
  done
}

vec_scan_raw() {                              # 输出：KIND<TAB>路径<TAB>行号<TAB>内容
  local f t pid args first rest second hit
  # 1) 配置文件里的活引用（注释行不算）
  vec_files | while IFS= read -r f; do
    awk -v re="$OLDRE" -v p="$f" '
      $0 ~ re && $0 !~ /^[[:space:]]*#/ && $0 !~ /S2CLEANUP-DISABLED/ {
        printf "LINE\t%s\t%d\t%s\n", p, NR, $0
      }' "$f" 2>/dev/null
  done
  # 2) 指向旧单元的软链（wants / rc*.d）
  for f in "$R"/etc/systemd/system/*.wants/* "$R"/etc/rc0.d/* "$R"/etc/rc1.d/* \
           "$R"/etc/rc2.d/* "$R"/etc/rc3.d/* "$R"/etc/rc4.d/* "$R"/etc/rc5.d/* \
           "$R"/etc/rc6.d/* "$R"/etc/rcS.d/*; do
    [ -L "$f" ] || continue
    t="$(readlink "$f" 2>/dev/null || true)"
    case "$t" in
      *fix-fnenv*|*s2-boot-watch*|*s2-dtb-guard*|*s2-guard*|*selfheal*|*dtb-check*)
        printf 'LINK\t%s\t0\t%s\n' "$f" "$t" ;;
    esac
  done
  # 3) 名字不认识、但内容引用旧脚本的单元
  for f in "$R"/etc/systemd/system/*.service "$R"/etc/systemd/system/*.timer \
           "$R"/etc/systemd/system/*.path "$R"/etc/systemd/system/*.socket; do
    [ -f "$f" ] || continue
    t="$(basename "$f")"
    case " $PRIMARY_UNITS $EXTRA_UNITS " in *" $t "*) continue ;; esac
    case "$t" in s2-heal-*) continue ;; esac
    is_protected "$t" && continue
    # 只看“真在跑”的行：整行注释里有旧名不算（base 的 scsi-rescan.service 注释就写着 fix-fnenv）
    sed -e 's/^[[:space:]]*[#;].*$//' -e 's/[[:space:]][#;].*$//' "$f" 2>/dev/null \
      | grep -qE "$OLDRE" && printf 'UNITREF\t%s\t0\t%s\n' "$f" "$t"
  done
  # 4) at 作业
  for f in "$R"/var/spool/cron/atjobs/*; do
    [ -f "$f" ] || continue
    grep -qaE "$OLDRE" "$f" 2>/dev/null && printf 'ATJOB\t%s\t0\t%s\n' "$f" "$(basename "$f")"
  done
  # 5) 正在跑的旧脚本进程
  #    只认“真的在执行”：命令行第一个词就是旧脚本，或 sh/bash + 旧脚本。
  #    否则 tail/less/vim/grep 里出现这个路径就会被误杀——这台机器上可能正有人在看日志。
  if command -v ps >/dev/null 2>&1; then
    ps -eo pid=,args= 2>/dev/null | while read -r pid args; do
      [ -n "${pid:-}" ] || continue
      if [ "$pid" = "$$" ]; then continue; fi
      if [ -n "${PPID:-}" ] && [ "$pid" = "$PPID" ]; then continue; fi
      case "$args" in *"${SELF##*/}"*) continue ;; esac
      first="${args%% *}"
      [ "$first" = "$args" ] && rest='' || rest="${args#"$first" }"
      second="${rest%% *}"
      hit=0
      if is_old_target "$first"; then
        hit=1
      else
        case "$first" in
          /bin/sh|/bin/bash|/bin/dash|/bin/ash|/usr/bin/sh|/usr/bin/bash|sh|bash)
            is_old_target "$second" && hit=1 ;;
          */env) is_old_target "$second" && hit=1 ;;
        esac
      fi
      [ "$hit" = 1 ] && printf 'PROC\t%s\t0\t%s\n' "$pid" "$args"
    done
  fi
  return 0
}

# 命令行里的第一个/第二个词是否就是旧脚本本体（带不带路径都认，但必须是脚本名开头）
is_old_target() {
  case "${1:-}" in
    /usr/local/sbin/fix-fnenv.sh|/usr/local/sbin/s2-boot-watch.sh|/usr/local/sbin/s2-dtb-guard.sh|\
    /usr/local/sbin/s2-guard.sh|/usr/local/sbin/selfheal*|/usr/local/sbin/s2-fix-on-shutdown*|\
    /usr/local/sbin/dtb-check*) return 0 ;;
    fix-fnenv.sh|s2-boot-watch.sh|s2-dtb-guard.sh|s2-guard.sh|selfheal*|s2-fix-on-shutdown*|dtb-check*) return 0 ;;
  esac
  return 1
}

vec_count() { vec_scan | wc -l | tr -d ' '; }

snap_file() {                                 # 原件进快照，回滚用
  local f="$1" t
  t="$D/files${f#$R}"
  mkdir -p "$(dirname "$t")" 2>/dev/null
  cp -a "$f" "$t" 2>/dev/null
}

vec_apply() {
  local kind f no txt
  VEC_BAD=0
  while IFS="$TAB" read -r kind f no txt; do
    [ -n "${kind:-}" ] || continue
    case "$kind" in
      LINE)
        case "$f" in
          "$R"/lib/*|"$R"/usr/lib/*|"$R"/usr/share/*)
            warn "厂商文件不改：${f#$R}（在 /lib 或 /usr，升级会覆盖，改它没意义）——请卸掉对应包，或自己加 mask"
            VEC_BAD=$((VEC_BAD+1)); continue ;;
        esac
        if [ "$DRY" = 1 ]; then say "      [dry] 注释 ${f#$R}:$no"; continue; fi
        snap_file "$f"
        if sed -i "${no}s|^|#S2CLEANUP-DISABLED# |" "$f" 2>/dev/null; then
          ok "已注释 ${f#$R}:$no"
          printf 'F\t%s\n' "${f#$R}" >> "$D/state.env"
          case "$f" in
            *udev*) UDEV_TOUCH=1 ;;
            */etc/crontab|*/cron.*|*/cron/*|*/crontabs/*) CRON_TOUCH=1 ;;
          esac
        else
          err "注释失败 ${f#$R}:$no"; VEC_BAD=$((VEC_BAD+1))
        fi ;;
      LINK)
        if [ "$DRY" = 1 ]; then say "      [dry] 摘软链 ${f#$R} → $txt"; continue; fi
        printf 'L\t%s\t%s\n' "${f#$R}" "$txt" >> "$D/state.env"
        if rm -f "$f" 2>/dev/null; then ok "已摘软链 ${f#$R}"
        else err "软链摘不掉 ${f#$R}"; VEC_BAD=$((VEC_BAD+1)); fi ;;
      UNITREF)
        if [ "$DRY" = 1 ]; then say "      [dry] 停/禁/挪 $txt（内容引用旧脚本）"; continue; fi
        printf 'U\t%s\t%s\t%s\n' "$txt" "$(st_en "$txt")" "$(st_ac "$txt")" >> "$D/state.env"
        systemctl stop "$txt" >/dev/null 2>&1
        systemctl disable "$txt" >/dev/null 2>&1
        if mv -f "$f" "$D/units/" 2>/dev/null; then ok "已挪出 $txt（内容引用旧脚本）"
        else err "挪出失败 $txt"; VEC_BAD=$((VEC_BAD+1)); fi ;;
      ATJOB)
        if [ "$DRY" = 1 ]; then say "      [dry] atrm $txt"; continue; fi
        snap_file "$f"
        if command -v atrm >/dev/null 2>&1 && atrm "$txt" 2>/dev/null && [ ! -f "$f" ]; then
          ok "已删 at 作业 $txt"
        elif rm -f "$f" 2>/dev/null; then
          ok "已清 at 作业文件 $txt（atrm 不可用，直接清 spool）"
        else
          err "at 作业删不掉 $txt"; VEC_BAD=$((VEC_BAD+1))
        fi ;;
      PROC)
        if [ "$DRY" = 1 ]; then say "      [dry] kill $f  $txt"; continue; fi
        say "· 旧脚本进程在跑：PID $f  $txt"
        kill -TERM "$f" 2>/dev/null; sleep 1
        kill -0 "$f" 2>/dev/null && { kill -KILL "$f" 2>/dev/null; sleep 1; }
        if kill -0 "$f" 2>/dev/null; then err "杀不掉 PID $f"; VEC_BAD=$((VEC_BAD+1))
        else ok "已终止 PID $f"; fi ;;
    esac
  done < <(vec_scan)
  return 0
}

vec_reload() {
  [ "$DRY" = 1 ] && return 0
  if [ "$CRON_TOUCH" = 1 ]; then
    systemctl try-restart cron  >/dev/null 2>&1 || \
    systemctl try-restart crond >/dev/null 2>&1 || true
    say '· 已重载 cron'
  fi
  if [ "$UDEV_TOUCH" = 1 ] && command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules >/dev/null 2>&1 && say '· 已重载 udev 规则'
  fi
  return 0
}

# ------------------------------------------------------------ 现状
show_status() {
  local u cur want pin n_new f s=0 fsz=0 kind fp no txt nu nv nself=0
  say "==== S2 旧补丁清理 $VER · 现状（只读） ===="
  say "识别档位：$(gen_of)"
  say ''
  say '旧族单元：'
  if [ -z "$(collect_units)" ]; then
    say '  （无：本机没有旧补丁单元）'
  else
    for u in $(collect_units); do
      printf '  %-30s enabled=%-10s active=%s\n' "$u" "$(st_en "$u")" "$(st_ac "$u")"
    done
  fi

  say ''
  say '守卫痕迹：'
  printf '  %-42s %s\n' 'claim /etc/s2-dtb-takeover' "$([ -e "$CLAIM" ] && echo 在 || echo 无)"
  for f in "$UNITDIR"/*.d/50-s2-dtb-guard.conf; do
    [ -f "$f" ] && s=$((s+1))
  done
  printf '  %-42s %s 个\n' 'drop-in 50-s2-dtb-guard.conf' "$s"

  say ''
  say '判据与实物：'
  pin="$(grep -m1 '^PIN_FDTFILE=' "$CONF" 2>/dev/null | cut -d= -f2-)"
  want="$(grep -m1 '^DTB_SHA256=' "$CONF" 2>/dev/null | cut -d= -f2-)"
  cur="$(grep -m1 '^fdtfile=' "$FNENV" 2>/dev/null | cut -d= -f2-)"
  printf '  %-16s %s\n' 'conf PIN'      "${pin:-（无 conf）}"
  printf '  %-16s %s\n' 'conf DTB_SHA'  "${want:-（未写）}"
  printf '  %-16s %s\n' 'fnEnv fdtfile' "${cur:-（无 fnEnv）}"
  for f in "$R"/boot/dtb/rockchip/*.dtb; do
    [ -f "$f" ] || continue
    case "$(basename "$f")" in
      *wocyber*|*witxiaohui*) nself=$((nself+1)) ;;
      *) continue ;;
    esac
    printf '  %-48s %7s B  %s…\n' "${f#$R}" "$(wc -c <"$f" | tr -d ' ')" "$(sha_of "$f" | cut -c1-12)"
  done
  if [ "$nself" = 0 ]; then
    say "       ⚠ 库里没有 wocyber / witxiaohui 命名的 dtb —— 这台的定制 dtb 还没装，需要先装 base"
  fi

  say ''
  say '入口面（除单元外还能拉起旧自愈的地方）：'
  say "  （新架构受保护落点 $(printf '%s\n' "$PROTECT" | grep -c .) 项：base/自愈 的落点即便注释里出现旧名也不算入口）"
  nv="$(vec_count)"
  if [ "$nv" = 0 ]; then
    say '  （无：cron / rc.local / rc*.d / udev / profile.d / at / 进程 都没命中）'
  else
    vec_scan | while IFS="$TAB" read -r kind fp no txt; do
      case "$kind" in
        LINE)    printf '  · 文本引用  %s:%s  %s\n' "${fp#$R}" "$no" "$txt" ;;
        LINK)    printf '  · 软链      %s → %s\n' "${fp#$R}" "$txt" ;;
        UNITREF) printf '  · 其它单元  %s（内容引用旧脚本）\n' "$txt" ;;
        ATJOB)   printf '  · at 作业   %s\n' "$txt" ;;
        PROC)    printf '  · 在跑进程  PID %s  %s\n' "$fp" "$txt" ;;
      esac
    done
  fi

  n_new="$(detect_new)"
  say ''
  say '新架构：'
  printf '  %-30s %-4s %s\n' '/var/lib/s2-ref/active' "$([ -f "$R/var/lib/s2-ref/active/manifest.json" ] && echo 在 || echo 无)" \
    '自愈的“该是什么样”清单目录（manifest.json 里写着每个文件的指纹）'
  printf '  %-30s %-4s %s\n' 's2-heal.sh' "$([ -f "$R/usr/local/sbin/s2-heal.sh" ] && echo 在 || echo 无)" \
    '自愈引擎本体，s2-heal-* 各单元最后都调它干活'
  printf '  %-30s %-4s %s\n' 's2-heal-base.service' "$([ -f "$UNITDIR/s2-heal-base.service" ] && echo 在 || echo 无)" \
    '自愈主单元，开机（A/B/C）与关机（B/C）各跑一次'

  say ''
  hr
  local g n_units
  g="$(gen_of)"
  n_units="$(collect_units | wc -l | tr -d ' ')"
  if [ "$n_units" = 0 ] && [ "$nv" = 0 ]; then
    if [ "$n_new" != 0 ]; then
      say '结论：旧甲已撤，新架构在位，入口面干净。无需再清理。'
    else
      say '结论：无旧补丁、无入口，也没装新族：干净旧系统。'
    fi
  elif [ "$n_units" = 0 ]; then
    say "结论：单元已撤，但入口面还有 $nv 处（见上）——跑一次 --apply 一起摘掉。"
  else
    case "$g" in
      1.0.6*)
        say "结论：新族在位：$g，但机上还挂着旧甲 —— 本脚本只摘旧件，不动 s2-heal-*。" ;;
      1.1.17*)
        if [ -z "$pin" ]; then
          say "结论：守卫在岗：$g，但 conf 已丢 —— 判据只剩 dtb.ref，行为不可预期，尽快清理。"
        elif [ -n "$cur" ] && [ "$cur" != "$pin" ]; then
          say "结论：混合态——fdtfile=$cur 已不是旧判据 $pin，旧甲正在看守；一旦被拉起就改回旧值。立即清理。"
        else
          say "结论：旧甲在岗：$g。要换新 dtb / 新自愈，必须先清理。"
        fi ;;
      1.0.0*|1.0.1*)
        say "结论：旧甲在岗：$g。无 conf、无 dtb.ref 属正常，先清理再换。" ;;
      1.0.2*|1.0.3*|1.0.4*)
        say "结论：旧甲在岗：$g。要换新 dtb / 新自愈，先清理。" ;;
      1.0.5*)
        say "结论：旧甲在岗：$g。启动面已是 r2，只剩监测在跑；清理后只需补 base / 自愈。" ;;
      *)
        say "结论：旧甲在岗：$g。要换新 dtb / 新自愈，必须先清理。" ;;
    esac
  fi
  return 0
}

# ------------------------------------------------------------ 快照
do_backup() {
  local ts u en ac
  ts="$(date +%Y%m%d-%H%M%S)"
  D="$MIGBASE/$ts"
  mkdir -p "$D/units" "$D/dropins" "$D/conf" "$D/files" || { err "无法创建隔离目录 $D"; return 1; }
  : > "$D/state.env" || return 1
  for u in $(collect_units); do
    printf 'U\t%s\t%s\t%s\n' "$u" "$(st_en "$u")" "$(st_ac "$u")" >> "$D/state.env"
  done
  [ -f "$CONF" ] && cp -a "$CONF" "$D/conf/" 2>/dev/null
  [ -f "$R/etc/modules-load.d/drivetemp.conf" ] && cp -a "$R/etc/modules-load.d/drivetemp.conf" "$D/conf/" 2>/dev/null
  {
    say "S2 旧补丁清理 $VER"
    say "时间：$(date '+%Y-%m-%d %H:%M:%S')"
    say "主机：$(uname -n 2>/dev/null)"
    say "入口面命中：$(vec_count) 处"
    say ""
    say "回滚：sudo bash S2旧补丁清理-$VER.sh --rollback $D"
  } > "$D/README.txt"
  ln -sfn "$D" "$MIGBASE/latest" 2>/dev/null || true
  ok "快照已落 ${D#$R}"
  return 0
}

# ------------------------------------------------------------ 清理
do_apply() {
  local units n=0 u en ac bad=0 gen0 nvec
  need_root
  units="$(collect_units)"
  nvec="$(vec_count)"
  gen0="$(gen_of)"
  say "==== S2 旧补丁清理 $VER ===="
  if [ -z "$units" ] && [ "$nvec" = 0 ]; then
    ok '本机没有旧补丁单元，入口面也干净，无需清理'
    [ "$(detect_new)" != 0 ] && say '   （新架构在位，保持现状即可）'
    return 0
  fi
  if [ -n "$units" ]; then
    say "将清理 $(printf '%s\n' "$units" | wc -l | tr -d ' ') 个单元："
    printf '%s\n' "$units" | sed 's/^/   /'
  fi
  if [ "$nvec" != 0 ]; then
    say "入口面命中 $nvec 处："
    vec_scan | while IFS="$TAB" read -r _ f no t; do
      case "$_" in
        LINE)    say "   · 文本引用  ${f#$R}:$no" ;;
        LINK)    say "   · 软链      ${f#$R} → $t" ;;
        UNITREF) say "   · 其它单元  $t" ;;
        ATJOB)   say "   · at 作业   $t" ;;
        PROC)    say "   · 在跑进程  PID $f" ;;
      esac
    done
  fi
  say ''
  say '不动：/usr/local/sbin/*.sh、/etc/s2-dtb-guard.conf、/var/lib/s2-dtb-guard/、'
  say '      drivetemp.conf、/boot 全部、scsi-rescan.service'

  # 0) 真执行前先看有没有人正在装 base：有就退出，连快照都不做
  #    （dry-run 不改东西，允许照常预演）
  if [ "$DRY" = 0 ] && marker_owner_alive; then
    err "安装窗口 $(head -n 1 "$MARKER" 2>/dev/null) 仍存活（base 安装器在跑？），拒绝同时执行；等它结束再来"
    return 1
  fi

  if [ "$DRY" = 1 ]; then
    say ''
    say '[预演模式] 只打印动作，不落任何改动、不建快照'
  else
    say ''
    printf '确认执行？[Y/N]: '
    if ! rdin; then err '无交互输入，放弃（非交互请加 --yes）'; return 1; fi
    case "${RDLINE:-}" in
      y|Y|yes|YES) say '' ;;
      *) say '已取消，未改任何东西'; return 1 ;;
    esac
    do_backup || { err '快照失败，拒绝继续（宁可不做，不可无快照地做）'; return 1; }
  fi

  # 1) 落标记：守卫在窗口内退让
  if [ "$DRY" = 1 ]; then
    say "      [dry] 写 pid 到 ${MARKER#$R}"
  else
    mkdir -p "${MARKER%/*}" 2>/dev/null
    printf '%s\n' "$$" > "$MARKER" && MARKER_SET=1 \
      && say "· 已落 ${MARKER#$R}（守卫/自愈窗口内退让，pid $$）"
  fi

  # 2) 先停 .path：断掉“变了几秒后自动触发”的那条腿
  for u in $PATH_UNITS; do
    u_exists "$u" || continue
    if [ "$DRY" = 1 ]; then sysq stop "$u"; else systemctl stop "$u" >/dev/null 2>&1; fi
    if [ "$DRY" = 1 ]; then :
    elif u_active "$u"; then err "停不下来：$u"; bad=$((bad+1))
    else ok "已停 $u"; fi
  done

  # 3) 再停服务本体
  for u in $units; do
    case " $PATH_UNITS " in *" $u "*) continue ;; esac
    if [ "$DRY" = 1 ]; then sysq stop "$u"; else systemctl stop "$u" >/dev/null 2>&1; fi
    if [ "$DRY" = 1 ]; then :
    elif u_active "$u"; then err "停不下来：$u"; bad=$((bad+1))
    else ok "已停 $u"; fi
  done

  # 4) 守卫自清：claim + 自己写的 drop-in
  if [ -f "$GUARD" ]; then
    if [ "$DRY" = 1 ]; then
      say "      [dry] bash ${GUARD#$R} --release"
    else
      say '· 执行守卫 --release'
      if command -v timeout >/dev/null 2>&1; then
        timeout 60 bash "$GUARD" --release 2>&1 | sed 's/^/    /'
      else
        bash "$GUARD" --release 2>&1 | sed 's/^/    /'
      fi
    fi
  else
    warn "守卫脚本不在（${GUARD#$R}），跳过 --release；claim / drop-in 由本脚本直接收走"
  fi

  # 5) 禁自启
  for u in $units; do
    if [ "$DRY" = 1 ]; then sysq disable "$u"; else systemctl disable "$u" >/dev/null 2>&1; fi
    if [ "$DRY" = 1 ]; then :
    elif u_enabled "$u"; then err "仍 enabled：$u"; bad=$((bad+1))
    else ok "已禁 $u"; fi
  done

  # 6) 单元文件挪隔离区（不删）
  for u in $units; do
    [ -f "$UNITDIR/$u" ] || continue
    if [ "$DRY" = 1 ]; then
      say "      [dry] mv ${UNITDIR#$R}/$u → 隔离区/units/"
      continue
    fi
    if mv -f "$UNITDIR/$u" "$D/units/"; then ok "已挪出 $u"; n=$((n+1))
    else err "挪出失败：$u"; bad=$((bad+1)); fi
  done

  # 7) claim 与 drop-in
  if [ -e "$CLAIM" ]; then
    if [ "$DRY" = 1 ]; then
      say "      [dry] mv ${CLAIM#$R} → 隔离区/claim"
    elif mv -f "$CLAIM" "$D/claim"; then ok '已收走 claim /etc/s2-dtb-takeover'
    else err 'claim 收走失败'; bad=$((bad+1)); fi
  fi
  for u in led-set.service pwm-fancontrol.service; do
    for f in "$UNITDIR/$u.d/50-s2-dtb-guard.conf"; do
      [ -f "$f" ] || continue
      if [ "$DRY" = 1 ]; then
        say "      [dry] mv ${f#$R} → 隔离区/dropins/$u.d/"
        continue
      fi
      mkdir -p "$D/dropins/$u.d" 2>/dev/null
      if mv -f "$f" "$D/dropins/$u.d/"; then ok "已挪出 drop-in ${f#$R}"
      else err "drop-in 挪出失败：${f#$R}"; bad=$((bad+1)); fi
    done
    [ "$DRY" = 1 ] || rmdir "$UNITDIR/$u.d" 2>/dev/null || true
  done

  # 8) 让 systemd 忘掉它们
  if [ "$DRY" = 1 ]; then
    say '      [dry] systemctl daemon-reload'
    say '      [dry] systemctl reset-failed'
  else
    systemctl daemon-reload >/dev/null 2>&1 && say '· 已 daemon-reload'
    systemctl reset-failed >/dev/null 2>&1 || true
  fi

  # 9) 入口面：cron / rc.local / rc*.d / udev / profile.d / at / 进程 / 其它单元
  if [ "$nvec" != 0 ] || [ -n "$(vec_scan)" ]; then
    say ''
    say '收紧入口面：'
    vec_apply
    bad=$((bad+VEC_BAD))
    vec_reload
  else
    say '· 入口面没有命中，无需处理'
  fi

  if [ "$DRY" = 1 ]; then
    say ''
    say '[预演结束] 未改任何东西'
    return 0
  fi

  cleanup_marker

  # 10) 收尾复核
  say ''
  hr
  say '复核：'
  for u in $units; do
    en="$(st_en "$u")"
    ac="$(st_ac "$u")"
    if [ "$en" = 'not-found' ] && [ "$ac" != 'active' ] && [ ! -f "$UNITDIR/$u" ]; then
      printf '  ✔ %-30s 已不在 systemd 视野内\n' "$u"
    else
      printf '  ✘ %-30s enabled=%s active=%s\n' "$u" "$en" "$ac"; bad=$((bad+1))
    fi
  done
  if [ -e "$CLAIM" ]; then err "claim 仍在：${CLAIM#$R}"; bad=$((bad+1)); else ok 'claim 已无'; fi
  n=0; for f in "$UNITDIR"/*.d/50-s2-dtb-guard.conf; do [ -f "$f" ] && n=$((n+1)); done
  if [ "$n" = 0 ]; then ok '守卫 drop-in 已无'; else err "仍有 $n 个 50-s2-dtb-guard.conf"; bad=$((bad+1)); fi

  n="$(vec_count)"
  if [ "$n" = 0 ]; then ok '入口面已清零（cron / rc / udev / profile / at / 进程）'
  else err "入口面仍有 $n 处，跑 --status 看清单"; bad=$((bad+1)); fi

  say ''
  say '保留（一个字节未动）：'
  for en in /usr/local/sbin/fix-fnenv.sh /usr/local/sbin/s2-boot-watch.sh /usr/local/sbin/s2-dtb-guard.sh \
            /etc/s2-dtb-guard.conf /var/lib/s2-dtb-guard/dtb.ref /etc/modules-load.d/drivetemp.conf \
            /etc/systemd/system/scsi-rescan.service; do
    [ -e "$R$en" ] && printf '  · %s\n' "$en"
  done
  say '  · /boot 下全部文件（dtb / fnEnv / 备份）'
  say ''
  if [ "$bad" = 0 ]; then
    ok '旧甲已摘净：单元、软链、定时、自启、进程都不在岗'
  else
    err "有 $bad 处没清掉，见上面的 ✘ —— 把整段输出发我"
  fi
  say ''
  say "快照：${D#$R}（回滚：sudo bash $SELF --rollback ${D#$R}）"
  say ''
  say "原档位：${gen0}"
  say '下一步（本脚本不代做）：'
  if u_file s2-heal-base.service || [ -f "$R/usr/local/sbin/s2-heal.sh" ]; then
    say '  · 机上有新族自愈（s2-heal-*）：不要再装 2.0.0；只按需跑 base --status 核对落点'
  else
    case "$(sha_of "$R/boot/dtb/$(grep -m1 '^fdtfile=' "$FNENV" 2>/dev/null | cut -d= -f2-)")" in
      db5c54bdd74c5ab02ff39d886b537846a91f3fe2241d4e7302e678f83e40a785)
        say '  1) bash s2-base-pkg-<ver>.run --apply     # 启动面已是 r2（1.0.5 档），只补 board / rtc / scsi'
        ;;
      *)
        say '  1) bash s2-base-pkg-<ver>.run --apply     # 换 r2 dtb + board.json + fdtfile'
        ;;
    esac
    say '  2) bash S2自愈-<ver>.run --mode=c          # 新自愈（r14 / 1.0.4 对应 C 档）'
  fi
  say '  3) sudo reboot                             # dtb 属启动面，必须重启验收'
  [ "$bad" = 0 ] || return 1
  return 0
}

# ------------------------------------------------------------ 旧甲复核
verify_old_clean() {
  local nu nv n_new f
  say "==== 旧甲复核（$VER）===="
  say "判据：旧族单元 0 / 旧族入口 0 —— 只看旧甲，新族 2.x 在不在位都不影响本判定"
  say ''
  say '旧族单元：'
  nu=0
  for f in $PRIMARY_UNITS $EXTRA_UNITS; do
    if u_exists "$f"; then printf '  ✘ %-30s enabled=%s active=%s\n' "$f" "$(st_en "$f")" "$(st_ac "$f")"; nu=$((nu+1)); fi
  done
  [ "$nu" = 0 ] && ok '0 个'
  say ''
  say '入口面：'
  nv="$(vec_count)"
  if [ "$nv" = 0 ]; then
    ok '0 处（cron / rc.local / rc*.d / udev / profile.d / at / 进程 / 其它单元）'
  else
    vec_scan | while IFS="$TAB" read -r k fp no t; do
      case "$k" in
        LINE)
          case "$fp" in
            "$R"/lib/*|"$R"/usr/lib/*|"$R"/usr/share/*)
              printf '  ✘ 厂商规则 %s:%s（脚本不改 /lib：卸掉对应包，或手工删该文件后 udevadm control --reload-rules）\n' "${fp#$R}" "$no" ;;
            *) printf '  ✘ 文本引用 %s:%s  %s\n' "${fp#$R}" "$no" "$t" ;;
          esac ;;
        LINK)    printf '  ✘ 软链     %s → %s\n' "${fp#$R}" "$t" ;;
        UNITREF) printf '  ✘ 其它单元 %s\n' "$t" ;;
        ATJOB)   printf '  ✘ at 作业  %s\n' "$t" ;;
        PROC)    printf '  ✘ 进程     PID %s  %s\n' "$fp" "$t" ;;
      esac
    done
  fi
  n_new="$(detect_new)"
  say ''
  say "新族痕迹：$n_new 项 $([ "$n_new" = 0 ] && echo '（旧甲已净、新族未装，下一步可直接装 base）' || echo '（新族已在位，base 步骤照常走）')"
  say ''
  hr
  if [ "$nu" = 0 ] && [ "$nv" = 0 ]; then
    ok '结论：旧甲已净 —— 旧族单元 0、旧族入口 0'
    [ "$n_new" != 0 ] && say '      机器上还有新族自愈（不是旧甲），属「已迁移」终态，与本判定无关'
    return 0
  fi
  err "结论：仍有旧族残留 —— 单元 $nu 个、入口 $nv 处"
  if [ "$n_new" != 0 ]; then
    say '      新族已在位（s2-heal* 不算旧族，本脚本也不会碰它）；上面的都是旧族残渣。'
    say "      清法：sudo bash $SELF --apply      # 只清旧族入口，新自愈原样不动"
  else
    say "      清法：sudo bash $SELF --apply"
  fi
  return 2
}

# ------------------------------------------------------------ 回滚
do_rollback() {
  local dir f u en ac n=0 kind p tl
  need_root
  dir="${1:-}"
  if [ -z "$dir" ]; then
    dir="$(readlink -f "$MIGBASE/latest" 2>/dev/null || true)"
  fi
  [ -n "$dir" ] && [ -d "$dir" ] || { err "找不到快照目录：${dir:-$MIGBASE/latest}（先跑一次 --apply）"; return 1; }
  [ -f "$dir/state.env" ] || { err "$dir 不是本脚本的快照（缺 state.env）"; return 1; }

  say "==== 回滚：${dir#$R} ===="
  say '将把旧单元、软链、配置文件原文、claim、drop-in 按快照放回，并恢复 enable / active。'
  printf '确认回滚？[Y/N]: '
  if ! rdin; then err '无交互输入，放弃'; return 1; fi
  case "${RDLINE:-}" in y|Y|yes|YES) say '' ;; *) say '已取消，未改任何东西'; return 1 ;; esac

  for f in "$dir"/units/*; do
    [ -f "$f" ] || continue
    if cp -a "$f" "$UNITDIR/"; then ok "放回 $(basename "$f")"; n=$((n+1)); else err "放回失败 $(basename "$f")"; fi
  done
  for f in "$dir"/dropins/*.d/*.conf; do
    [ -f "$f" ] || continue
    u="$(basename "$(dirname "$f")")"; u="${u%.d}"
    mkdir -p "$UNITDIR/$u.d" 2>/dev/null
    if cp -a "$f" "$UNITDIR/$u.d/"; then ok "放回 drop-in $u/$(basename "$f")"; n=$((n+1)); else err "drop-in 放回失败"; fi
  done
  if [ -f "$dir/claim" ]; then cp -a "$dir/claim" "$CLAIM" && ok '放回 claim' || err 'claim 放回失败'; fi
  if [ -f "$dir/conf/s2-dtb-guard.conf" ]; then cp -a "$dir/conf/s2-dtb-guard.conf" "$CONF" 2>/dev/null && ok 'conf 按快照校正'; fi

  # 配置文件原文 / 软链
  while IFS="$TAB" read -r kind p tl; do
    case "${kind:-}" in
      F) if [ -f "$dir/files$p" ]; then
           mkdir -p "$(dirname "$R$p")" 2>/dev/null
           cp -a "$dir/files$p" "$R$p" && ok "还原原文 $p" && n=$((n+1))
         else warn "快照缺 $p"; fi ;;
      L) if [ -n "${tl:-}" ]; then
           mkdir -p "$(dirname "$R$p")" 2>/dev/null
           ln -sfn "$tl" "$R$p" && ok "恢复软链 $p" && n=$((n+1))
         fi ;;
    esac
  done < "$dir/state.env"

  systemctl daemon-reload >/dev/null 2>&1 && say '· 已 daemon-reload'
  systemctl try-restart cron  >/dev/null 2>&1 || systemctl try-restart crond >/dev/null 2>&1 || true
  command -v udevadm >/dev/null 2>&1 && udevadm control --reload-rules >/dev/null 2>&1

  while IFS="$TAB" read -r kind u en ac; do
    [ "${kind:-}" = U ] || continue
    [ -n "${u:-}" ] || continue
    if [ "${en:-}" = enabled ]; then systemctl enable "$u" >/dev/null 2>&1 && ok "已 enable $u"; fi
    if [ "${ac:-}" = active ];  then systemctl start  "$u" >/dev/null 2>&1 && ok "已 start $u";  fi
  done < "$dir/state.env"

  say ''
  say "共放回 $n 个文件。"
  warn '旧甲已回岗：若 /boot 已是新 dtb，watcher 会按旧判据把 fdtfile / dtb 改回旧值——这是回滚到旧架构的预期行为。'
  return 0
}

# ------------------------------------------------------------ 脚本自检
do_check() {
  local miss=0 c
  say "==== S2 旧补丁清理 $VER · 自检 ===="
  if grep -q $'\r' "$SELF" 2>/dev/null; then
    err '文件含 CRLF（Windows 换行），bash 会报 \r: command not found，请先转换'
    miss=$((miss+1))
  else
    ok '换行符 LF'
  fi
  if bash -n "$SELF" 2>/tmp/.s2clean-syntax.$$; then
    ok '语法通过（bash -n）'
  else
    err '语法错误：'; sed 's/^/    /' /tmp/.s2clean-syntax.$$; miss=$((miss+1))
  fi
  rm -f /tmp/.s2clean-syntax.$$
  for c in systemctl tar sha256sum date mkdir cp mv grep awk sed cut install ps; do
    if command -v "$c" >/dev/null 2>&1; then ok "命令 $c"; else err "缺命令 $c"; miss=$((miss+1)); fi
  done
  say ''
  say "主清理名单：$(printf '%s' "$PRIMARY_UNITS" | wc -w | tr -d ' ') 个"
  say "额外名单  ：$(printf '%s' "$EXTRA_UNITS" | wc -w | tr -d ' ') 个"
  say "入口面    ：cron / rc.local / rc*.d / udev / profile.d / bashrc / at / 进程 / 其它单元"
  say '不动清单  ：/usr/local/sbin/*.sh、s2-dtb-guard.conf、s2-dtb-guard/、drivetemp.conf、/boot、scsi-rescan.service'
  say ''
  [ "$miss" = 0 ] && { ok '自检通过'; return 0; }
  err "自检发现 $miss 处问题"; return 1
}

# ------------------------------------------------------------ 交互
HAVE_TTY=0
if ( : < /dev/tty ) 2>/dev/null; then HAVE_TTY=1; fi
rdin() {
  if [ "$HAVE_TTY" = 1 ]; then IFS= read -r RDLINE </dev/tty; else IFS= read -r RDLINE; fi
}

menu() {
  cat <<EOF2
──────────────────────────────────────────────────────────────
 S2 旧补丁清理 $VER        快照区：$MIGBASE
 识别档位：$(gen_of)
 在岗旧单元：$(collect_units | wc -l | tr -d ' ') 个     其它入口：$(vec_count) 处     新架构：$(detect_new) 项
──────────────────────────────────────────────────────────────
   1) 现状        只读，不改任何文件
   2) 预演        --dry-run，打印将执行的动作
   3) 执行清理    先快照，再摘单元 / 软链 / 定时 / 自启 / 进程
   4) 回滚        放回最近一次快照
   5) 旧甲复核    旧族单元、入口、进程都为 0 才算旧甲已净
   0) 退出

 不动 /usr/local/sbin、conf、dtb.ref、drivetemp.conf、/boot、scsi-rescan.service。
EOF2
}

after_action() {
  printf '\n输入 m 返回菜单，0 结束：'
  if rdin; then
    case "${RDLINE:-}" in 0|q|Q) say '结束'; exit 0 ;; *) : ;; esac
  else
    say ''; say '（无可用交互输入，结束）'; exit 0
  fi
}

interactive() {
  local ans
  while :; do
    say ''
    menu
    printf '选择 [1/2/3/4/5/0]（m 重绘，0 结束）: '
    if ! rdin; then
      say ''; say '无可用交互输入（/dev/tty 打不开且 stdin 已结束）。'
      say '非交互用法：--status / --dry-run / --apply --yes / --rollback [目录] / --verify-old-clean / --check'
      exit 0
    fi
    ans="${RDLINE:-}"
    case "$ans" in
      1) show_status; after_action ;;
      2) DRY=1; do_apply; DRY=0; after_action ;;
      3) do_apply; after_action ;;
      4) do_rollback ''; after_action ;;
      5) verify_old_clean; after_action ;;
      m|M|'') : ;;
      0|q|Q) say '结束'; exit 0 ;;
      *) warn "无效选择：$ans" ;;
    esac
  done
}

# ------------------------------------------------------------ 入口
load_protect                                      # 先把 base/新自愈 的落点圈成禁区
ARG1="${1:-}"
case "$ARG1" in
  ''|--menu)
    interactive ;;
  --status)
    show_status ;;
  --dry-run)
    DRY=1; do_apply; rc=$?; DRY=0; exit $rc ;;
  --apply)
    need_root
    if [ "${2:-}" = '--yes' ]; then rdin() { RDLINE='y'; return 0; }; fi
    do_apply; exit $? ;;
  --verify-old-clean|--verify-bare)
    verify_old_clean; exit $? ;;
  --rollback)
    need_root
    rb_dir=''
    shift || true
    for a in "$@"; do
      case "$a" in
        --yes) rdin() { RDLINE='y'; return 0; } ;;
        *)     rb_dir="$a" ;;
      esac
    done
    do_rollback "$rb_dir"; exit $? ;;
  --check)
    do_check; exit $? ;;
  -h|--help)
    sed -n '3,46p' "$0"; exit 0 ;;
  *)
    err "未知参数：$ARG1（--status / --dry-run / --apply [--yes] / --rollback [目录] [--yes] / --verify-old-clean / --check）"
    exit 2 ;;
esac
exit 0