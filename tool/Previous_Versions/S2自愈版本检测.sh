#!/bin/bash
# ============================================================
# S2自愈版本检测.sh
# 智小惠 S2 自愈包检测（只读：不写任何文件、不动任何服务）
#
# 用法：
#   sudo bash S2自愈版本检测.sh                 # 常规检测
#   sudo bash S2自愈版本检测.sh --detail        # sha256 输出完整值（默认只显示前 16 位）
#   sudo bash S2自愈版本检测.sh --pack <安装包>  # 与 .fpk / .run 比对版本
#   sudo bash S2自愈版本检测.sh --dtb-all       # 额外打印 DTB 全量清单（调试用）
#
# 输出：6 段 —— 版本 / 文件完整度 / 服务状态 / 运行中的 DTB / 三类分层与运行形态 / 结论
# 结论一定给一句“该版本下文件是否齐全”的判定。
#
# 退出码：0=齐全   1=未检出可识别版本   2=多版本共存   3=文件不齐
# ============================================================
set -u

DETAIL=0
DTB_SHOW_ALL=0
DTB_DEBUG=0
PACK=""
while [ $# -gt 0 ]; do
  case "$1" in
    --detail)  DETAIL=1 ;;
    --pack)    shift; PACK="${1:-}" ;;
    --dtb-all) DTB_SHOW_ALL=1 ;;
    --dtb-debug) DTB_DEBUG=1 ;;
    *) echo "未知参数: $1"; exit 1 ;;
  esac
  shift
done

# ---------------- 检测点 ----------------
NAME_ROOTS="/usr/local/sbin /usr/local/lib /etc/patches.d /etc/systemd/system /etc /boot"
NAME_PAT='*heal* *repair* *boot-watch* *dtb-guard* *自愈* *patch*'
CTRL_ROOTS="/usr/local/sbin /usr/local/lib /etc /etc/patches.d /var/lib /usr/trim/etc"
CTRL_PAT='*heal* *repair* *boot-watch* *dtb-guard* *自愈* *patch* *version* *manifest* *RELEASE*'

VER_R='[0-9]+\.[0-9]+\.[0-9]+(-r[0-9]+)?'
RRE='[0-9]+\.[0-9]+\.[0-9]+-r[0-9]+'
UNIT_RE='^s2|s2hw|heal|repair|自愈'   # 不含 patch：NetworkManager-dispatcher 会误命中

hr() { printf '%s\n' "------------------------------------------------------------"; }
h() {   # sha256：默认前16位，--detail 输出完整值
  if [ "$DETAIL" = 1 ]; then
    sha256sum "$1" 2>/dev/null | cut -d' ' -f1
  else
    sha256sum "$1" 2>/dev/null | cut -c1-16
  fi
}

# 三类归属（dtb 本体不在内）：① 开机自愈 ② 实时自愈 ③ 查杀守护
cls() {
  case "$1" in
    *fix-fnenv*|*scsi-rescan*|*dtb.ref|*s2-dtb-guard.conf) echo 1 ;;
    *s2-boot-watch*) echo 2 ;;
    *s2-dtb-guard*) echo 3 ;;
    *) echo 0 ;;
  esac
}

echo "==================== S2 自愈检测 ===================="
printf '主机 %s   内核 %s   时间 %s\n' "$(uname -n 2>/dev/null)" "$(uname -r 2>/dev/null)" "$(date '+%F %T')"
printf '系统 %s\n' "$( [ -f /etc/os-release ] && . /etc/os-release 2>/dev/null; echo "${PRETTY_NAME:-unknown}")"
hr

# 收集自愈相关文件（只用来定位版本与取值，不对外铺表）
FILES=""
for d in $NAME_ROOTS; do
  [ -d "$d" ] || continue
  for p in $NAME_PAT; do
    for f in "$d"/$p; do
      [ -f "$f" ] && FILES="$FILES$f
"
    done
  done
done
FILES=$(printf '%s' "$FILES" | sed '/^$/d' | sort -u)

# ---------- [1] 版本 ----------
echo "[1] 版本"
HITS=""
for f in $FILES; do
  v=$(grep -aoE "$VER_R" "$f" 2>/dev/null | head -1)
  [ -n "$v" ] && HITS="$HITS$v	$f
"
done
for d in $CTRL_ROOTS; do
  [ -d "$d" ] || continue
  for p in $CTRL_PAT; do
    for f in "$d"/$p; do
      [ -f "$f" ] || continue
      while IFS= read -r v; do
        [ -n "$v" ] && HITS="$HITS$v	$f
"
      done <<EOF
$(grep -aoE "$RRE" "$f" 2>/dev/null | sort -u | head -3)
EOF
    done
  done
done
HITS=$(printf '%s' "$HITS" | sed '/^$/d' | sort -u)

vkey() {   # 1.1.17-r14 → 排序键
  local v="$1" r=0 base
  case "$v" in *-r*) r=${v##*-r}; r=${r%%[!0-9]*};; esac
  base=${v%%-r*}
  echo "$base" | awk -v r="${r:-0}" -F. '{printf "%05d%05d%05d%05d", $1, $2, $3, r}'
}

ALLV=$(printf '%s' "$HITS" | cut -f1 | sed '/^$/d' | sort -u)
# r14 的 s2-boot-watch.sh 自带 1.0.3 标记（同一份实现，不另起分支），
# 那是组件内嵌版本，不等于装了两套包。有 rN 时以 rN 为准，1.0.x 只作提示。
SUBV=""
if printf '%s\n' "$ALLV" | grep -qE -- '-r[0-9]+$'; then
  SUBV=$(printf '%s\n' "$ALLV" | grep -vE -- '-r[0-9]+$' | tr '\n' ' ')
  ALLV=$(printf '%s\n' "$ALLV" | grep -E -- '-r[0-9]+$')
fi
COUNT=$(printf '%s\n' "$ALLV" | sed '/^$/d' | wc -l)
# 备份 / 旧副本里的版本号不是「第二套包」：.prev-pkg、.orig、.bak、.legacy、
# quarantine、/boot/.s2run-bak 这些只作痕迹，不参与「多版本共存」判定。
STALE=""
if [ "$COUNT" -gt 1 ]; then
  MAIN=$(printf '%s' "$HITS" | ALLVSTR="$ALLV" awk -F'\t' '
    { f=$2
      if (f ~ /prev-pkg|\.orig|\.bak|\.legacy|quarantine|\.s2run-bak/) next
      n=split(ENVIRON["ALLVSTR"], a, "\n")
      for (i=1;i<=n;i++) if (a[i]==$1) { if (!seen[$1]++) print $1; break } }')
  if [ -n "$MAIN" ]; then
    STALE=$(printf '%s\n' "$ALLV" | while IFS= read -r v; do
      [ -n "$v" ] && { printf '%s\n' "$MAIN" | grep -qxF "$v" || printf '%s ' "$v"; }
    done)
    ALLV="$MAIN"
    COUNT=$(printf '%s\n' "$ALLV" | sed '/^$/d' | wc -l)
  fi
fi
if [ "$COUNT" -eq 0 ]; then
  echo "  (未检出) 没有找到 x.y.z / x.y.z-rN 形式的版本标记"
  echo "  已扫描: $NAME_ROOTS"
  hr
  echo "[6] 结论"
  echo "  无法识别已安装的自愈版本"
  echo "  -> 把本段输出贴回来，据此补 NAME_ROOTS / CTRL_ROOTS"
  exit 1
fi
VER=$(printf '%s\n' "$ALLV" | while IFS= read -r v; do [ -n "$v" ] && echo "$(vkey "$v") $v"; done | sort -k1,1 -r | head -1 | cut -d' ' -f2)
SRC=$(printf '%s' "$HITS" | awk -F'\t' -v v="$VER" '$1==v {print $2; exit}')
case "$VER" in
  *-r*) LINE="有，线号 ${VER##*-r}" ;;
  *)    LINE="无（1.0.x 系列不带线号）" ;;
esac
printf '  版本 : \033[32m%s\033[0m\n' "$VER"
printf '  来源 : %s   sha256=%s\n' "${SRC:-未记录}" "$( [ -n "$SRC" ] && [ -f "$SRC" ] && h "$SRC" || echo '-' )"
printf '  线号 : %s\n' "$LINE"
[ -n "$SUBV" ] && printf '  内嵌 : %s（组件自带标记，不是第二套包，不计入冲突）\n' "$(printf '%s' "$SUBV" | sed 's/ $//')"
[ -n "$STALE" ] && printf '  痕迹 : %s（备份/旧副本里的版本号，不是另一套包）\n' "$(printf '%s' "$STALE" | sed 's/ $//')"
if [ -f /usr/local/sbin/s2-dtb-guard.sh ] && [ -f /etc/systemd/system/s2-dtb-guard.service ]; then
  TIER="guard";  printf '  档位 : 守卫在位（fix-fnenv + 实时清理 + 守卫四件套）\n'
else
  TIER="watch";  printf '  档位 : 守卫不在（等效 1.0.4：开机自检修复 + 运行期监测，无 dtb 守卫）\n'
fi
[ "$COUNT" -gt 1 ] && printf '  ! 同时检出多个版本: %s\n' "$(printf '%s' "$ALLV" | tr '\n' ' ')"
hr

# ---------- [2] 文件完整度 ----------
echo "[2] 文件完整度（单元 Exec 目标 + 脚本互引用 + 版本规则）"
UNITS=$(systemctl list-unit-files --type=service --no-legend 2>/dev/null | awk '{print $1}' | grep -Ei "$UNIT_RE" | grep -v '^dbus-org')
unit_paths() {   # 单元里出现的可执行/文件路径
  local u="$1" fp
  fp=$(systemctl show -p FragmentPath --value "$u" 2>/dev/null)
  [ -n "$fp" ] && [ -r "$fp" ] || return 0
  grep -hoE '(ExecStartPre|ExecStartPost|ExecStart|ExecStopPost|ExecStop|ExecReload|EnvironmentFile)=[^ ]+' "$fp" 2>/dev/null \
    | sed -E 's/^[A-Za-z]+=[-@+!:]*//' \
    | grep -E '^(/usr/local/|/etc/)' | sort -u    # 只看自愈自己的落点，忽略 /bin/true 这类系统命令
}
ITEMS=""
add_item() { ITEMS="$ITEMS$1|$2
"; }
for u in $UNITS; do
  for p in $(unit_paths "$u"); do add_item "$p" "$u"; done
done
# 被自愈脚本内部引用的其它脚本（如 s2-boot-watch.sh 调用 s2-dtb-guard.sh）
for f in $FILES; do
  case "$f" in *.sh|*.run) ;; *) continue ;; esac   # 只扫脚本，unit 里也有路径，别当互引用
  for p in $(grep -hoE '/usr/local/(sbin|lib)/[A-Za-z0-9._-]+\.sh' "$f" 2>/dev/null | sort -u); do
    [ "$p" = "$f" ] || add_item "$p" "被 $(basename "$f") 引用"
  done
done
ITEMS=$(printf '%s' "$ITEMS" | sed '/^$/d' | awk -F'|' '!seen[$1]++')

REQ=0; MISS=0; MISSITEMS=""
while IFS='|' read -r p o; do
  [ -n "$p" ] || continue
  REQ=$((REQ+1))
  if [ -f "$p" ]; then
    if [ "${p##*.}" = "sh" ] && [ ! -x "$p" ]; then
      printf '  !   [类%s] %-40s sha256=%-16s 存在但不可执行 <- %s\n' "$(cls "$p")" "$p" "$(h "$p")" "$o"
    else
      printf '  OK  [类%s] %-40s sha256=%-16s <- %s\n' "$(cls "$p")" "$p" "$(h "$p")" "$o"
    fi
  else
    MISS=$((MISS+1)); MISSITEMS="$MISSITEMS$p|$o
"
    printf '  缺  [类%s] %-40s <- %s\n' "$(cls "$p")" "$p" "$o"
  fi
done <<EOF
$ITEMS
EOF

# 核心清单：直接取自包体 MANIFEST（r14 第 103-115 行、r13 同源），不是推测。
# 防止"单元没装全 → 动态推导也少一项 → 误判齐全"这种坍缩。
case "$TIER" in
  watch) CORE="/usr/local/sbin/fix-fnenv.sh
/usr/local/sbin/s2-boot-watch.sh
/etc/systemd/system/fix-fnenv.service
/etc/systemd/system/scsi-rescan.service
/etc/systemd/system/s2-boot-watch.service
/etc/systemd/system/s2-boot-watch.path
/var/lib/s2-dtb-guard/dtb.ref" ;;
  *) case "$VER" in
  1.1.17-r14) CORE="/usr/local/sbin/fix-fnenv.sh
/usr/local/sbin/s2-boot-watch.sh
/usr/local/sbin/s2-dtb-guard.sh
/etc/systemd/system/fix-fnenv.service
/etc/systemd/system/s2-dtb-guard.service
/etc/systemd/system/s2-dtb-guard.path
/etc/systemd/system/s2-dtb-guard-realize.service
/etc/systemd/system/scsi-rescan.service
/etc/systemd/system/s2-boot-watch.service
/etc/systemd/system/s2-boot-watch.path" ;;
  1.1.17-r13) CORE="/usr/local/sbin/fix-fnenv.sh
/usr/local/sbin/s2-dtb-guard.sh
/etc/systemd/system/fix-fnenv.service
/etc/systemd/system/s2-dtb-guard.service
/etc/systemd/system/s2-dtb-guard.path
/etc/systemd/system/s2-dtb-guard-realize.service
/etc/systemd/system/scsi-rescan.service" ;;
  *) CORE="" ;;
  esac ;;
esac
if [ -n "$CORE" ]; then
  echo "  核心清单（档位=$TIER，取自包体 MANIFEST/卸载保留清单；动态段已覆盖的不重复计数）:"
  for p in $CORE; do
    printf '%s' "$ITEMS" | grep -qF "$p|" && continue
    REQ=$((REQ+1))
    if [ -f "$p" ]; then
      printf '  OK  [类%s] %-40s sha256=%s\n' "$(cls "$p")" "$p" "$(h "$p")"
    else
      MISS=$((MISS+1)); MISSITEMS="$MISSITEMS$p|包体清单
"
      printf '  缺  [类%s] %-40s <- 包体清单\n' "$(cls "$p")" "$p"
    fi
  done
else
  echo "  核心清单 : 该版本未登记，只按单元/脚本引用动态推导"
fi
[ "$REQ" -eq 0 ] && echo "  (无) 没有从任何自愈单元/脚本中解析出期望文件"

# 旧落点提示：/etc/patches.d、install-1014 是 1.0.x 早期落点，
# r10~r14 的包体里都没有它（逐包检索零命中），所以不计入必备项，
# 只作信息展示，避免把“正常”误报成“缺失”。
if [ -d /etc/patches.d ]; then
  echo "  信息  /etc/patches.d 存在 <- 1.0.x 旧落点（install-1014 时代），非 rN 必需"
else
  echo "  信息  /etc/patches.d 不存在 <- 正常：r10~r14 包内均无此项，不参与齐全判定"
fi
printf '  合计 : 应有 %d 项，到位 %d 项，缺 %d 项\n' "$REQ" "$((REQ-MISS))" "$MISS"
hr

# ---------- [3] 服务状态 ----------
echo "[3] 服务状态"
found=0
for u in $UNITS; do
  found=1
  a=$(systemctl is-active "$u" 2>/dev/null); e=$(systemctl is-enabled "$u" 2>/dev/null)
  printf '  %-32s active=%-9s enabled=%s\n' "$u" "$a" "$e"
done
[ "$found" = 0 ] && echo "  (无) 未发现 s2/heal 类服务单元"
hr

# ---------- [4] 当前运行的 DTB ----------
echo "[4] 当前运行的 DTB"
# 关键事实：无论 base 还是 r1，文件名都叫 rk3568-witxiaohui-s2.dtb，fdtfile 也恒指向它，
#           版本只能靠文件指纹（sha256）区分。下表是本机两个已知构建的指纹。
SHA_BASE="6dc95aac914dfe5618f09027d31190ae0b84a7efdcc797fa0fa39ecfbbeeb509"
SHA_R1="22c42fe1fef16c6d451d967bdec073de0dc0308b5b03db3672c134f39c667475"
SZ_BASE=74587
SZ_R1=74747
DTBRES="-"

RUN_MODEL=""; RUN_COMP=""
[ -r /proc/device-tree/model ] && RUN_MODEL=$(tr -d '\0' < /proc/device-tree/model)
[ -r /proc/device-tree/compatible ] && RUN_COMP=$(tr '\000' ',' < /proc/device-tree/compatible 2>/dev/null)
RUN_COMP="${RUN_COMP%,}"
echo "  model      : ${RUN_MODEL:-/proc/device-tree 不可读}"
echo "  compatible : ${RUN_COMP:-/proc/device-tree 不可读}"

BOOTFDT=""; BOOTSRC=""; FDTFILE=""; FDTRAW=""
resolve_dtb() {   # fdtfile 是相对 /boot/dtb 的文件名，规则固定，不做试探
  case "$1" in
    /*) printf '%s' "$1" ;;
    *)  printf '%s' "/boot/dtb/${1#./}" ;;
  esac
}
# /boot/fnEnv.txt 是 uboot 实际读的引导变量（fdtfile= 就是它加载的那份 dtb）
# 引导变量文件名在 Linux 下区分大小写（实际是 /boot/fnEnv.txt），按小写归一化后匹配 fnenv*
FNCFG=$(find /boot -maxdepth 1 -type f 2>/dev/null | while IFS= read -r f; do
  b=$(basename "$f" | tr 'A-Z' 'a-z')
  case "$b" in
    fnenv|fnenv.txt|fnenv.*)
      case "$b" in *bak*|*old*|*orig*|*~) continue ;; esac
      printf '%s\n' "$f" ;;
  esac
done | sort)
[ -n "$FNCFG" ] || FNCFG="/boot/fnenv.txt"
for c in $FNCFG /boot/extlinux/extlinux.conf /boot/extlinux/*.conf /boot/boot.ini /boot/uEnv.txt /boot/boot.cmd /boot/armbianEnv.txt; do
  [ -f "$c" ] || continue
  case "$(basename "$c" | tr 'A-Z' 'a-z')" in fnenv|fnenv.txt|fnenv.*)
    TOKS=$(tr -d '\r' < "$c" 2>/dev/null | grep -aiE '^[[:space:]]*(fdtfile|dtbfile|dtb)[[:space:]]*=' | sed 's/^[^=]*=//' | tr -d '"' | grep -oE '[A-Za-z0-9_./-]+\.dtb')
    if [ "$DTB_DEBUG" = 1 ]; then
      echo "     [debug] 文件 $c 存在，$(stat -c %s "$c" 2>/dev/null) B，$(wc -l < "$c" 2>/dev/null) 行"
      echo "     [debug] 原文（sed -n l 显示不可见字符）:"
      sed -n '1,8l' "$c" 2>/dev/null | sed 's/^/       /'
      echo "     [debug] 键行: $(tr -d '\r' < "$c" | grep -aiE '^[[:space:]]*(fdtfile|dtbfile|dtb)[[:space:]]*=' | tr '\n' ' ')"
      echo "     [debug] 取值/令牌: $(printf '%s' "$TOKS" | tr '\n' ' ')"
    fi ;;
    *) TOKS=$(grep -ahoE '[A-Za-z0-9_./-]+\.dtb' "$c" 2>/dev/null);;
  esac
  while IFS= read -r tok; do
    [ -n "$tok" ] || continue
    cand=$(resolve_dtb "$tok")
    ln=$(grep -anF "$tok" "$c" 2>/dev/null | head -1 | cut -d: -f1)
    src="$(basename "$c") 第 ${ln:-?} 行: $tok"
    if [ -f "$cand" ]; then
      BOOTFDT="$cand"; BOOTSRC="$src"
      break 2
    else
      [ -z "$FDTFILE" ] && { FDTFILE="$cand"; FDTRAW="$src"; }
    fi
  done <<EOF
$TOKS
EOF
done

echo
if [ -n "$BOOTFDT" ]; then
  FULL=$(sha256sum "$BOOTFDT" 2>/dev/null | cut -d' ' -f1)
  SZ=$(stat -c %s "$BOOTFDT" 2>/dev/null)
  printf '  -> 运行中 DTB : \033[32m%s\033[0m\n' "$BOOTFDT"
  echo "     来源      : $BOOTSRC"
  echo "     大小      : ${SZ} B"
  echo "     sha256    : $FULL"
  case "$FULL" in
    "$SHA_BASE") DTBRES="base"; echo "     判定      : base —— 指纹与已知 base 构建一致（${SZ_BASE} B）" ;;
    "$SHA_R1")   DTBRES="r1";   echo "     判定      : r1   —— 指纹与已知 r1 构建一致（${SZ_R1} B）" ;;
    *)           DTBRES="unknown"
                 echo "     判定      : 未知构建（既不是 base 也不是 r1 的已知指纹）"
                 echo "     处理      : 若这是你自己刷的某版，把该 sha256 追加到脚本头 SHA_BASE/SHA_R1 对照表" ;;
  esac
else
  if [ -n "$FDTFILE" ]; then
    echo "  ! fdtfile 指向的文件不存在: $FDTFILE"
    echo "    来源: $FDTRAW"
  else
    echo "  -> 引导变量文件里没有可解析的 fdtfile，其它引导配置也没有 dtb 路径"
    if [ -n "$FNCFG" ]; then
      for c in $FNCFG; do
        echo "     已读文件: $c"
        echo "     $(basename "$c") 前 6 行原文（含不可见字符时用 cat -A 再看）:"
        sed -n '1,6p' "$c" 2>/dev/null | sed 's/^/       /'
      done
    else
      echo "     /boot 顶层没有 fnEnv.txt / fnenv.txt（大小写不敏感都认过）"
    fi
    echo "     dtb 可能由 eMMC 其它分区或 boot.scr 直接加载"
  fi
fi

if [ "$DTB_SHOW_ALL" = 1 ]; then
  echo "  --dtb-all 全量清单（调试用）:"
  find /boot -maxdepth 4 -type f -iname '*.dtb' 2>/dev/null | sort | while IFS= read -r f; do
    printf '    %-58s %8s B  %s\n' "$f" "$(stat -c %s "$f" 2>/dev/null)" "$(sha256sum "$f" 2>/dev/null | cut -c1-16)"
  done
fi
hr

# ---------- [5] 三类分层 ----------
echo "[5] 三类分层与运行形态（除 dtb 本体外，其余文件各归一类）"
C1="/usr/local/sbin/fix-fnenv.sh /etc/systemd/system/fix-fnenv.service /etc/systemd/system/scsi-rescan.service /var/lib/s2-dtb-guard/dtb.ref"
C2="/usr/local/sbin/s2-boot-watch.sh /etc/systemd/system/s2-boot-watch.service /etc/systemd/system/s2-boot-watch.path"
C3="/usr/local/sbin/s2-dtb-guard.sh /etc/systemd/system/s2-dtb-guard.service /etc/systemd/system/s2-dtb-guard.path /etc/systemd/system/s2-dtb-guard-realize.service"
miss_of() { local m=0; for q in $1; do [ -f "$q" ] || m=$((m+1)); done; echo "$m"; }
num_of()  { local n=0; for q in $1; do n=$((n+1));      done; echo "$n"; }
N1=$(num_of "$C1"); M1=$(miss_of "$C1")
N2=$(num_of "$C2"); M2=$(miss_of "$C2")
N3=$(num_of "$C3"); M3=$(miss_of "$C3")
printf '  类① 开机自愈 : %s/%s —— fix-fnenv 把 fnEnv 的 fdtfile 改回 + scsi-rescan 开机重扫 + dtb.ref 基准\n' "$((N1-M1))" "$N1"
printf '  类② 实时自愈 : %s/%s —— s2-boot-watch 常驻监测运行期 dtb 被改并当场改回\n' "$((N2-M2))" "$N2"
printf '  类③ 查杀守护 : %s/%s —— s2-dtb-guard 查杀木马式篡改并落地受保护副本（realize）\n' "$((N3-M3))" "$N3"
enok() { case "$1" in enabled|static|alias|indirect) return 0;; *) return 1;; esac; }
E1=$(systemctl is-enabled fix-fnenv.service 2>/dev/null)
E2=$(systemctl is-enabled s2-boot-watch.path 2>/dev/null)
E3=$(systemctl is-enabled s2-dtb-guard.service 2>/dev/null)

if [ "$M1" -gt 0 ]; then LVL=0
elif [ "$M2" -gt 0 ]; then LVL=1
elif [ "$M3" -gt 0 ]; then LVL=2
else LVL=3; fi
case "$LVL" in
  3) MODE="查杀一体全能（①+②+③ 全在位：开机修 + 运行期监测 + 查杀守护）" ;;
  2) MODE="实时自愈（①+② 在位，③ 缺 $M3 项：运行期能自愈，但没有查杀守护）" ;;
  1) MODE="开机自愈（只有 ①，② 缺 $M2 项：只在开机修一次，运行期被改不拦）" ;;
  0) MODE="自愈地基不全（① 缺 $M1 项，开机修不了）" ;;
esac
printf '  运行形态 : \033[32m%s\033[0m\n' "$MODE"
[ "$M1" -eq 0 ] && ! enok "$E1" && printf '  ! 类① 文件齐但 fix-fnenv.service=%s（未启用，重启不会修）\n' "${E1:-unknown}"
[ "$M2" -eq 0 ] && ! enok "$E2" && printf '  ! 类② 文件齐但 s2-boot-watch.path=%s（未启用，运行期不监测）\n' "${E2:-unknown}"
[ "$M3" -eq 0 ] && ! enok "$E3" && printf '  ! 类③ 文件齐但 s2-dtb-guard.service=%s（未启用，守护不跑）\n' "${E3:-unknown}"
[ "$M3" -eq 0 ] && [ "$M2" -gt 0 ] && printf '  ! 异常组合：③ 在位而 ② 缺 %s 项（守护能查杀，但运行期监测不完整）\n' "$M2"
hr
# ---------- [6] 结论 ----------
echo "[6] 结论"
printf '  版本     : %s（%s）\n' "$VER" "$LINE"
printf '  档位     : %s\n' "$( [ "$TIER" = guard ] && echo '守卫在位（完整 rN 档）' || echo '守卫不在（等效 1.0.4 档：自检修复 + 运行期监测）')"
printf '  运行形态 : %s\n' "${MODE:-未判定}"
case "$DTBRES" in
  base)    printf '  运行 DTB : base（指纹匹配已知 base 构建）\n' ;;
  r1)      printf '  运行 DTB : r1（指纹匹配已知 r1 构建）\n' ;;
  unknown) printf '  运行 DTB : 未知构建（指纹不在对照表里，需登记后才能识别）\n' ;;
  *)       printf '  运行 DTB : 未取到（fnenv 无有效 fdtfile 或文件缺失）\n' ;;
esac
if [ "$COUNT" -gt 1 ]; then
  printf '  多版本   : %s  —— 新旧落点并存，先确认哪个在生效\n' "$(printf '%s' "$ALLV" | tr '\n' ' ')"
fi

if [ "$MISS" -eq 0 ]; then
  printf '  文件齐全 : \033[32m齐全\033[0m（应有 %d 项全部到位，无缺失）\n' "$REQ"
else
  printf '  文件齐全 : \033[31m不齐\033[0m（应有 %d 项，缺 %d 项）\n' "$REQ" "$MISS"
  printf '%s' "$MISSITEMS" | sed '/^$/d' | while IFS='|' read -r p o; do
    [ -n "$p" ] || continue
    printf '    - 缺 %s（来源: %s）\n' "$p" "$o"
  done

  if [ "$TIER" = watch ]; then
    echo "    判定: 1.0.4 档不完整 —— 重装同版本包，或补回上面缺失项"
  else
    echo "    判定: 该版本文件不完整 —— 重装同版本包，或按上面缺失项逐个补"
  fi
fi

[ -n "$PACK" ] && {
  if [ -f "$PACK" ]; then
    PKV=$(grep -aoE "$RRE|$VER_R" "$PACK" 2>/dev/null | sort -u | head -3 | tr '\n' ' ')
    echo "  安装包   : ${PKV:-未检出}  ($PACK)"
    case "$PKV" in *"$VER"*) echo "            与已安装版本一致" ;; *) echo "            与已安装版本不一致，升级/回退未落地" ;; esac
  else
    echo "  安装包   : 文件不存在 $PACK"
  fi
}

if [ "$COUNT" -gt 1 ]; then
  echo "  ! 多版本共存：旧落点 install-1014 / patches.d / /usr/local/sbin / /boot 备份受自愈保护，不要随手删"
  exit 2
fi
[ "$MISS" -gt 0 ] && exit 3
echo "  ok 版本单一、文件齐全"
exit 0
