#!/bin/sh
#S2PKG:type=s2-base-pkg ver=1.0.9
# =============================================================================
# s2-base-pkg 基础包 1.0.9 —— 参考库落地 + 只读自检（不含自愈，自愈由 A/B/C 包负责）
#
# 参考库：/var/lib/s2-ref/s2-ref-base-1.0.9.zip   （唯一真源，444）
#   files/rk3568-wocyber-s2-r3.dtb        75112 B  sha256 eb88248523ea13d2713608d480764f5d5891f68dd9491f9d7c32127b8189e490
#   files/board.json      94 B  sha256 2d28a64fca119aec8f09ab577082a452c066308db48f6c762fe04f4cd8b891c9
#   files/s2-rtc-first.conf        306 B  sha256 072d55318d3a0acd2dfa82a79e00d2a837dceaa8d58de0f47dfa7635e69d2f3d
#   files/scsi-rescan.service       814 B  sha256 e194ac5baa841215b707040cd1892710c88f515aeee750dbaeb956d62c90e9a6
#   files/fnEnv.reference.txt  仅审计留档，永不参与部署
#   manifest.json        每项 action / dst / mode / sha256
#
# fnEnv.txt 特殊：只 setkey 改 fdtfile= 一行，绝不整文件覆盖
#   （kernelfile=vmlinuz-... 随 OTA 换内核，覆盖会直接让机器起不来）
#
# 用法：
#   sudo bash s2-base-pkg-1.0.9.run             交互菜单（脚本窗口专用：不能带参数，所以无参即进菜单）
#   sudo bash s2-base-pkg-1.0.9.run --status    只读自检，退出码 0=全对 1=有偏差
#   sudo bash s2-base-pkg-1.0.9.run --apply     非交互安装/修复
#   sudo bash s2-base-pkg-1.0.9.run --uninstall      已禁用：基础包不可卸载，只提示升级/回退路径
#   sudo bash s2-base-pkg-1.0.9.run --with-guard 已移除（1.0.1 起）：守卫职责移交自愈 A/B/C，只打印迁移提示
#   bash s2-base-pkg-1.0.9.run --check          只验包体，不需要 root
# =============================================================================
set -u

VER='1.0.9'
LIB='/var/lib/s2-ref'
MIGMARK='/run/s2-heal-installing'                 # 安装窗口标记：自愈引擎看到它就让路

# 只删自己写的窗口标记（别人接管了就不动）
release_mark() {
  if [ -f "$MIGMARK" ] && [ "$(head -n 1 "$MIGMARK" 2>/dev/null)" = "$$" ]; then
    rm -f "$MIGMARK" 2>/dev/null || true
  fi
}
ZIPNAME='s2-ref-base-1.0.9.zip'
RUNNAME='s2-base-pkg-1.0.9.run'
ZIP_SHA256='e42e2c7a49ced6ca46c9dafa8fe2326c28a099e8c964130ffe6855fba1a1038c'
NEED_REBOOT=0
TMPZ=''
TMPD=''
TAB="$(printf '\t')"
RTSV="${TMPDIR:-/tmp}/s2rows.$$.tsv"
# 自身路径要在最早期确定：库存 zip 已就位时 resolve_zip 会提前返回，不会再赋值
SELF="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"

say()  { printf '%s\n' "$*"; }
ok()   { printf '✅ %s\n' "$*"; }
err()  { printf '❌ %s\n' "$*" >&2; }
warn() { printf '⚠  %s\n' "$*" >&2; }
die()  { err "$*"; exit 1; }
sha_of() { [ -f "$1" ] && sha256sum "$1" 2>/dev/null | awk '{print $1}'; }
# POSIX 下没有 ${var:0:12}，统一走这个
sh12() { printf '%s' "${1:-?}" | cut -c1-12; }
cleanup() { [ -n "$TMPZ" ] && rm -f "$TMPZ" 2>/dev/null; [ -n "$TMPD" ] && rm -rf "$TMPD" 2>/dev/null; rm -f "$RTSV" 2>/dev/null; return 0; }
trap cleanup EXIT

# ------------------------------------------------------------------ 参考库定位
# 三种来源，优先级从高到低：
#   ① 库存 zip（已装过，444 只读）
#   ② base64 尾部（窗口版 .sh：纯文本，可直接粘贴进脚本窗口）
#   ③ 二进制尾部（.run：scp 到设备后执行）
resolve_zip() {
  if [ -f "$LIB/$ZIPNAME" ]; then
    local s; s="$(sha_of "$LIB/$ZIPNAME")"
    if [ "$s" = "$ZIP_SHA256" ]; then ZIP="$LIB/$ZIPNAME"; return 0; fi
    warn "库存 zip 校验不符（$(sh12 "$s")…），改用包内 payload"
  fi
  SELF="${SELF:-$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")}"
  local B
  B="$(grep -an '^#__S2_REF_B64_BELOW__$' "$SELF" 2>/dev/null | head -n1 | cut -d: -f1 || true)"
  if [ -n "$B" ]; then
    TMPZ="${TMPDIR:-/tmp}/s2ref.$$.zip"
    sed -n "$((B+1)),\$p" "$SELF" | base64 -d > "$TMPZ" 2>/dev/null || return 1
    [ "$(sha_of "$TMPZ")" = "$ZIP_SHA256" ] || return 1
    ZIP="$TMPZ"; return 0
  fi
  local L
  L="$(grep -an '^#__S2_REF_PAYLOAD_BELOW__$' "$SELF" | head -n1 | cut -d: -f1 || true)"
  [ -n "$L" ] || return 1
  TMPZ="${TMPDIR:-/tmp}/s2ref.$$.zip"
  tail -n +$((L+1)) "$SELF" > "$TMPZ" || return 1
  [ "$(sha_of "$TMPZ")" = "$ZIP_SHA256" ] || return 1
  ZIP="$TMPZ"; return 0
}

# ------------------------------------------------------------------ 包体自验
if [ "${1:-}" = '--check' ]; then
  resolve_zip || { err '包体不可用：截断，或 zip 校验失败'; exit 1; }
  ok "包体完整（ver=$VER，zip $(wc -c < "$ZIP") B，$(sh12 "$ZIP_SHA256")…）"
  unzip -l "$ZIP" | sed 's/^/   /'
  exit 0
fi

# ------------------------------------------------------------------ 提权
if [ "$(id -u)" != 0 ]; then
  if [ -t 0 ] && [ -t 1 ]; then
    say "需要 root，用 sudo 重新执行…"
    exec sudo sh "$0" "$@"
  fi
  err '非交互环境（脚本窗口）无法提权：请以 root 运行，或在终端里 sudo bash 本文件'
  exit 1
fi

# 取 manifest 里的一项：8 列 TSV
mf_rows() {
  python3 - "$1" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
for f in d["files"]:
    print("\t".join([
        f.get("action", "-"), f.get("src", "-"), f.get("dst", "-"),
        f.get("mode", "-"), f.get("sha256", "-"), f.get("key", "-"),
        f.get("value", "-"), f.get("unit", "-"),
    ]))
PY
}

# 解到 $LIB/active（安装用）或临时目录（自检只读用）
prepare() {
  local mode="$1"
  resolve_zip || die '参考库与包内 payload 均不可用'
  if [ "$mode" = 'lib' ]; then
    mkdir -p "$LIB" || die "无法创建 $LIB"
    rm -rf "$LIB/active.tmp"; mkdir -p "$LIB/active.tmp" || die '无法建 active.tmp'
    unzip -qq -o "$ZIP" -d "$LIB/active.tmp" || die '解压参考库失败'
    rm -rf "$LIB/active"; mv "$LIB/active.tmp" "$LIB/active" || die '切换 active 失败'
    ACTIVE="$LIB/active"
  else
    TMPD="${TMPDIR:-/tmp}/s2refro.$$"; mkdir -p "$TMPD" || die '无法建临时目录'
    unzip -qq -o "$ZIP" -d "$TMPD" || die '解压参考库失败'
    ACTIVE="$TMPD"
  fi
  [ -f "$ACTIVE/manifest.json" ] || die '参考库缺 manifest.json'
  MF="$ACTIVE/manifest.json"
}

unlock_file() {
  local p="$1" a
  [ -f "$p" ] || return 0
  command -v lsattr >/dev/null 2>&1 || return 0
  a="$(lsattr -d "$p" 2>/dev/null | awk '{print $1}')"
  case "$a" in
    *i*) chattr -i "$p" 2>/dev/null && say "   解钉 $p" || warn "$p 解不开 immutable" ;;
  esac
}

# ------------------------------------------------------------------ 自检（只读）
show_status() {
  prepare ro
  local rows bad=0 n=0 act src dst mode sha key val unit cur
  rows="$(mf_rows "$MF")" || die '读取 manifest 失败'
  printf '%s\n' "$rows" > "$RTSV" || die '写临时行表失败'
  while IFS="$TAB" read -r act src dst mode sha key val unit; do
    [ -n "${act:-}" ] || continue
    n=$((n+1))
    case "$act" in
      copy)
        if [ ! -f "$dst" ]; then
          err "$dst 缺失（期望 $mode $(sh12 "$sha")…）"; bad=$((bad+1))
        elif [ "$(sha_of "$dst")" = "$sha" ]; then
          ok "$dst  $(sh12 "$sha")… 一致"
        else
          err "$dst 内容不符：$(sha_of "$dst" | cut -c1-12)… ≠ $(sh12 "$sha")…"; bad=$((bad+1))
        fi ;;
      setkey)
        cur="$(grep -m1 "^$key=" "$dst" 2>/dev/null | cut -d= -f2-)"
        if [ "$cur" = "$val" ]; then
          ok "$dst  $key=$val"
        else
          err "$dst  $key=${cur:-<行缺失>}（应为 $val）"; bad=$((bad+1))
        fi ;;
      enable)
        if systemctl is-enabled "$unit" >/dev/null 2>&1; then
          ok "$unit 已 enable"
        else
          err "$unit 未 enable"; bad=$((bad+1))
        fi ;;
    esac
  done < "$RTSV"
  say ''
  if [ "$bad" = 0 ]; then ok "自检通过：$n 项全部一致"; return 0; fi
  err "自检发现 $bad 处偏差（共 $n 项）"; return 1
}

# ------------------------------------------------------------------ 旧库归档
# 换代（如 1.0.0 纯净库 → s2-ref-base-1.0.0）时，同目录里别的 zip/run 一律移到
# $LIB/archive/oldlib-<ts>/，只搬不删：新库成为库内唯一真源，旧库仍可人工回捞。
archive_old_lib() {
  local f ts d moved=0
  ts="$(date +%Y%m%d-%H%M%S)"; d="$LIB/archive/oldlib-$ts"
  for f in "$LIB"/*.zip "$LIB"/*.run; do
    [ -f "$f" ] || continue
    case "$(basename "$f")" in
      "$ZIPNAME"|"$RUNNAME") continue ;;
    esac
    mkdir -p "$d" 2>/dev/null || { warn "无法建归档目录 $d"; return 0; }
    if mv -f "$f" "$d/" 2>/dev/null; then
      ok "旧库已归档 $(basename "$f") → $d"; moved=$((moved+1))
    else
      warn "归档 $(basename "$f") 失败（继续安装）"
    fi
  done
  if [ "$moved" != 0 ]; then
    say "   注意：库内真源已换成 $(basename "$ZIPNAME")。若机上仍留着 1.0.0 的守卫单元，它会指向旧安装器，按下面的迁移提示撤掉即可。"
  fi
  return 0
}

# ------------------------------------------------------------------ 安装 / 修复
do_apply() {
  prepare lib
  local rows act src dst mode sha key val unit cur ts bkd changed=0
  # 安装窗口：自愈引擎看到这个标记就让路，避免和本安装器并发写同一批落点。
  # 标记里写本进程 pid（自愈 2.0.2 起会先探 pid 是否还活着），
  # 被 kill -9 抓不到 trap 时也不会让引擎白等——属主一消失标记即视为陈旧。
  printf '%s\n' "$$" > "$MIGMARK" 2>/dev/null || true
  trap 'release_mark' EXIT INT TERM HUP
  ts="$(date +%Y%m%d-%H%M%S)"; bkd="$LIB/backup/$ts"
  mkdir -p "$bkd" || die '无法建备份目录'
  # /boot 真要写才临时重挂 rw；判据必须整项匹配 —— fstab 里 errors=remount-ro
  # 本身就含 'ro'，用 grep -q 'ro' 会天天误判。写完不回挂只读：fnOS 的 fstab
  # 本来就是 rw，OTA 装内核/换 dtb 都要写 /boot。
  if findmnt -no OPTIONS /boot 2>/dev/null | tr ',' '\n' | grep -qx 'ro'; then
    mount -o remount,rw /boot >/dev/null 2>&1 || warn '/boot remount rw 失败'
  fi
  archive_old_lib
  # 参考库归档
  if [ "$(sha_of "$LIB/$ZIPNAME")" != "$ZIP_SHA256" ]; then
    cp -f "$ZIP" "$LIB/$ZIPNAME.tmp" && chmod 444 "$LIB/$ZIPNAME.tmp" \
      && mv -f "$LIB/$ZIPNAME.tmp" "$LIB/$ZIPNAME" && ok "参考库已就位 $LIB/$ZIPNAME" \
      || warn '参考库归档失败'
  else
    say "= 参考库已在位 $LIB/$ZIPNAME"
  fi
  if [ ! -f "$LIB/$RUNNAME" ] || [ "$(sha_of "$LIB/$RUNNAME")" != "$(sha_of "$SELF")" ]; then
    cp -f "$SELF" "$LIB/$RUNNAME.tmp" && chmod 644 "$LIB/$RUNNAME.tmp" \
      && mv -f "$LIB/$RUNNAME.tmp" "$LIB/$RUNNAME" && ok "安装器已存入库 $LIB/$RUNNAME" \
      || warn '安装器归档失败（自愈包依赖它，务必重跑一次）'
  fi
  rows="$(mf_rows "$MF")" || die '读取 manifest 失败'
  printf '%s\n' "$rows" > "$RTSV" || die '写临时行表失败'
  while IFS="$TAB" read -r act src dst mode sha key val unit; do
    [ -n "${act:-}" ] || continue
    case "$act" in
      copy)
        if [ -f "$dst" ] && [ "$(sha_of "$dst")" = "$sha" ]; then
          say "= $dst 已一致，跳过"; continue
        fi
        if [ -f "$dst" ]; then
          cp -a "$dst" "$bkd/$(basename "$dst").orig" 2>/dev/null || warn "备份 $dst 失败"
        fi
        mkdir -p "$(dirname "$dst")" 2>/dev/null
        unlock_file "$dst"
        rm -f "$dst.new"
        if cp -f "$ACTIVE/$src" "$dst.new" && chmod "$mode" "$dst.new" \
           && chown root:root "$dst.new" && mv -f "$dst.new" "$dst"; then
          sync; ok "写入 $dst"; changed=$((changed+1))
          case "$dst" in /boot/*) NEED_REBOOT=1 ;; esac
        else
          rm -f "$dst.new"; err "写 $dst 失败"; continue
        fi ;;
      setkey)
        cur="$(grep -m1 "^$key=" "$dst" 2>/dev/null | cut -d= -f2-)"
        if [ "$cur" = "$val" ]; then say "= $dst 的 $key 已正确，跳过"; continue; fi
        if [ ! -f "$dst" ]; then
          err "$dst 不存在：fnEnv 不由本包创建，拒绝凭空生成"; continue
        fi
        cp -a "$dst" "$bkd/$(basename "$dst").orig" 2>/dev/null || warn "备份 $dst 失败"
        unlock_file "$dst"
        [ -f "$dst.ours" ] || cp -a "$dst" "$dst.ours" 2>/dev/null || true
        if grep -q "^$key=" "$dst"; then
          sed -i "s|^$key=.*|$key=$val|" "$dst"
        else
          printf '\n%s=%s\n' "$key" "$val" >> "$dst"
        fi
        if [ "$(grep -m1 "^$key=" "$dst" 2>/dev/null | cut -d= -f2-)" = "$val" ]; then
          sync; ok "改 $dst 的 $key=$val（其余行原样保留）"
          changed=$((changed+1)); NEED_REBOOT=1
        else
          err "改 $dst 的 $key 未生效（只读/immutable？）"
        fi ;;
      enable)
        # 必须先判再动：无条件 enable 会平白多一次无意义写入
        if systemctl is-enabled "$unit" >/dev/null 2>&1; then
          say "= $unit 已 enable，跳过"
        else
          systemctl daemon-reload >/dev/null 2>&1 || true
          if systemctl enable "$unit" >/dev/null 2>&1; then
            ok "已 enable $unit"; changed=$((changed+1))
          else
            err "enable $unit 失败"
          fi
        fi ;;
    esac
  done < "$RTSV"
  say ''
  if [ "$changed" = 0 ]; then ok '没有任何改动：系统已与参考库一致'; else ok "共落地 $changed 处改动"; fi
  # 自愈/守卫调用本函数很频繁：没写任何东西就别留空备份目录
  if [ -d "$bkd" ] && [ -z "$(ls -A "$bkd" 2>/dev/null)" ]; then rmdir "$bkd" 2>/dev/null; fi
  [ -d "$bkd" ] && say "备份目录：$bkd"
  if [ "$NEED_REBOOT" = 1 ]; then
    say ''
    warn 'DTB / fnEnv 已写入，需重启才生效（本包不会自动重启）'
    say '   手动执行：sudo reboot'
  fi
  guard_notice
  release_mark
  return 0
}

# ------------------------------------------------------------------ 旧守卫迁移提示（1.0.1 起不再提供守卫）
# 守卫（s2-ref-guard.service + s2-ref-restore.sh）与自愈 B 模式完全同构：
#   同一对 target（multi-user + shutdown）、同一份库内 .run --apply。
# 因此 1.0.1 不再安装它；已经装过守卫的机器由自愈 A/B/C 接管，下面只做只读提示，
# 不自动删任何东西（避免替用户决定撤除系统单元）。
guard_notice() {
  [ -f /etc/systemd/system/s2-ref-guard.service ] || return 0
  say ''
  warn '检测到 1.0.0 时期的一致性守卫仍在机上：'
  say '   /etc/systemd/system/s2-ref-guard.service'
  say '   /usr/local/sbin/s2-ref-restore.sh（第 5 行 RUN= 指向库内旧安装器）'
  say '  守卫与自愈 B/C 同构，装过自愈后它会和自愈重复触发（幂等无错，但多一次写入）。'
  say '  需要撤除时手工执行（本包不会代删）：'
  say '     systemctl disable --now s2-ref-guard.service'
  say '     rm -f /etc/systemd/system/s2-ref-guard.service /usr/local/sbin/s2-ref-restore.sh'
  say '     systemctl daemon-reload'
}

# ------------------------------------------------------------------ 基础包不可卸载
# 基础包是各档自愈的公共底层，一经部署只允许两条路：
#   升级 = 装更高版本的 s2-base-pkg；回退 = 装 archive/oldlib-* 里的旧库安装器。
# 不提供删除：半移除最容易把下次启动打坏，而 dtb / fnEnv 又是启动面。
do_uninstall() {
  say ''
  err '基础包一经部署不提供卸载。'
  say ''
  say '允许的两条路：'
  say '  升级：装更高版本的 s2-base-pkg-<ver>.run（幂等，只写有差异的项）'
  say '  回退：装 $LIB/archive/oldlib-* 里的旧库安装器'
  say ''
  say '本包不会自动删任何东西。确需彻底移除请人工处理（顺序无关）：'
  say '  /boot/dtb/rockchip/<dtb>'
  say '  /boot/board.json'
  say '  /boot/fnEnv.txt 里的 fdtfile= 一行'
  say '  /etc/modules-load.d/s2-rtc-first.conf'
  say '  /etc/systemd/system/scsi-rescan.service（含 systemctl disable）'
  return 1
}

show_archive() {
  local d any=0
  say ''
  say "旧库归档：$LIB/archive"
  for d in "$LIB"/archive/oldlib-*; do
    [ -d "$d" ] || continue
    any=1
    say "  $(basename "$d")"
    ls -1 "$d" 2>/dev/null | sed 's/^/    /'
  done
  [ "$any" = 1 ] && return 0
  say '  （空：本机还没有换过库）'
}

# ------------------------------------------------------------------ 参考库查看
show_lib() {
  prepare ro
  say "参考库 $ZIPNAME"
  say "  zip  sha256 ${ZIP_SHA256}"
  unzip -l "$ZIP" | sed 's/^/  /'
  say ''
  if [ -f "$LIB/$ZIPNAME" ]; then
    say "库存副本：$LIB/$ZIPNAME  $(sha_of "$LIB/$ZIPNAME")"
  else
    say "库存副本：尚未安装（首次安装时写入）"
  fi
  show_archive
}

# ------------------------------------------------------------------ 菜单
menu() {
  cat <<EOF2
──────────────────────────────────────────────────────────────
 s2-base-pkg 基础包 $VER        参考库：$LIB
──────────────────────────────────────────────────────────────
   1) 安装 / 修复 / 升级   落地 5 个对象（幂等：先比对，有差异才写）
   2) 自检               只读比对，不改任何文件
   3) 查看参考库与旧库      zip 清单、sha256、archive 内旧库
   0) 退出               结束

 基础包不可卸载：换档只有两条路 —— 装更高版本(升级)，或装回 archive 里的旧库(回退)。
EOF2
}

# 交互读取统一走 /dev/tty：脚本窗口里 stdin 往往不是终端（甚至被脚本正文占用）
HAVE_TTY=0
# 注意：`:` 是特殊内建，重定向失败会直接杀掉 dash 整个脚本，必须放在子 shell 里探
if ( : < /dev/tty ) 2>/dev/null; then HAVE_TTY=1; fi

rdin() {   # 读一行到 RDLINE，成功返回 0
  if [ "$HAVE_TTY" = 1 ]; then IFS= read -r RDLINE </dev/tty; else IFS= read -r RDLINE; fi
}

after_action() {
  printf '\n输入 m 返回菜单，0 结束：'
  if rdin; then
    case "${RDLINE:-}" in
      0|q|Q) say '结束'; exit 0 ;;
      *) : ;;            # m 或其它任何输入，一律回菜单
    esac
  else
    say ''
    say '（无可用交互输入，结束）'
    exit 0
  fi
}

interactive() {
  while :; do
    say ''
    menu
    printf '选择 [1/2/3/0]（m 重绘菜单，0 结束）: '
    if ! rdin; then
      say ''
      say "无可用交互输入（/dev/tty 打不开且 stdin 已结束）。"
      say "如需非交互执行：--check（只校验包体）/ --apply（直接安装）/ --status（只读自检）"
      exit 0
    fi
    ans=${RDLINE:-}
    case "$ans" in
      1) do_apply; after_action ;;
      2) show_status; after_action ;;
      3) show_lib; after_action ;;
      m|M|'') : ;;
      0|q|Q) say '结束'; exit 0 ;;
      *) warn "无效选择：${ans}" ;;
    esac
  done
}

# ------------------------------------------------------------------ 入口
case "${1:-}" in
  '')
    # 无参数一律进菜单：脚本窗口不能传参，只能靠交互选动作
    interactive ;;
  --menu) interactive ;;
  --status) show_status; exit $? ;;
  --apply) do_apply; exit $? ;;
  --uninstall) do_uninstall; exit $? ;;
  --with-guard) say '1.0.1 起不再提供一致性守卫：职责已移交自愈 A/B/C（同构：multi-user + shutdown 各一次）。'; guard_notice; exit 2 ;;
  --lib) show_lib; exit $? ;;
  -h|--help) sed -n '3,26p' "$0"; exit 0 ;;
  *) err "未知参数：$1"; exit 2 ;;
esac
exit 0
# 下一行由构建器追加：payload 分界标记，其后为 zip 二进制
#__S2_REF_B64_BELOW__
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
rMZbiP+/WDJ/k7GWa/M2Egf8p6nhoky9EfMqtAOZWcpdj3tNeRXFTX3KkK8NeYgrK815+Ew1D+M8
OU66O5IwuEc70DMF+wWYJ0fku1Fx5pqIb8ljVWIszu4CP5g/vhXxEWd0u7Ndfefp9ozuo3XERfQV
df3lGpICriFZ7YzutxIsejuLXOjZv7PluZ7jfdTzbf3Vs39ny3M9J/qo59v7q2f/zpbneiKtfuiJ
d7x3o2fOutWCrvNiX+sqnpxo1vmZ0sX1R6vp/I4edNZ07GM9beTW07Xq+Gf907GPdbSRW0fXquM7
16DjanV0sa91tJFbR9eq57v6p+d+fU1/b3rKjlOGnldJt9Klnu/ur559rJvN3Lq5Vj3xnNw+6dnH
+tnMrZ9r1fPP+6tnH+tnM7d+rlXP9/RFz+XDXM85fd3BKSY963bd5UNGp+Ev4C5jVb8bJYWkz4/r
zR8if6DfcyI3Xm+7BfSEU/mgw67tEca9BJhe6jZ024Zff4/EiccBn03iDI+r57FtBlz/gvhhlPle
4n8BW3V8MHgTiYPjqeM0LPV1B+vD8qZcLOWdFoXnrhNLcudwJpafWyOW7+sDlrinHbHUz/7cbcLS
CT1LO3szwfEFFEbUMa5zhxMZU+d8oh4mbD7GCDbk/E59DiB7n6U4nlRqOaPMlRh1rObpiCdvJzpu
wnKQnnePy9DxUpdrc/Rdy3mlt+foTPP4UiMGsz1i8Px1YSDvXCpc1ycMPt4lBpchBu1woSwR0Nej
G/cAyfhp/V+c0n+E6InfVsRd9jw9ndvazkW5H7b5cNo8qFiZnivSvVB03uYFTPnmshn0fn/iV+5H
zNtvCLoVlhthy4IDRZVwBf+seRqY9/iARnM3YtpoLRGya6Er6DyAkflMkj/6+vi15c9LcvMH13J2
kT+lvPx5oSF/Pthl/vSaHx/ScDypT/lxIs2Ppld3WkE872/MAy2OYV42PttH+sX32gHinyB+cE7X
ZPpLkGWp6TXgPjvtTKDjFJkgkrVg15P8jMvE777GEHpTXj6Y5CW1WXuli2dE8L/N70nibf5rKR/+
TRDMP6fpRc47EWehEAyEnqch7pGu7v7pdep6FHPfrOtDDLqCPXWkW+1C14l16KroNrNe3fDWG7Nu
ezJ0c6W72IVu8z3m46d0XddbZo92cnU9NUPXJenifus8Xa/qUdef67ruX6+uK7m6PjRDV0+6eI90
nq5HetT1F6hr01nkRrZdq1ltnB1B3l/V0nwknabeqLtKmu9raf7KnMaqBh2r5nbcmlXKSr/5Fyzd
z//YqvTKufR0HD66Kr2pXHqDGr2/NuGa0taIsVHfj69Cr7wKPV3fD2foG/othc73yfNRjcbtSMMW
V/OJSJG/XfUacgID3y20ZvGQaOkvleQMUPQ92fbJcx37SeLZL0KTHN87OMHY6HEyHM+d+CvpHyV+
KqtirznNEqFfyqCPR5wNSnq45mHQQP9LGv0yoV/OoD/Ekjb4r6R/Swb9uxT60e7o6Ll2cKp8UPIS
z1aj3Yq/xY4TrEYysNmu0I6uPBTP7oKTPFeb1SbJP9f3HdQRnq2FdkjOlD9CMByT7oelu0Xzb9X8
2zT/uObfrvl3aP7jiJ/qWaWyW6kxXSzvroz0rprer2ak35mRflFJX7VbdtgKGguuicYDpKvn1RLN
K7e1jPUE/SXqX6zZ4TL1y40p+ByXyojHVYT/CYQ/uCdp/t2a/0TNj/eCov9kZtbHofrA3XJSoejZ
8j3Pj+WbkPINsGTODNuVncxctv9OoW0Fh6CclhOdi4QmlkOkuU3jMZ7B4/Mqj1Yej1HJA9ubMc2/
hZlx+pzKI1jiyFhkLQPFBtc7odxY7z+m0fx7E01yv+s8oTmo0RzS/Hi/A+oxTPyU5xeQJy+rcNQk
ZwuHOEFJjPGiNmundD+i0fmiXm5kwZf9tsSGwaUx8vwG+cytseOi7aL8QCdarim/p6n0rNCpGdMf
n5H+KXr6qm1Mf0JG+qdSfb2yE7eP8GwdWsSDyPT2Ee+HuF36NxM/pX+qRr9E6Jdy6I9q9Mcy6B/R
6JcJfWgfkYNOf4tGf2sG/es1+lOE/lQGfbqO8XaWtPcm+jdo9KcJ/ekM+kMaPkM5+N+o0Z8h9Gcy
6A+y5MxhpDem+ZH+TSr9kORvCP2fWuAc1M7biTHayMxlskbpSRqtDBobMmgc1GjAJbpZcgxl0Lja
QCNLjsEMGp5Oo+ql+lAFkp96ej+dvmRKj3f56unr6fRlU/pNGekb6fRTpvRZfcBmKn3DqD/eX6On
vyad3qj/SEb6IJ0+U39T+jCd3qj/5oz0LabWD2KfwnJO2ca+iIlmh9LLKZcQZ0cGjbZOo+oZ0+/K
SL+SSt8wpt+Zkf6Qhgva1cgfNuPnq1v2Eg2rObisM/L7TtIm10n7DOcT03Eg+KeKh5R+rHxXVt5F
526BCw26dsaTYrtM46nDhE6UvmRMP5SR/lo1PZoLo70w1bfrUunN/Ddn8H92Kn3ZmH5TRvrnpNJP
GdOPZKR/Li0XTd+Lx4LwbKl3uNH+nJxLSPXnTlfpkfKx4sd9HXjWxtKUNo4bdVkfodBe8UuEnj72
p/TGM+hNavTKhJ4+1qf0tmfQszR6U4TelDZGo/SybMZejd40oTedQy/Ljr1VozdD6M3k0MuyKW/T
6M0SerM59LJs3Ns1evsJvf059LLG2H+q0Zsj9OYy8heeoa5tMNB7h0bvAKF3IIfe5gx6f6bRwwVj
0TMhaKC5JYPmO3WaJUKzlE9zawbNd+k0y4RmOZ8mHXtTmu/WaU4RmlP5NLPG77fpNKcJzel8mlll
/M91mjOE5kw+zaxy/h5KM3AXsdET/tBu2ZJe7C9q/pLmL1O/EyTPvE2QI0z5DNMC0yjrPGkf8C5E
nHt7kOY/hfgHpHymubGKytui369pP2UgI/1Veno5O6enL2Skt7X0VbL/itoMHIPo7dcClU/QKBFs
wV8m/uR8y+jZh1mjFD/sf8BPLwt/qPBrenEbCc+aTSkS+bewpA7A3y7Nv5WZ68gLKS/oMIXp/g78
PSAj/fNT6dP9HfjLmsd7gaZv3IbDc4a+A0ydTx+Q+lE/nhep83sJ5ZWh70D0bEz/olT6tL4DEi9T
/+rFmr5xHwOec/TdTuTBcQX1H8fM8r6U8srRd2dG+ptT6c367spI/0eavnEfCJ4z9MX5FaQH7ojm
35zB7xWUV4a+kG5jRvqXpdKn9YV0wxnpX071JfsYo2crXG63GoF63n5cRwrMXEfeotCLp1SN6Zkh
/S1UJtjej/0K8ZxMAkKaCa2fDO8+Iv3biZ/Sf7hOv0Tol3w6janwGGDJOAq/PY8RP+XxSp1HmfAo
Z/OAP5x7RT12Ez/l8SqdxxThMZXNA3FHubEtMunxap3HNOExnc9jSOOxMYPHH+s8ZgiPmfz8wLm0
jxAapjx/jc5jlvCYzecxqPEYyuDxWp3HfsJjfz6PDRqPjRk8XqfzmCM85vJ5YJuIPHZl8Hi9zuMA
4XEgn8cwU/UYyeDxBsqj00jmb6BdtpZD6i9p/rLmn6J++AbDOzHVaD3ClP7eid6X4/fLh/25mVkR
D59x2kC3VydJV9fleQpe4YKg1XGcmU4RllFaYjmia/6utFG6ug38SoxNQgeWH7oZtnRDBp2vUdnE
EqGaW5Ud/qgvDi+sAK203k7uyKD7bzH+MY2lLBrHZdD4CaVRzpdjZwaNn6ZpZMqxK4PGz5BGs7Hi
BtlysOjZSOO+NA2jHPC3PYPGv5O8ErQONZ3Qij6KOuKmnyTvod2ZXPQOcT5xkKQ18NPh8Ip56ec8
ozW3gkwFKFZ8L5m7hfi4ljbGcX5RnF1E15rBvJjp3iTLXnY8PI9H+ojO0fqz+xn+jWMYvb/hNdJ9
rXTxXCYuO+yZ5+PJpm/X4FCJ4FCjsUAxiNewPYsldhnWscMdKvgNVM6JDJ4FtLR7BXmawQtJPLpO
fluSNuPcInEH6Pxi1VHO+zvVhBXsYQHe1lKwSC4PVXD63WdTOGHZ+EfkmdwD3OsdtuJbKPxNaLzO
SfHq9U7U3djlSPE6N8Wr1/uodw9k8TovnW8LcyTfHmrMN5jzN2RcKu/+XsJZiMOQ798gX7n+Xj+P
/cRcvgZeR2+WqQcoL2UdOt1jdZp08UzIFRnneBbtKxG3mDL5UGfKeSF0T8jfJLz0fVSjD5Z6gt+0
Bp7TGS2zpJ9J8bkjxkfeTautc+3mblqo+3l3cI7Ie18Bk1PkO3oH2wul+yLpyjsZxfgb3JtZXLd7
uvf1UcRm3SLlhL+3kOc3k+c/Ic9vYomN6+auW7Btvd4x+wmW/huQ7wva+0H5fkB7PyTfk7wRd8wW
iL+bO2Yx/Xh0x6ywkc+MXGovlTtmh2RbcAcj7UCX98sWZX0bvGNexpTu0dMJQvzvl6jpeExPuZv2
l+OqC/EQpF9OqK7pblqN/SDLv0+Z3pmDe5pM99aa6ukYuZOWkfdQx+FuuTtBxC7uqAWH3kGbd18t
lm/003b9T9R4wl5gGcu+oxZxVv9WsxPkjtqYKMQ55nfUot2bO3Z2D97tY2m79zLpvly6r5Aulp9X
sf7bvT9lSZ6/nTy/jTy/lTzfyn7/du+TLP03IN+b7N4nmdnufZKl7R61a2D3yHlqwu5Rv8HuTQDt
Z0buMbZ7R2TM+cg5egZBiEWDHvGXYffuG1ddavfum1Bdk93T2K/F7t3J1mf3PsWib0cE1/8Vu/dW
lrZ7WMaEzXDh4MC62wK7Yat2w3huKoz/cJwGUyHTe8tFO0mT9C0fTqSK+5KxXCcRuU9gSb3cCfWS
0/WCaxgXrbJiH3Qr4JHhFyQ2Jz5v7nmqK+ZVwP2QdP9SC/+odPFcDBtsUtjyOVvOknGnIi/5w8fW
ISZMFvfy7m2jLS0XQNHEB4wQNl0+umu2mhXcai1GyyT/aPnCs/LEnX+JDDSvU3f+Qbvx6aScDJ9P
wmBd72eIHwzn35K4z2ZxPTbux+bYxucHIq43kLA75Lsbpfw49yDOFhQckjkDbhtHn8jBaraVsx9H
4WwsPJeC99VGXbFSW8VHP7+Dlwtxxgesf4e147BGHdZ7f4HFZX4UxlNQZvF7s9R59Lkkzqujd2e+
jlfRS4hMYPMeRfywlxrauYJf9fDUK4kBmyTFH4NpPaX1ckKmjesZ2M355NuKGJfSMMtzXXeuWN47
ZTnlZA3UkKxX1C4DHl/MwQzrO2BdSKbrVpeVx5UiZvEexfW/6L+zZsfzENwujn7+YHycY2RngGY5
TXNAozmwBppK3yeqO5Z9yLOIORdpT+ZFEU+EoH/jLPm+hvXlZUy92/otarjA89PIMzhkXdN2226o
sIzTvpelbS/UzYJIlKwRFLRa+bQ+Y6D1txm0BD3HrsOdXPp5Iab94Z2yxWMvVjFOYsMvp1Cl2ha6
nnCc2OWzpTvPYtsWnX1NDp6QaeI5AXkHagHvoN0E9lDcUY6nVuaWc1EX/iFJa55nk5jM9YTJ03Mx
od91KCbnSvecNWAi76Et4L2w68HkS11icqAnTK7IxQTti46JvN+6cN4aMLmCJfcIrReTu1bDRM6v
6fd4re/cohsQmwLBNp5Twzt8ns3Wd24RzkFBPyHr3CLaH+jm3KJ/JP71nluE++UKznIjJN+suDyj
d0fn9JfPLIkDBor1OYI97Cey1LlRyLNJfF93nVYjGaPxNIVh2f8skDM1Cm692myo63ZB/3/l7pc1
Wa9kmu3sVKvwocyxAnepXbMpP9H+x68t8eUEw3h52gBp4VwSh/AF6MbJ86kJ/w2z7KInzBP/k1S/
kO+fYrkcZ6ozZfFhqybZ6rKNCtlE+goMe7uTrXzlLYpsqv86KRuV9QwiK3xv7EVWnn4NsubiaJT1
oRquYlirCbuarGMEV5xS6QY/UPPehMYIjEmg73oywQj6QP/JBrfoepCzyoQed2qYwzfeXjCXn56P
CeZfNcgqvmuvEXcNv9HDEj/8Dr5aG/CVhAfVuwKy9Et3/ZyJDxh0h2/xa82rLN03kPR5un+NxXZV
0Z3Lwkjcden4IdQx2uNi2dweFjsH1qyjkC2iUZE04nT5+bLl9lsUmVU/yBzbKCJjqTPXs4ycRpcy
nrSi4qr6FRmxvwGWtOX6lt+oe1LEdD/NHIeXkbERw50u2d+jA9uHr5qOOh8Eaw8nfd9rWBBBwUh+
u/yCpCKOPoz7faZxJplTHcSvIDK9SFsIDnaqriM4zRMZRpJ5cspDlL3vMtKG+00OWdDBOOocuAh0
g47naHPgYzBnR74fje0n/rwzub7O4r5Ds82xc+3iNMVOzacOzwyuXaPqBlaH7guUOP4bTo0NkTyM
+9MvYUl/egTmy7zgmoo8sETrY4uzf8D9RSKHnH/vRIecLJNnkifYdzxRuiclYcPjHa/qNio2i9xl
gsVGWKJxUSJbPCdM7mYbezJL5r3Ajzc9o79D/MYzsYODlWDJBpSV+8S2KhjzGGS+IcH2J5KSeaxy
JcGWri35D+n+Srq/lnFOjPHk/CIw4QHdmD/FAvfAGXW7uukuVUG15HZxiPtAVbeDHQsiJoWInr+T
6Poz1NVYjh5DdKVl5rfSvX8NZQZIv4yly8+kdC3Wffm5e5WyQmyJKCumNTe5GHsN329HGE/PJRib
7yuHuMlpxsJrrLM/GzoiecwbsH40wXoz1FmRzxXfbyf5Noo4M2/RdpLzp/LyxqQzjHMGSXnIs1t3
IyYdN7Jbrmrz03bLrWfbrZ9LDubyNs/M5e130j3Kei9ve6W7j3Vf3r7B8ssbmZMc6xB/9+XNbQK0
+l0M4wq2PJIR018gphtMmM4xs736f9L9T+ninU3b4jIGoLIw604fXONzhnTxruAdgGcQtjia8H9Z
/Cf7ETPKoxFXco+uwJX4Rb78cy6mWIcXi3PFftXhX4xIFvFcTRbWUbvrNrEG62Wa4p9Xt/W62k2Z
ovX3n1ncJnZ4zeSALE7TNlGfx+sk9ZeeZyD1/xWWNWP9vTmlP+93cHKEVzy3J8uKuPsMXMzbB+fV
bXgUc3mJntB3fff2D35rHl5IVy+rU9Kdlu6MjHOSqe5HbsxF6h9/8xrU5BXftYAv4Y3l85vSP8xl
vCPCn+aPscwPEn+H+Gm+456ujHwfg29f31Lz3WrwHm0LOvIkLtCabDTdwG7BzWZiOiwk5Z7TGoB+
3bcJv9ObnRY9S5ePW8aiU1kLF0xI98Gs4MACjQJ3D7PC829hik0cw8/54owUEKx8YL++Dhj68T/W
8hTK9H3qeG1LQfPvYFuuIPfPbdkj/QPIa7pYzOR1/NdvYgqvrc+9T+Gl+newrQ+8QOV1O+qq2CBe
5RZ7tEETSR3cJuGLlitw/zzxy7If18k/YrKysmjPG2kLNt4TlQ0wUUWWPCv13lRf8+wV/9syTZ4v
TvDJtGOrlGdhx77JkvLMTQGAOodLeCHeNNPtGHZ9I3yZMcyE729w5UgE2+9+g6tMYpsP3+K/ycf8
Iat5dfIdgtrCZzCDLST9E7I2qjAi3U3S3SzdUenimYlnrmob7QWbWEl4WHY7jnwfy7lTt5nw2/Op
x5LwLd7xb7hOJAAXfiQcyvr17JR7iC6xrT2Hqd+zzmPqt5zHJnjHNhX1z9Ib7O9tKIcmy1yODRda
E3sugxVE9LJI7rveAvJ9K/ELm/6dxG+030PE31H9W+Acg+8mPLf85XhcrOI4n5Url9D/HZbsNzTV
Dyb7uaRurMvWj0hbD5mK9n4L2Puaax+0l1ym2X1uP7b8Wkp/iXwPeBxlyXjrBHPbINoDMib7vbQH
67P/WfZ8ruc+5URib7BPKe35b0bmiV+3K3/AkjI1Km04z/N4oKjbbWpb8ux2Rh3oepz4HcSoHg0T
9TtdjHsegoNwMhJ5Kw9KInpEGN2LEN2CYRST1xJMxgATTkasCSPrwiYkJpiX0PfeI105hmE4hhH7
FULH92BtFxMLTuMBEcEL7RddezV0G7FNZNwpzuQBd1KGbRXruaKBUhiNlIx5QeYaRf/1e4lf2KPv
5+fNVuD5LyRvdOPQjW3gmG49hY295p2iPiR9oBOkzYDcAZsB305/wH8/5L8fyTiXp2yIv+CFLavj
e3UGsnj1xQYLm67jLXoOF6BRr0Sffyv1tr/gBixwfTs4CMvmHC0E5QM4H050nmfbzpkn/ksZO+6F
xK/tb9v6HOn9EVnzVTTbrstgPoT3ay/7huzjDpA+LumrKzYN+b5RtU2i3kB+RjbPaJe2wrf33zIm
7g5WbNXoTz5JdOC2auw3l4hfpHts76bWSJfY11y6ZjuaTZfY1ly6s2ukS+pbLt39a6T7sI+ertKF
dgR+Sdkai9ob4/sdmhz4fo/5/dZPZMk9t0a59713RJUbxijw0+U2v98hyij8dLmNenK51fex3Aey
5f4vk9wzb/+xJvc9rxO/lNzG9zuEXYKfLrdRT5Bb0TOWu1RUBF9V7ke+4fOq3EAPf1Ru8/sdGfrs
MevD5U7rk/WdTui00A4t2azGtl5vh8kZyKDrXbyhWwzca8g7pe2U9mtwL0mH7dOPWX57BO0C6VNv
/Q+WnN+Msq6njYLkpG9+zOctqA3/Mcu1MSl70pd5DHP9StUlvR+bU8ZT5bmvcyDu9EKxb/Ow975P
ZoWxj0z7g5ujPjL0CJVvKXQuVu//ddNHJv2yrvvI30dMnOBwswU3rUzFS01lv9NwV5+Iq8gdrRvE
U/qiYYOOwRDBYILoerV0D0q3Jl2fxX261Py/4R75uO9bS3Qcuo30SegeBi/BdXg80scKwmTNv3H+
XjtDQuYlmzS8N61lAT1gogzOj4AvunB+A3zthLIL5x/AenMrOlMiIPS3/rd4d2aAhlTKN3onOW9O
6rsNz3iW/tHbiR/XbP2CJWdbYLzPNxaT+ywSOZZIPqIcS4Hr1tcjx4BBDnomKU+zbXdyRJ4qS9mA
Sbl7TPQ1+yZMdqrpzJiUDZiUu8cka+8AlWMXSYeYlHVMorM2VEzEOxUT2Ktyp3iv6mbCANZjjZv5
qDpHfBSd8/igjqOgi6wTFjm/gPLfrvNfaF97LRlXDQN/7R1Nn1eu4zpcwZvlonhyre5BUY9DKw7M
sp2c3zb4VvspFp0rRPP4kQRXnifbLtL4RfsmVrz6wVq87nI78gcTYpHAVWR4mpZn+L6qYYnvW1Lm
HWrebzsi3x+nvX+pfL9Te/8G+Z7uWQLdHyP90Tq1Fd9aTPbCwABgUnsHbRCuuZb2cds7pcywHgfk
gvWH9/Af9nG5rts+jBOUjL1pXsUf2rQCygC/TcmGxaYduPUW22NXq4Eb8nx2a7WQ7Qm9a1357DT8
Ju/LQSfPb1TdGoPMK4r/JfG/LP5Pif/TTFwBIe5pEJcpiBsPxLUE4u6AaF6gKN2SdMvSnZLutHQx
/qx090t3TroHmDhgUpy6KI4iFOfziSNCxTmXuB2rGD+VWNDioVUXVoxVWoebLgvcJSZOzOFqO41G
DXqtkeZuHbq2ls8TN6rM1Kf1LMd2ll0L4Io9nIL2JnRbIavSuNVU3CqNW3cPteT9WeItg0V/YbvZ
rB1mzWW7XuWZIQlAJPncrnuLnlsVszXhsh3Ix+VrheN7TtDoNHjLK7S1anbLrTuHrXoYJWiHTbde
ZfWO7/oSgOTZqtu+GzJYlx8yO/AnQ9+xvCoLl3kMjpugGCUKPb/JURNXbXHpg+okpDW8XmwEvt0y
BPi8C2Mtckotu8UHLmGjXa9aVdtjcbENk0fLXlz06l7rsBCr3rBaHhfFq8cKRbLBMKkN+kp/tJsR
1Yqu1bSK8VP0PrDrS9yJUsioy4fFPwqIJTTweT2C/aKiaag2fBsOhow7idzCc3mh6RAXK1WDClQm
oISlUGR8tCHRCyvtcgUU4MHXtL3gIOMFAvZSGHca7yFvRRb4C55l1zw7epJa+KFHE1V9Gy5Wcxq8
YggLIMJF8qbf5nU7Lm/gK6Ov4zgkTPimFN+04ptRfLOKbz/69kQ37UTM7TD0lup4ipXu58q03NTL
yIgRtOFknkUnnJRlwIJiby9B5apFu06ShcCicCZeu7ZiHw6hIU7eLTQaLfWNz8tXUp/Ie/uQ8X1g
+02L207eWnVE0RR6J+G8PaZFVl8GHJUpknkcP5oHNHdobtC8oDlB82E/eZ4jzwfwGTZut7l9aLQD
hyIFlY7bYEuUY/W1EYNGXVExfo95lKThRTOECHyYaa141day8ITL3iIvptBcykaKVrW46FbgLKik
QkTVFE4LQ33EYJWnjgatUbKoAEZxF73FBs+rpthAfogYDlE3ybZU4ffFiWsLbRgmRS9aNbjMS4nD
X7XUV62wET3wBqYePQXVSiMMKjVfEloJVH+yR5WPytqhKwnpbwEqab1cv9FyrXj/1J7YkGJVg+1R
sKZfIiP8sH5e+hc8Wqfg7gOY9xHmhCDs27xtscOD6iv44t4+BIekyAxi9bZveQs8Q+vVxkoovI3E
C1DDR3or2nUPxgioQKyaXXcxi0RnlD/btZYruobitjrGzX4I+7e5C7f/gZhRwXFAON5ULXtLyxFl
eBNWyQs5H2etNFkHomIVuIZ4BImwXCxapcpch7OpW4BuR0x9CUsqEIcWqFmbmipavK/gNZdludgD
MWT55PUXuhDCFnC7xe1Yx1XfMrm4nxuretgIQsYtgOh6tAOXLYNB4FB4/DXnwLDDEnVoksxaXrFa
cFSvBYnjVq3E9qjEsfinkkWVOvWaC2oH0Nbugbaad0Tq0EMRNDqBuxgbtrjMwBl3YIzVN3h42h54
0ERohwsQBCGSmphIIMZP+GWjticKFCQWeIMXXxQrPDJreWvLUbbCFm8llnih8OrQ9IfOsu+14BxO
EYdISNttFBWKmSyJHbFTpBMbWtEGVbx6BY6TgPiygwaPAseo+sbll/ptpwWi1Ror9K0oByGvzqx1
qBIVigAfnEaNt1+LbZ6jHm+TcOQIfSXOqVVtQDbZXEvZe5UcoLxDhypotWVLBORjNbFYXAvX5SZv
ebUW1oXD3+YWJJnyAjGXgganpYXATg1D+rpSnkhyNQDrot3m1kzMbMdB9YYQMGr/IVXUcos1c6li
12n5tM3XQpxltUNsXVTUX5T0F+W0kNB8CE2SIIm541d5SCsgItnVjl134CBRoQDtF4r8E/avYVdZ
tFlGU0hs00ngcxZ409ix1TfQJ5GtJcWfd6mbtgN1Nn4tv/KqCMHMa2zuki+/iQg8iHd2uQbLK8lb
EDtq52Oe3OBYxEwlXBsrkTVKvbHs6tVtYKgQEh0JUQai4Qlhr+XNVJKIW35IAobK4002NATYjYWc
l881e4GrjHWIW4C2DwaW16uo1cJM4SZ2aYlbnHDFaznLFVF5g2al3mjxyug2KzU4xgI6JDgY4P2R
Cu/kV2o4EKiI+SDhX66W4jB4piFlElImIWjexSgvBFYhDAUr2HDwJlIcVAzvbG4b4cBv/k4cyf0/
UEsDBBQAAAAIAAAAIVyB6nuaVwAAAF4AAAAQAAAAZmlsZXMvYm9hcmQuanNvbqtWys1PSc1RsqpW
ykxRslIqyk/OTs7ILNApyjY2NbPQLc9PrkxKLdItNlLSUcpLzE0FqgmCqlEI8gapUQj3d450cg1S
CDZS8HMMVqrVUcpJBZoVHVsLAFBLAwQUAAAACAAAACFc7tXXShkBAAAyAQAAFwAAAGZpbGVzL3My
LXJ0Yy1maXJzdC5jb25mLY+xSsNQFIb3PMWhndPEilJc62CHglQXJ7mmKRaTBpIouKViYyqxOhSF
WKQRBV1qglZrmrdp7k2c8greCxn/c/i/850y7FW3IJu9w85Bs7axuZ7HDpkM0/GchNPUu8T2Tzbz
ycM3ie7yeIgHThKNQD+piTXYbTbq0NqvA/l8w7abxy65fsZOALopiVwZ8EuYfb3SLuWkoyAL/Tz2
6I4/PlfZKcBXEZ1DSUBKFxmyAY1tEKGnmYDOUFdBR4pcotQ/yyqoazQxsD0g0wUZ/yaLKFkWOlS8
RVXcj+zGX1l9MmJP4P4kmwdM/PaeiqysC1Z/fCJLj7moIMimJKha+1SRDV7RULvSFowqzyw7Xd0w
K5LW63A0HhbS3D9QSwMEFAAAAAgAAAAhXNIoZAZjAgAALgMAABkAAABmaWxlcy9zY3NpLXJlc2Nh
bi5zZXJ2aWNlhZLPSxtBFMfv+1c80oJtYV3w2LBCrR68Ni09SCib3RczsDsTdmbFgIeoTU1iYm1R
6m+wVSiKYKmVNYn2f6k7m+Tkv9DZpHgohTLLHN5+ee/7Pt+ZeUWJyGqTyG2fFAVh1MyMgUco8Sz3
KfiqblHIPM9MQy7gyIFRG8ESkGNMwCPKgKOb1wtouY+1ByDfn8RrH6PwKGpfRq3Vu85O96wGgYNz
ENfr3d2t+GAnCm/kSiveP74tL/Z+XMq9r8AF861ZhHivKeuHIHzivVEWBERXq7LWvC0vqd69n9v9
lUYUNpMJ7XZ0vdlbOYnfVru7oax8l81NWVmGX+UN9UF/6UvU2h3W5LeDqLU21MpG5a7TiC8Wu7Xq
sJk821IOkgnP8gJ902W25ep5PiosfxYF8BIX6Dl6soPOUQgXRzn6c8RGbQLzzEfz3u79j0nMW4Er
JrGI1EFqE+QmZZo2kxkKstrLUhFNRpEXmFC79cvrUGBcgHy3LSvHihvaBQYpHdRJwTgYyodhuxbn
Brc5eZOIjeR6YgwSUjvIxlW/0pTV8wR/eBK1j6OwPuwaf7pUQ6LOTu/zKeQsXgBZPYqr62B5OTIb
sICrpB3ioy0SPJsX8f6h/HAdtY/ijRvZWVbFKCyr+PrL13HtNMFWPU+YTc2jnVGkhGnkCDUGrXUb
RhQXKACh//OdBofBDOgIqYeFFGRhYQFsRgWhAabhLwYDydi4oZIwaOC6iVj4idBRJNPAXcQijKWh
qAwVfZbDf6lHtBfoWYQO4p6aJ8IsIVfRTFMuLNfNaq8tKtCZKJmeipDo6tX7fx6D9htQSwMEFAAA
AAgAAAAhXHvhdK99FQAAKjcAABMAAABmaWxlcy9zMi1mYW4taGRkLnNo1TtrU1tHlt/5FR1ZjhBe
WYgZshkYuYrBeLwVB7aMMt5Zx6uSpYtRWa9IAmwwUyIxIAECPzBgHuZhiF+ER+wYkMBUzU9x1FfS
p/yFPae770u62DOeqq1aVSrc27f7nNPn3ee0T33mvB6MOBPdNadIosHR5Ys4ugOBs4lu8j41Df+R
zgZy8fz5M53RVlLcStGJGXn/hTz57LfDdHF6F76Wn07KmVE+SCeG6Vam9HT4t8MJOn4sZ8bl6YPf
DjMAuzw6Kq/s0fvP5cVlXKjDlQyGpTihI6/p1jyALefnSlvrpJEkYOWvqe/p1Es68pjE+sK4ghTn
7xJ/T9ybSPqSEuAB2IX9bHFthwSS139NDfEXOjIsr+yXX+zSsed8ECgp5POFo0ckGQ/GSPF7IGxB
ntwobq3Ks28BiTw2VszfL+RG5MVNvilE1R+NSIACH8PRgESKR1skEEz4roekABDrOttw1gVU/Lnj
L96LHZfOu+ElA++F46XS9hC9N1HYTyH4dB4xLGbgtbCP+ymlhmFvABkhNPx2OM/2A2yaQFS18urT
fyPluTRNHdpJaXwDNkAXn9OjhzSTRXl4W7+5/Jc2nM4E8VxO78EGS8ejxB+NdAka9tfo4Q904Qnd
25J/PoZZHCNhOF2ETo0V8hsAEObCYraS0HuTpdQQx1zIZ+nU94X9SQ6DpteZhCaKC3Mgb5pdBZKI
Ottx8a+dHlI4GC/sj8GWOQsZusLhPOy7uPCGDi3CEnn2GWwPkc7syAs/F3PHxZ8yhdwkSm56WX6U
BjKLkzs4k32FtXRqjmZfl0ezxa1ZXDi7Ul5MFXI5urdB0yvEGe/hisGYqPC1/uwfgK/l6XmQNWwC
9YNNQvknCN0+KB/dA+590UDe3/2BlH7ZKx1tEif593r23lh/Gl8a2cuXX+LLl/wLHX5eTi0rPF6X
l1ZR9dNvS3vb9N1dtmMu+GL+LvIp9yNXNjShwrtndO0JHVshnR2tXsYxzlwghGtA6fgIPhc3Nwv7
GZqepT/NEVwIHCscZTlShkJZ764nyO0UmmZhP1fMbZfn3spr22iC2deMDV9qoob9l1aBthwyKSEl
iaOnprWj/YLbYh3obLjQ0u7FtyaHU0r6nTobRd0YtNRcJY4uYrHiHAu5Rj7/nJxVXmtqkCKmlgyY
8tLk+KKhvr6+yQWMxb8NwFP8+3tgJ/5tBLDqXsRCfG5y4DL4qGo7flVfmhy/b+TgGhmY35HGRgUc
TlLAKc8GcB3tl/7qvdzhafH8R0d7yyVlXsVwk8Oln9/Z4mkxzMQBbU57h/dKy1cqkeJV+975dctl
j/dCy6VLf2pp/UqZZhzlszuBAM5DfABZgHbrZcH0BOZd6vgzzoI/MKfXF3eGojf08+AVcV9p9Vzy
KjLW3lQZd/f5kyEnLBJCBt0i4PBWNwv5t+Ac6ZYw5eJPM8VHG9ycQFvBn5W28+jcOUwk9ptODQd/
VygLXtdjcuAWehKICzAxHHQrLY+ty9tT8ngW3CPoKd16gp7z+FVx+FnN+bYLbZe9ng4vA45YjCOM
c6TiB06AuAV81dOXtl6AIdWoDhtAKc+mQKoBqqAwFtyI9krxSDSuCwoT5aFjOpxFv8miEJ2agB3V
dFxpb7uM6NhDtVijfREpXon/FCntDKEnxIg7zxgIjighhbq4CMCpg+eUZzfo8SydzMtjMygRcBB8
CHYKRMJKRT8wVtKpbaCHph+D02CuE13FSFb7srPLQweGlvwSji+sCBTru6U3G/Rolz7MKnlABr1C
ANxAbSAYj/jCEjyCTlrswkPA174Tvt65Q1CJKzkBdP7rMANSrzPSEwrV1AC4WjsZqEF+xuLBSLKL
2E4nyOnEtxEbA4Ju13bm9AVy2mMDGBZrnYWcOyeAkoZzKiwEnoz3SAxUsIsId8imCboAXp+fOPzk
jyesl/zdUVIPaBw3kuSLxsbffUGuNZNktxSpUYSe9AVDxBEh4LEUIIKas8lwzAgRkIZ7VTL492rE
DHRXsGYQVcOQSUWjoWDkBoGJQT+kU+nk7ZgE4esVgRko265gJOCFZ5WDXajrJBghzsTthNMf8iUS
TqA+HvaFnAKal0OrayaBqLop4FUcKAs4EYMQFDicZDAi+Ml27rbW+n1J3TzdJuzqNL8vgTJPWoAO
dRB/dUBp3Z26C+z/sM86u07iXNwBSzOJS8meeITUk+ZmdbmU8PnZSwAzPnwQs1ycaywIs2gO5kSn
ZuRMCvI54o/1OBNRvzOZ8AX8pLibZxkj8lZeTJVfzUFiBFyVt1/J9+/KO1NseaYmLvkCXlimcjXs
ttlU9vafwF7x14sYTJnb70xKqAAfY27/pzEX9gpsBbLh/2y/8BfYAkzW8ZHNtKvYTVmMv149NVKF
WttNNyAo60XKiM12p+7qZ/WOPziuGdEZ0QBn+mFNWDDlKl+PticG0YDc1l6j6CuVZiDc5IBYyhQB
sl+0HAj+pDj9i5y7J6eG0DcHYr54mDhaCWb6yxul7TUQfOvFttavyH92XGm7TL7uON+mZI1ZiJ0Q
U+lEjp9OMLWFaJKIgblBICAlFmBqwBt6Y9E+Ka4qij8aDvsiAeLoJQKjzhk0nPvchbscUDfQE7kZ
AXiwC03rm8kgA5UACWhUWxgYq6vCYYG/I7YWx3/biM3n6LdxNRGCSBhUpC4RkiSg/4bO6JQh5KJO
Eeog/kcC12/DTG0qH6qc6fMng70STlRn8qHKicFAiE/TJuJQ5TS7pqXVPFJmMg1iwi4dP6ZLs3jg
mdum934EsdDhDZB2vVt5XIBhiKVy5iHN7siTD8qP1+nkMkRMevC2dDwN2T14EJSjLxAOJlU5BtwW
ZuHXQ1H/TWR7jdDWAPNRXFs1OWIQ/mkOEgG9JF2KJFkoslhNclgL5CsWkGlliInrHO13PVKP5IxH
IScLRiO+0Al+ATHEVXhG8jo7zzvLS0/kxZy8tlMLoNynE3ZhOvEmR3vLoKWaaohHZsRjWn0i2TGg
G50nhJmbPOoFPuzG4rFqP2Zx9iSuW3Rq+k3nn4iceUF3H4GkDRyu8mwWpy/pw7VNJk6vQrGAI5AB
ol3jnkj54Ts4Ip4IXnVbgi+KuQqvs7opjt0iAL3kzIZBcoawGomGCQbeDcN3+IiVj8k1+ZdxcEal
Z0PyzCik9XT9za+pCSzJ7L8o5l7Sd+O/prK8TlPMP5SfLMrT71iVwcNjF5x6ncUXOZiB52j8cLmt
pbOjHb5Gb2I+imYOfyPgP9XwBjqvajuDpYQ4bb3bhiv4aMTrC4Xc4Jzgoc93U8JHQ1TUkg5uM4lA
VQyUdLZTFT1ARdzWgcCpU3XOQXVQNUxcKUFkMCZrVUA4ldbaWvYAjHbZNZWL9TGPKly2gFilkbG+
Ko0Uvu+O4i7thq98c9xCxLFSM0MIXx8NtQpHOdn4WEF4r8JnhdddyGv0DTyTc3b3haMR/n9LHQvX
Lm8wEutJGiQgpIA77zpJCvi7pTqfrn8g6utYd+ufifwK227xcF//AYJAMW4ZBq6DBt/UNEdJC/AH
R6ufVzHzY9yA89Q0WFl55EFxKSVnsnAeI4mwL56Egxoeqw7e0sMcTb/FdF5IGawXVpTGN7Cgx8y0
ACOvxmk6j1Wc0RxPEOj0OkBV0fLTRj9PX9SzRnUJoUIz1GRBIaoyXahwsPi7DeJRp2t0E0eLkiQw
S9GnCd9WKewd4uu7SWxOD+iKFIfTflzytkqhRLAncaclGO8KRfu8Fd+cZAB0rzbodjUH/+huv9Ac
PHPGDhuvtQbJ34jzf66CyK+dsTrBqTAPS6xBEPmtYHJw0GY3U5eB25i1VRob/lQVumbmyfEH45ih
1t4mdcRVX19vr0pyDcomfDbXOUdEEZOZwn1aRsrlHxFzKqTG3as13GzwrdGb3KilkAixzGdp1iB0
SLgEGJe+w3ET2ApE5p9sih3wiAO6TIefq7rsLBzeLy6ucCXHpGk0A9kyqDTAwSImzU3TowflhbeC
tIRkionFBaJg4uZVOBqBrBlNI71TOFyR7y7Tx88BEa9tY9V5c1Upk/IUe5um10k9RC/D+ZdXlXEh
i6a1PMDZyTm3qLhrpzcOriYk9Uohb7RLjWfoAd0WyNqasRfRK8FzAzyHet31aryK+YJxdFdWNsPg
KJPdEInw++nTTXWDzWBh4h2CU9OgTlPgGMaORo4b7EjWrTP9RFJRmpDiEQA9DH/4JAOTkQtYA9dv
qM8XSVZt6B/ZCpKikc68jxWBCZIGqo9S6r4t1UeSE87eam9EEfW4vLSh9EncXEhau4Sn6ti82H1S
yE3ypgkXOm8NYOnyxyHejZGXVun2AWgL6A867J3d0vYbeW6Sd0NKa6/k7FrpeBTzoPQMB4KDrNfC
D3N4RNg+kGefYccEtO6HIzpi3jdB1OywUEoNKY0I0TUBZRwb43XW8vSQ2iRRmnCsSUQKx1t0PVv8
/gC34ffF47e90ZuqCEH6XICgXar0rgr90EVAlbWqinWf/N0gfbX4/lENCOmDlE7i7KOqxmqG+wHR
Oz75Zyhh86ovl0SNUnNGGfBD+XzEh2dKIK+QWwepFV/ni/llFPrMTunpMG9JMnEv+HqSUawqsx5m
d58j4JMwDxAtSheKhpVpvdguVIUj0iKt/F51hEKPZ3pMD2M4lgLo/G0JiIJXmxIxn19qunatDonX
v7v1L05nzFaB0jxk3yHdkK8jfBc/78MZ1PZt3HbC4d+sNsLZp1RIRC2fmSGocmnv/m/YAcyArRXH
NyHVKW0Pydkt9NL5PNpg+h7mP9nXxa1ZPl9pVL6/v0K0fgHhzQCQSfnnRSxOm3UO6NYP2CFcTNGp
7fLSCg8FhXdLpV9mSE8EEn16D0vzpeOF4vNxeObHHkS1SuBwAf42QOSxDcKrDOLTGuHzS6vP0QtB
9qeT/dnYbWxbT89DXCLsRXQAMABNHJSHs/T+USG/XlqdwMVT92AeUMn6ld1SKIQUcJXh8Lw9MVVv
eNjXVId3VbQqOCYEtVijrZrhiEhwCAknic3R0EgSEvizQMJmSLdNztd6i9TO5/o8krHIJJFEgrSP
wYSDMxAM+LueoJQ0GIuOiH+AAB322I04HDRNMPMPDqwjaXi+BWHYzGYbsOj9DRdDtC+S0FmuxWrs
NRlqIBXe1NzKDZNEclqreQm7IUfltnQH/cEdm81eVStQ884KnUH6E1LSy/pIuoaHpFVaWeepqiOh
GLSwb9wwruLO2mXmqytdgIs3KMzBqw0TsXGXYbdsE3aCrSmL3mHzJhuPiGBd6OncBp7x4CsvbtLD
R/LDSe7gxdFpBB2BdkvEok/dsXdmJxyhuroCGyeBmOCjhyn6bFyeyGA/4AzLaXlOsPNDObVsqS4g
/gvxS20tFnIP5JkN7bZJhucw8gT4yQk6skezb3htCW+PGK+w/JrKKrdYwAczLopQh/1Ltk2ee2jY
5KE1yDIAhRRRGpqij7mzixtXrlGIZo8j7IuR0uhLureL3pddfCjsvzTc0Snsr5feHUBolReOYRLD
OMN9PGRPQLW446O0TthVG9iv1lNF3iv3drAG5Y+DJy8cL4Hnx4sWOJilY3AaWOCKUMw/Fno0+1a9
ISScrrJTrN1m90tHR046tAhpJagN37tu52pWVjqeA5icEUg5AGF9GL2jYN54oPU8O3Uyw2897+bu
GVto9ipXwLJua+11MAzRxmw9LwpGn9wHwkjQf9LZE6GGeG2n3+L0g5nWmVVwkJKQvqWpo7Ci/FpR
LcYerP4IUF0YMD0U9EPaymouStJjyAjZA1gT8rw7GgoYfLPSvDfzytxb+bt9kRtSoKrDZq1VhWjY
QyVH+1iPClXy5CO9RWtm8YnGOAukKbpcUbTTioeCJco8ZMw5c4BsvdiUxSqeiEFK/SAIY1ot1FPM
Vk6MzO2aX2OYV+biTYPsI35nrfp2AxHaSFTz1pt+xlJVy0amx6WQBMT+vxSkcA4fk6OY9n8nRuG7
VEmqTkwvSO7M+CHHKD9TWYV9Qa3zD86a+Vb5aUpe3qDHw+XVvDz9Dg+rkG3jNcJ5ujUEaTf4dMjF
WSB+jN7/YFmcix9MGNJAeWyNnZmUNFPLviqyQjWt4VO0KvctiAKGXFGbiXG+ho1VO+EBJfy/pFP3
i5M7nCtVlyEwu5A3V0t7r+Gwb2kW6BQX9XXLf6mJVet5Z9h3S8k2zG986HMgWGssZWMdktGkghE3
ddgdq3mMCwK/y1DovqoA0x3gByoguevRarngGUx58pkKTdmN4ls5yzo7WkWjDW8p2IVe8KYOKzK6
ee3ZY1E7Ou0dnjbFMsUutYKeIeVjVUS7bpGxksjKiIamLabCdj0Wopb/5NkV7KQ/2jH2btnTpZZO
j/cS9pHYk0d96hRVOu0GD7tpZ3YcwnNxXEASYAQMdsFHrDsp49XxYoDDEAVpo+AVQqtaGIa1npPX
ej62tvPktZ0maytvJaOz11XR0JpHX8pvjsj7kQeE3xXjlTm0mYmMeq9XubCbVq8Xi3M+u+aLiayC
UVSoOScMJerPiFLp0n0XTx6LSfuCmzbDT/d+plNz6tVaRQiDToWlg8T8YvVJF6gtBkzVClbZD4A/
wnXq7/DO8xu6eElk9Tk2axkGyCrLj7Mwp/TjUOFospCbfJ9aLOyPYYFk9amoTDvUe7/vU0tYUuTQ
eVmRKFeZjx8Xn2VLb94Ul1J0f19ODSl943Rj/d++YLeYYYeQC4vL0YfzpbVX5O+7LrYccnNIpeXM
Qzl9j9S/H5nGq+JZiC303jZkypj9ItYrLe0egyFhXALqqs2IzbTWKlV0ZRr7w/mt65IKTVC2WdWu
QGAwGEoqStBZjRB/nouAUpS5dVP1SCudcwUJnotVyBndOGatrfVc1EnDbjclQts9x2/4qOsZiUdD
O6RqnZiE42C1jBFsoL3tihc1l2mi8lItGhit5pS21iAfNteiFXx18tEQ6NmrwjEuM+PwKfXG+zzX
d55JcJWnk8t6ZVdub6tpJ9iq+LcJ+2OoofdHKhVHR4lOSS7pTjPCdaiyNZxRtMaqKmjh9jVqThC2
jpccp14aAmulxPFXSTVr6nA1ZzRzRVBnGNYJa2BLWB6gWwHvQqt0V2yUeAyJLIvD1SrxqY091tXD
YkH6FeSJ4s74i1zpaNNE20w01aD87JrdB9t+aQj9JBAP9krYImMO29AJJIKuinYg92miI/hPS+1T
RKXEALAIfb6oq06Z5YsOl12zX1jwzWUL+cytYasQGkyrPFPziec+hO2k6KnOJoiYRXkGDriOcYz9
Iw12q4s4GZvZv2VgA8o/fvC0DaoHiirhqnjwsGigjvAL5sYwyxNVk9CKfwwXutU73QZ3pIrTIriC
ceDcx7M3cboQx6Ca/wVQSwMEFAAAAAgAAAAhXJSletqYAAAAtwAAABgAAABmaWxlcy9zMi1mYW4t
aGRkLnNlcnZpY2UdjTEPgjAQRvf7FTdqFGpIHDsYMXFyKU6EAcshDdgj7WH031tZvum979V376SB
kqINbhbHXpsC+9ajZS+BJ9xcyxJ3aPi83SN7wjiw4EwBxb3WtSOceqGgJ7btlPUxlzY8SQBqQ+Ht
LDVQfWfSyf7LcPmQNYkRrZYY1Kqp+HBexSJL7WzoujwOUKUAL7KihqwuDnBLb/oIP1BLAwQUAAAA
CAAAACFckaYQL4sAAAChAAAAFgAAAGZpbGVzL3MyLWZhbi1oZGQudGltZXIVjTEPgjAQRvf7FR11
gCgJg0MHiIuTAxoH0qE5Tm1SrqR3kvDvpeN7X/K+8clBHVxJMIdFQ2I7NObt2WBizSka8fMSKZtD
a+QIMD7CTNnBnfuUdCC0l9MOJdOhhpWKaqFD/GWPW6GzQJmtNNUerr7TVAvlNSDtuRuL+hgdvDwr
Tf1mtRxIrT5/SOEPUEsDBBQAAAAIAAAAIVxSjxvUdwAAAIsAAAAZAAAAZmlsZXMvZm5FbnYucmVm
ZXJlbmNlLnR4dB3KSQ7DIAxA0T13IRWJQrPhCD0EOCZBDK6MmzY9fQfp794/kAP1JKczKhBJoY1c
9KWjAmqdCrpAsit8CXvPW3dQvRtne1NxlZi+zgQZ9nS/cJ5mu+gnwRmQdR81T8MqQWXkhuU/H7Wk
9nhrO5jlF5jxarVwquoDUEsDBBQAAAAIAAAAIVxBBXmP4gEAAJ4CAAAKAAAAUkVBRE1FLnR4dHWS
zW7TQBDH736KfQHbJBWhHDhw4MyFF4jXazBJ7Gh3G2hPplHSWnISS6ShSRyVpGr5EKQcSsmHC+9S
vBv35FdgnbSlqEIaaaWd//83o5khWVnLEySXC88BO5gthg7zaiCj3FMeggunLQKw1nbsVNnsrSTx
4AvYMsuA75+w9kk0cRbBAZ/5v51tNnbjwxrrfmStz1HYi+ZNNq7yls9aHd7ZieZnbHoW++cs+JaE
PQkAVbNtqupUU7ENC/CFWVZxYe1+bl1+ZcNNDWGZZGW8pggFABd1HxhmEZH/am6Imp3HuvKS2NZt
29/fVIgoVEu2viEyctHO64qupiAKZcPEhCrQtozb7jvJawjZJBSV9KtXJZCYMkYE5i2FIFwxIfoH
czd907ZhPbEqCn1NVwYxRN6eAkOnqfUREJOOh14S7q5IKzVGBsLIgmjpi+a1xV6XDw+T0Fscv+Ff
R/FxfdHvJKErSdFkFs2daLoLllbBa8TV82tB73LHuxyMeOCCAsIWKi6LVkpF09rYknNKZj0NmMk+
yMkUmyVRQXr67DHgjRGr1/j7CfOb8a8uHwzF5llrPwn7fO90tXYAy0D8xuNPPJiJ8+Cey999uDoJ
v8HdnytE2nX/lDeP4u8/RHd8cCSOSvoDUEsBAhQAFAAAAAgAAAAhXJyS+sePBQAAmAwAAA0AAAAA
AAAAAAAAAKQBAAAAAG1hbmlmZXN0Lmpzb25QSwECFAAUAAAACAAAACFc4sMzZxA/AABoJQEAHgAA
AAAAAAAAAAAApAG6BQAAZmlsZXMvcmszNTY4LXdvY3liZXItczItcjMuZHRiUEsBAhQAFAAAAAgA
AAAhXIHqe5pXAAAAXgAAABAAAAAAAAAAAAAAAKQBBkUAAGZpbGVzL2JvYXJkLmpzb25QSwECFAAU
AAAACAAAACFc7tXXShkBAAAyAQAAFwAAAAAAAAAAAAAApAGLRQAAZmlsZXMvczItcnRjLWZpcnN0
LmNvbmZQSwECFAAUAAAACAAAACFc0ihkBmMCAAAuAwAAGQAAAAAAAAAAAAAApAHZRgAAZmlsZXMv
c2NzaS1yZXNjYW4uc2VydmljZVBLAQIUABQAAAAIAAAAIVx74XSvfRUAACo3AAATAAAAAAAAAAAA
AACkAXNJAABmaWxlcy9zMi1mYW4taGRkLnNoUEsBAhQAFAAAAAgAAAAhXJSletqYAAAAtwAAABgA
AAAAAAAAAAAAAKQBIV8AAGZpbGVzL3MyLWZhbi1oZGQuc2VydmljZVBLAQIUABQAAAAIAAAAIVyR
phAviwAAAKEAAAAWAAAAAAAAAAAAAACkAe9fAABmaWxlcy9zMi1mYW4taGRkLnRpbWVyUEsBAhQA
FAAAAAgAAAAhXFKPG9R3AAAAiwAAABkAAAAAAAAAAAAAAKQBrmAAAGZpbGVzL2ZuRW52LnJlZmVy
ZW5jZS50eHRQSwECFAAUAAAACAAAACFcQQV5j+IBAACeAgAACgAAAAAAAAAAAAAApAFcYQAAUkVB
RE1FLnR4dFBLBQYAAAAACgAKAJsCAABmYwAAAAA=
