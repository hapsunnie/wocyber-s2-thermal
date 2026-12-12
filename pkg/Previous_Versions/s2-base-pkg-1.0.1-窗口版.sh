#!/bin/sh
#S2PKG:type=s2-base-pkg ver=1.0.1
# =============================================================================
# s2-base-pkg 基础包 1.0.1 —— 参考库落地 + 只读自检（不含自愈，自愈由 A/B/C 包负责）
#
# 参考库：/var/lib/s2-ref/s2-ref-base-1.0.1.zip   （唯一真源，444）
#   files/rk3568-wocyber-s2-r2.dtb        74788 B  sha256 db5c54bdd74c5ab02ff39d886b537846a91f3fe2241d4e7302e678f83e40a785
#   files/board.json      94 B  sha256 2d28a64fca119aec8f09ab577082a452c066308db48f6c762fe04f4cd8b891c9
#   files/s2-rtc-first.conf        306 B  sha256 072d55318d3a0acd2dfa82a79e00d2a837dceaa8d58de0f47dfa7635e69d2f3d
#   files/scsi-rescan.service       800 B  sha256 7baf53121668653d09420847adabc772d9af787a41f3b097c723eaa8a75b3601
#   files/fnEnv.reference.txt  仅审计留档，永不参与部署
#   manifest.json        每项 action / dst / mode / sha256
#
# fnEnv.txt 特殊：只 setkey 改 fdtfile= 一行，绝不整文件覆盖
#   （kernelfile=vmlinuz-... 随 OTA 换内核，覆盖会直接让机器起不来）
#
# 用法：
#   sudo bash s2-base-pkg-1.0.1.run             交互菜单（脚本窗口专用：不能带参数，所以无参即进菜单）
#   sudo bash s2-base-pkg-1.0.1.run --status    只读自检，退出码 0=全对 1=有偏差
#   sudo bash s2-base-pkg-1.0.1.run --apply     非交互安装/修复
#   sudo bash s2-base-pkg-1.0.1.run --uninstall      已禁用：基础包不可卸载，只提示升级/回退路径
#   sudo bash s2-base-pkg-1.0.1.run --with-guard 已移除（1.0.1 起）：守卫职责移交自愈 A/B/C，只打印迁移提示
#   bash s2-base-pkg-1.0.1.run --check          只验包体，不需要 root
# =============================================================================
set -u

VER='1.0.1'
LIB='/var/lib/s2-ref'
ZIPNAME='s2-ref-base-1.0.1.zip'
RUNNAME='s2-base-pkg-1.0.1.run'
ZIP_SHA256='d2790a38a8893a6ffe8f6f9bf36fbc2e210b22f085a6dd53b4deae57915e2b7b'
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
   0) 退出               同 e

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
  printf '\n输入 m 返回菜单，e 结束：'
  if rdin; then
    case "${RDLINE:-}" in
      e|E|q|Q|0) say '结束'; exit 0 ;;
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
    printf '选择 [1/2/3/0]（m 重绘菜单，e 结束）: '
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
      0|e|E|q|Q) say '结束'; exit 0 ;;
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
