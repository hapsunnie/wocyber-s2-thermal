#!/usr/bin/env bash
#S2PKG:type=patch ver=2.0.0 root=1 form=single-sh
# ============================================================
# S2 自愈 2.0.0（合一包）—— 一个脚本管三种模式，随时加减，不用卸载重装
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
# 交互：无参数即进菜单 —— 硬件管家的脚本窗口不能传参。动作结束读一行：m 回菜单，e 结束。
#
# 用法：
#   sudo bash S2自愈-2.0.0.run                 # 交互菜单（脚本窗口用这个）
#   sudo bash S2自愈-2.0.0.run --mode=a|b|c    # 直接收敛到某档
#   sudo bash S2自愈-2.0.0.run --status        # 只读现状（含 base 清单逐项比对）
#   sudo bash S2自愈-2.0.0.run --audit         # 只读巡检，不一致返回 1
#   sudo bash S2自愈-2.0.0.run --revert        # 全退：撤掉全部对象，回裸 base
#   bash S2自愈-2.0.0.run --check              # 只校验包体（不需要 root）
# ============================================================
set -uo pipefail

PAYLOAD_SHA256='29c4e4fddc663656f29636fe2098f0735371cafeaf0418aec56307e6ff1d1004'
MARKER=$'\x23__S2_PAYLOAD_BELOW__'
RUN_SELF="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"
S2PKG_VER='2.0.0'

for c in base64 tar sha256sum grep tail mktemp cut head cp install stat awk sed diff; do
  if [ "$c" = base64 ] && ! command -v base64 >/dev/null 2>&1 && command -v openssl >/dev/null 2>&1; then continue; fi
  command -v "$c" >/dev/null 2>&1 || { echo "❌ 缺少命令 $c，无法自释放"; exit 1; }
done

WORK="$(mktemp -d /tmp/s2pkg-2.0.0.XXXXXX)"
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
 S2 自愈 2.0.0        参考库：/var/lib/s2-ref        当前：$( [ -f /etc/systemd/system/s2-heal-watch.path ] && echo C || { [ -f /etc/systemd/system/s2-heal-base.service ] && { grep -q 'shutdown\.target' /etc/systemd/system/s2-heal-base.service 2>/dev/null && echo B || echo A; } || echo 无; } )
──────────────────────────────────────────────────────────────
   1) A 模式    开机一次
   2) B 模式    A + 关机前
   3) C 模式    A + B + 运行期实时 + 每日巡检
   4) 自检      只读（含 base 清单逐项比对）
   5) 巡检      只读 --audit，不一致返回 1
   6) 全退      撤掉全部自愈对象，回裸 base
   0) 退出      同 e

 升档补缺、降档撤多、全退清空；不含 dtb / fnEnv / board.json / rtc conf / scsi unit。
EOF2
}

after_action() {
  printf '\n输入 m 返回菜单，e 结束：'
  if rdin; then
    case "${RDLINE:-}" in
      e|E|q|Q|0) echo '结束'; exit 0 ;;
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
    printf '选择 [1/2/3/4/5/6/0]（m 重绘菜单，e 结束）: '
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
      0|e|E|q|Q) echo '结束'; exit 0 ;;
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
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
