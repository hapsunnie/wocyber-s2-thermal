#!/usr/bin/env bash
#S2PKG:type=patch ver=2.0.2 root=1 form=single-sh
# ============================================================
# S2 自愈 2.0.2（合一包）—— 一个脚本管三种模式，随时加减，不用卸载重装
#
# 模式是模式，不是版本号：
#   A = 开机一次                        落 2 件（引擎 + base 单元 .a）
#   B = A + 关机前                      换 base 单元为 .b（多 shutdown.target 一条腿），仍 2 件
#   C = A + B + 运行期实时 + 每日巡检     再落 4 件（watch.path/.service、audit.timer/.service）
#
# 收敛式：升档只补缺的，降档只撤多的，全退清空。每次都得到确定的模式，不留半套。
#
# 不装什么（与 base 版本脱敏的硬约束）：
#   不含 dtb、不含 fnEnv 的 fdtfile 值、不含 board.json、不含 rtc conf、不含 scsi unit。
#   自愈只认 /var/lib/s2-ref/active/manifest.json，回写一律调库内 s2-base-pkg-*.run --apply，
#   所以 base 换代（换 dtb / 换 fdtfile 值 / 加落点）时本包不用重发。
#
# 交互：无参数即进菜单 —— 硬件管家的脚本窗口不能传参。动作结束读一行：m 回菜单，0 结束。
#
# 用法：
#   sudo bash S2自愈-2.0.2.run                 # 交互菜单（脚本窗口用这个）
#   sudo bash S2自愈-2.0.2.run --mode=a|b|c    # 直接收敛到某档
#   sudo bash S2自愈-2.0.2.run --status        # 只读现状（含 base 清单逐项比对）
#   sudo bash S2自愈-2.0.2.run --audit         # 只读巡检，不一致返回 1
#   sudo bash S2自愈-2.0.2.run --revert        # 全退：撤掉全部对象，回裸 base
#   bash S2自愈-2.0.2.run --check              # 只校验包体（不需要 root）
# ============================================================
set -uo pipefail

PAYLOAD_SHA256='bae40e126ea34c8dff3a18860243d8926af472ced7d844c26e5029c766dc8bf3'
MARKER=$'\x23__S2_PAYLOAD_BELOW__'
RUN_SELF="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"
S2PKG_VER='2.0.2'

for c in base64 tar sha256sum grep tail mktemp cut head cp install stat awk sed diff; do
  if [ "$c" = base64 ] && ! command -v base64 >/dev/null 2>&1 && command -v openssl >/dev/null 2>&1; then continue; fi
  command -v "$c" >/dev/null 2>&1 || { echo "❌ 缺少命令 $c，无法自释放"; exit 1; }
done

WORK="$(mktemp -d /tmp/s2pkg-2.0.2.XXXXXX)"
cleanup(){ [ -n "${WORK:-}" ] && rm -rf "$WORK"; }
trap cleanup EXIT

marker_line="$(grep -an "^${MARKER}$" "$RUN_SELF" | head -n1 | cut -d: -f1 || true)"
if [ -z "${marker_line}" ]; then
  echo "❌ 未找到 payload 分界标记——文件被截断或传输损坏，拒绝执行"
  exit 1
fi
tail -n +$((marker_line + 1)) "$RUN_SELF" | sed 's/[[:space:]]//g' > "${WORK}/payload.b64"
if ! base64 -d "${WORK}/payload.b64" > "${WORK}/payload.tar.gz" 2>/dev/null; then
  if command -v openssl >/dev/null 2>&1; then
    openssl base64 -d -A -in "${WORK}/payload.b64" -out "${WORK}/payload.tar.gz" || { echo "❌ base64 解码失败"; exit 1; }
  else
    echo "❌ 缺 base64/openssl，无法解码载荷"; exit 1
  fi
fi
actual_sha="$(sha256sum "${WORK}/payload.tar.gz" | awk '{print $1}')"
if [ "${actual_sha}" != "$PAYLOAD_SHA256" ]; then
  echo "❌ payload 校验失败：实际 ${actual_sha} / 期望 $PAYLOAD_SHA256"
  exit 1
fi

if [ "${1:-}" = "--check" ]; then
  echo "✅ 包体完整（S2PKG type=patch ver=${S2PKG_VER} root=1，payload sha256 ${PAYLOAD_SHA256:0:16}…）"
  exit 0
fi

if [ "${EUID}" -ne 0 ]; then
  echo "❌ 请使用 root 权限运行：sudo bash $0"
  exit 1
fi

mkdir -p "${WORK}/ex"
tar -xzf "${WORK}/payload.tar.gz" -C "${WORK}/ex"

runpkg() {
  PAYLOAD_DIR="${WORK}/ex/files" S2PKG_VER="${S2PKG_VER}" S2PKG_TITLE='S2 自愈' \
    bash "${WORK}/ex/apply.sh" "$@"
}

# ------------------------------------------------------------------ 菜单
HAVE_TTY=0
if ( : < /dev/tty ) 2>/dev/null; then HAVE_TTY=1; fi

rdin() {
  if [ "$HAVE_TTY" = 1 ]; then IFS= read -r RDLINE </dev/tty; else IFS= read -r RDLINE; fi
}

menu() {
  cat <<EOF2
──────────────────────────────────────────────────────────────
 S2 自愈 2.0.2        参考库：/var/lib/s2-ref        当前：$( [ -f /etc/systemd/system/s2-heal-watch.path ] && echo C || { [ -f /etc/systemd/system/s2-heal-base.service ] && { grep -q 'shutdown\.target' /etc/systemd/system/s2-heal-base.service 2>/dev/null && echo B || echo A; } || echo 无; } )
──────────────────────────────────────────────────────────────
   1) A 模式    开机一次
   2) B 模式    A + 关机前
   3) C 模式    A + B + 运行期实时 + 每日巡检
   4) 自检      只读（含 base 清单逐项比对）
   5) 巡检      只读 --audit，不一致返回 1
   6) 全退      撤掉全部自愈对象，回裸 base
   0) 退出      结束

 升档补缺、降档撤多、全退清空；不含 dtb / fnEnv / board.json / rtc conf / scsi unit。
EOF2
}

after_action() {
  printf '\n输入 m 返回菜单，0 结束：'
  if rdin; then
    case "${RDLINE:-}" in
      0|q|Q) echo '结束'; exit 0 ;;
      *) : ;;
    esac
  else
    echo ''
    echo '（无可用交互输入，结束）'
    exit 0
  fi
}

interactive() {
  while :; do
    echo ''
    menu
    printf '选择 [1/2/3/4/5/6/0]（m 重绘菜单，0 结束）: '
    if ! rdin; then
      echo ''
      echo '无可用交互输入（/dev/tty 打不开且 stdin 已结束）。'
      echo '非交互用法：--mode=a|b|c / --status / --audit / --revert / --check'
      exit 0
    fi
    ans=${RDLINE:-}
    case "$ans" in
      1) runpkg --mode=a; after_action ;;
      2) runpkg --mode=b; after_action ;;
      3) runpkg --mode=c; after_action ;;
      4) runpkg --status; after_action ;;
      5) runpkg --audit; after_action ;;
      6) runpkg --revert; after_action ;;
      m|M|'') : ;;
      0|q|Q) echo '结束'; exit 0 ;;
      *) echo "无效选择：${ans}" ;;
    esac
  done
}

# ------------------------------------------------------------------ 入口
case "${1:-}" in
  ''|--menu) interactive; exit 0 ;;
  --mode=a|--mode=b|--mode=c|--status|--audit|--revert)
    runpkg "$@"; exit $? ;;
  -h|--help) sed -n '3,40p' "$0"; exit 0 ;;
  *) echo "❌ 未知参数：$1（用 --help 看可用参数）"; exit 2 ;;
esac
exit 0
# 下一行是 payload 分界标记，其后是 base64(tar.gz) 纯文本，可读可粘贴
#__S2_PAYLOAD_BELOW__
H4sIAAAAAAAC/+09a3MTR7b56vkVHSEii6ysh3nc4ChbNnh3qZCEAu/jFrDUWBpjrfW6mhEOC9wyD9uS32AbY2MDBhMcArYhBL9x
1e4/Ac1I+pT7E+453T2jGUl+sAlsNqWpFB7N9JzuPn3effpEjMfD52vk1g/e4eWB68C+ffQvXEV/fd7a2n0fePce8O2DVgf2w3Ov
17ff+wHxfPAerqSsiAlCPkjEYspW7bZ7/x967frQ3RyKuuVWYRc54SO57sfatRTx1XhqfEQbeamN3lbXRrXhAWEXNMgs9auXJ950
9Klz6dyDTrfav5RbX3/T0f/jWp86+Ji903p6cnOv1Jlu/nlqIXt7TrvXrc1Oq2uDtPEEwCKknviJutahTa5kljq0J9OEXj+upZpF
WSJq/6jaeTU7MktqRJJNp35cS9OvGuCrevIxUTu/hy/VdP8mHzWzj/rUmQkEPzVN5NakEoy1R2tgwc9KCsl1buhAD3GgDQh47o42
9pLCzN+fUmduknZRCbTWxEWl1V0jS4lzoYAE7cRkMKTUKKGIlDAeU3gAkU1duzWvLl/JPk1nJ67BpNXF59pkOrM0AuPJdb9QF57l
Fr/PbXTDILX5EYakzPqANv0A2qvzy7ln09nRcXVyVh24q04umJvlv7tlbqbdmMmPz7zpuMLXaOi7zOpqZn2UUKTkhtazV5bVrk51
bhkRcvuO2jUOY1Bf9WZHnhHZ52qVxDDIAJJbuMo+Yeurjs+qc31aagghy4AxV1IQDh857rfZLxyr/++jX9UfPgM/D7rs1YEgsdmr
g6FEVIxIcOuxOW3ko49IvD3odLeEwpJ8ySZ8Uf8lfgp/jvyu8UQTflf4AgDZnO5QFNgxHK6JiNFQiyQr8NWfGmmHJ3zHPv/9Gfhx
0EWpE940HWk62lh4R38edBlUDC2EpvoGv706nghFlRbiOKU4nEJD/WG/R/jjl0eaDv3h93DXUH+ikd0Jsni+2knIBaJ/sFs+FXXA
4PbY6sgloV1MROF94fXriXuEWNtIiYQVxOupPlMT8tlHPmwmJMRoG8ISkHwDiHOb3WsjoahA+AVocBIp0BojHlJXV3gM0Nljr/lx
s/HYZ34cMB7Xmh/vMR5/8on+XJLFgAAji8SC0hlclG2G5zSmWE8YbwPHmPkZmMFRNET9i4biL8wMXfxdoPDdoa2+g/vcxlBuuk+b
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
clWuylW5ft3X/wP8HfqxAHgAAA==
