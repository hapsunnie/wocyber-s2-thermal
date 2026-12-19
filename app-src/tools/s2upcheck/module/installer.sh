#!/usr/bin/env bash
#S2PKG:type=patch ver=0.2.1 root=1
# =============================================================
# S2 硬件管家 · 「在线更新」补丁模块 0.2.1（s2upcheck）
#
# 走的是 hwctl 原生补丁模块通道（和 SATA 兼容 / USB 兼容 同一条路）：
#   装到 /etc/s2hwctl/patches.d/s2upcheck/ 后，框架下一次扫描就会在
#   首页「自定义」卡片里生成一张「在线更新」卡片，不用改代码、不用重启应用。
#
# 用法：
#   sudo bash s2upcheck-0.2.1.run              交互菜单（脚本窗口用这个）
#   sudo bash s2upcheck-0.2.1.run --install    安装/更新模块
#   sudo bash s2upcheck-0.2.1.run --status     只读现状
#   sudo bash s2upcheck-0.2.1.run --remove     移除模块（默认保留已升级的版本）
#   bash s2upcheck-0.2.1.run --check           只验包体（不需要 root）
# =============================================================
set -uo pipefail

PAYLOAD_SHA256='__PAYLOAD_SHA256__'
MARKER=$'\x23__S2_PAYLOAD_BELOW__'
RUN_SELF="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"
VER='0.2.1'

PATCH_ROOT="${S2_PATCH_DIR:-/etc/s2hwctl/patches.d}"
DST="$PATCH_ROOT/s2upcheck"
WORK="${S2_UPCHECK_DIR:-/var/lib/s2upcheck}"
CARD_OLD="/usr/local/share/s2-cards/update-check"
APP="${S2_APP_ROOT:-/vol1/@appcenter/s2hwctl}"

for c in tar sha256sum grep tail mktemp cut cp install mkdir rm cat; do
  command -v "$c" >/dev/null 2>&1 || { echo "❌ 缺少命令 $c"; exit 1; }
done

TMP="$(mktemp -d /tmp/s2upcheck.XXXXXX)"
cleanup() { [ -n "${TMP:-}" ] && rm -rf "$TMP"; }
trap cleanup EXIT

marker_line="$(grep -an "^${MARKER}$" "$RUN_SELF" | head -n1 | cut -d: -f1 || true)"
if [ -z "${marker_line}" ]; then
  echo "❌ 未找到 payload 分界标记——文件被截断，拒绝执行"; exit 1
fi
tail -n +$((marker_line + 1)) "$RUN_SELF" > "${TMP}/payload.tar.gz"
actual="$(sha256sum "${TMP}/payload.tar.gz" | awk '{print $1}')"
if [ "$actual" != "$PAYLOAD_SHA256" ]; then
  echo "❌ payload 校验失败：实际 ${actual} / 期望 $PAYLOAD_SHA256"; exit 1
fi

if [ "${1:-}" = "--check" ]; then
  echo "✅ 包体完整（S2PKG type=patch ver=${VER} root=1，payload ${PAYLOAD_SHA256:0:16}…）"
  exit 0
fi

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "❌ 请用 root 运行：sudo bash $0"; exit 1
fi

tar -xzf "${TMP}/payload.tar.gz" -C "$TMP"
SRC="${TMP}/files"

mod_ver() { sed -n 's/^MODULE_VER=//p' "$1/module.conf" 2>/dev/null | head -1; }
# 版本真源是 appcenter 的 manifest（真机代码目录里没有 server/VERSION）
app_ver() {
  local v
  v="$(sed -n 's/^version[[:space:]]*=[[:space:]]*//p' /var/apps/s2hwctl/manifest 2>/dev/null | head -1 | tr -d ' \n')"
  [ -n "$v" ] || v="$(cat "$APP/server/VERSION" 2>/dev/null | tr -d ' \n')"
  printf '%s' "${v:-未知}"
}

purge_old_card() {
  if [ -d "$CARD_OLD" ]; then
    mkdir -p "$WORK"
    mv "$CARD_OLD" "$WORK/removed-card-$(date +%Y%m%d-%H%M%S)" 2>/dev/null \
      && echo "· 已移走上一版的卡片式验证件（${CARD_OLD} → ${WORK}/removed-card-*）"
  fi
}

do_install() {
  echo "== 安装「在线更新」补丁模块 =="
  python3 - "$SRC" <<'PYEOF' || return 1
import os, re, sys
src = sys.argv[1]
kv = {}
for line in open(os.path.join(src, "module.conf"), encoding="utf-8"):
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    k, v = line.split("=", 1)
    kv[k.strip()] = v.strip()
errs = []
if kv.get("ID") != "s2upcheck":
    errs.append("ID 必须是 s2upcheck")
if not kv.get("TITLE"):
    errs.append("缺 TITLE")
if not re.match(r"^[A-Z0-9]{1,8}$", kv.get("CODE", "PCH")):
    errs.append("CODE 非法")
if not kv.get("ENABLE"):
    errs.append("缺 ENABLE")
if not kv.get("DISABLE"):
    errs.append("缺 DISABLE")
for f in ("SCRIPT",):
    p = kv.get(f, "")
    if p and not os.path.isfile(os.path.join(src, p)):
        errs.append("%s 指向的文件不存在：%s" % (f, p))
if errs:
    print("❌ module.conf 校验失败：" + "；".join(errs))
    sys.exit(1)
print("· module.conf 校验通过（%s %s）" % (kv["ID"], kv.get("MODULE_VER", "")))
PYEOF
  [ $? -ne 0 ] && return 1

  python3 -m py_compile "$SRC/upcheck.py" "$SRC/ed25519.py" 2>/dev/null \
    || { echo "❌ upcheck.py / ed25519.py 语法检查未通过"; return 1; }

  if [ -d "$DST" ]; then
    bk="$WORK/module-backup-$(date +%Y%m%d-%H%M%S)"
    mkdir -p "$WORK"
    cp -a "$DST" "$bk" && echo "· 旧模块已备份：$bk（v$(mod_ver "$DST")）"
  fi

  purge_old_card
  mkdir -p "$DST" "$WORK"
  install -m 0644 "$SRC/module.conf" "$SRC/ed25519.py" "$DST/"
  install -m 0755 "$SRC/s2upcheck.sh" "$SRC/upcheck.py" "$DST/"
  chmod 0755 "$WORK"

  echo "· 模块已注册：$DST（v$(mod_ver "$DST")）"
  echo "· 组件：$(ls "$DST" | tr '\n' ' ')"
  echo
  echo "✅ 安装完成。等 10 秒（首页状态轮询一次）就会在「自定义」卡片里出现"
  echo "   「在线更新 / UPD」这张卡，不用重启应用，也不用强刷。"
  echo "   卡上：启用 = 升级到最新已签名版本；停用 = 回滚到这次升级前的备份。"
}

do_status() {
  echo "== 在线更新模块 =="
  if [ -d "$DST" ]; then
    echo "已注册：$DST（v$(mod_ver "$DST")）"
  else
    echo "未注册（$DST 不存在）"
  fi
  echo "应用版本：$(app_ver)"
  echo "--- 模块自述状态 ---"
  [ -x "$DST/s2upcheck.sh" ] && "$DST/s2upcheck.sh" status
  [ -x "$DST/s2upcheck.sh" ] && "$DST/s2upcheck.sh" status-static
  echo "--- 工作目录 $WORK ---"
  ls -l "$WORK" 2>/dev/null | head -12
  [ -f "$WORK/worker.log" ] && { echo "--- 日志尾 ---"; tail -n 8 "$WORK/worker.log"; }
}

do_remove() {
  echo "== 移除在线更新模块 =="
  if [ ! -d "$DST" ]; then echo "· 本来就没装"; return 0; fi
  printf '是否同时回滚到上次升级前的版本？[y/N] '
  read -r ans || ans="n"
  case "$ans" in
    y|Y|yes|YES)
      "$DST/s2upcheck.sh" rollback || echo "· 回滚失败，模块目录保留"
      ;;
    *) echo "· 保留当前版本（只摘掉卡片）" ;;
  esac
  bk="$WORK/module-removed-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$WORK"
  cp -a "$DST" "$bk" && echo "· 已备份到 $bk"
  rm -rf "$DST"
  echo "✅ 已移除。首页「自定义」卡片会在下一次轮询后消失（约 10 秒）。"
}

menu() {
  while :; do
    if [ -d "$DST" ]; then installed="已注册 v$(mod_ver "$DST")"; else installed="未注册"; fi
    cat <<EOF2
──────────────────────────────────────────────────────────
 S2 在线更新模块 ${VER}      模块：${installed}      应用：$(app_ver)
   1) 安装 / 更新模块
   2) 查看现状
   3) 移除模块（可选用时回滚）
   0) 退出
──────────────────────────────────────────────────────────
EOF2
    printf '选择 [0-3]: '
    read -r a || a=0
    case "$a" in
      1) do_install ;;
      2) do_status ;;
      3) do_remove ;;
      0|q|Q) echo "已退出"; exit 0 ;;
      *) echo "无效选项" ;;
    esac
    echo
    printf '回车继续（0 退出）: '
    read -r n || n=0
    [ "$n" = "0" ] && exit 0
  done
}

case "${1:-}" in
  --install)   do_install; exit $? ;;
  --status)    do_status ;;
  --remove)    do_remove ;;
  ""|--menu)   menu ;;
  *) echo "未知参数：$1（可用 --install / --status / --remove / --check）"; exit 2 ;;
esac
exit 0
