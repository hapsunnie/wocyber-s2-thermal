#!/bin/sh
#S2PKG:type=s2-base-pkg ver=1.0.4
# =============================================================================
# s2-base-pkg 基础包 1.0.4 —— 参考库落地 + 只读自检（不含自愈，自愈由 A/B/C 包负责）
#
# 参考库：/var/lib/s2-ref/s2-ref-base-1.0.4.zip   （唯一真源，444）
#   files/rk3568-wocyber-s2-r2.dtb        74788 B  sha256 db5c54bdd74c5ab02ff39d886b537846a91f3fe2241d4e7302e678f83e40a785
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
#   sudo bash s2-base-pkg-1.0.4.run             交互菜单（脚本窗口专用：不能带参数，所以无参即进菜单）
#   sudo bash s2-base-pkg-1.0.4.run --status    只读自检，退出码 0=全对 1=有偏差
#   sudo bash s2-base-pkg-1.0.4.run --apply     非交互安装/修复
#   sudo bash s2-base-pkg-1.0.4.run --uninstall      已禁用：基础包不可卸载，只提示升级/回退路径
#   sudo bash s2-base-pkg-1.0.4.run --with-guard 已移除（1.0.1 起）：守卫职责移交自愈 A/B/C，只打印迁移提示
#   bash s2-base-pkg-1.0.4.run --check          只验包体，不需要 root
# =============================================================================
set -u

VER='1.0.4'
LIB='/var/lib/s2-ref'
MIGMARK='/run/s2-heal-installing'                 # 安装窗口标记：自愈引擎看到它就让路

# 只删自己写的窗口标记（别人接管了就不动）
release_mark() {
  if [ -f "$MIGMARK" ] && [ "$(head -n 1 "$MIGMARK" 2>/dev/null)" = "$$" ]; then
    rm -f "$MIGMARK" 2>/dev/null || true
  fi
}
ZIPNAME='s2-ref-base-1.0.4.zip'
RUNNAME='s2-base-pkg-1.0.4.run'
ZIP_SHA256='4f6084422397b888b09c9a7f8fef4f795aa6628c19649da1ef3f33554755eb28'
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
  local rows act src dst mode sha key val unit cur ts bkd changed=0 boot_was_ro=0
  # 安装窗口：自愈引擎看到这个标记就让路，避免和本安装器并发写同一批落点。
  # 标记里写本进程 pid（自愈 2.0.2 起会先探 pid 是否还活着），
  # 被 kill -9 抓不到 trap 时也不会让引擎白等——属主一消失标记即视为陈旧。
  printf '%s\n' "$$" > "$MIGMARK" 2>/dev/null || true
  trap 'release_mark' EXIT INT TERM HUP
  ts="$(date +%Y%m%d-%H%M%S)"; bkd="$LIB/backup/$ts"
  mkdir -p "$bkd" || die '无法建备份目录'
  if findmnt -no OPTIONS /boot 2>/dev/null | grep -q 'ro'; then
    boot_was_ro=1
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
  if [ "$boot_was_ro" = 1 ]; then
    mount -o remount,ro /boot >/dev/null 2>&1 || warn '/boot 未能还原只读'
  fi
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
