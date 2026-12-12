#!/bin/sh
# ============================================================
# S2 自愈版本检测 + DTB 一致性自检（含 fnEnv 与运行态比对）
# 适用：脚本窗口直接粘贴运行 / sh -c 一次性执行
# 兼容：sh、dash、busybox ash、bash
#       —— 不使用 pipefail、[[ ]]、数组、$'..' 等 bash 专属语法
# 只读脚本：不写文件、不改服务、不碰 /vol1
# ============================================================

SELFHEAL_BIN=/usr/local/bin/S2-dtb-selfheal
LIVE_ROOT=/proc/device-tree
DTB_COMPAT="$LIVE_ROOT/compatible"
DTB_COMPAT_ALT=/sys/firmware/devicetree/base/compatible
FNENV=/boot/fnEnv.txt
DTB_DIR=/boot/dtb

SELFHEAL_STATUS="不存在"
SELFHEAL_VER="N/A"
CURR_COMPAT="未知"
CURR_MODEL="未知"
FNENV_RAW=""
FNENV_DTB=""
FNENV_INFO=""
VERDICT="无法判定"
DETAIL=""
HINT=""

# ---------- 工具函数 ----------

# 读取运行态 aliases（排除 name 伪属性），输出 "键=值" 并按行排序
live_aliases() {
    for f in "$LIVE_ROOT"/aliases/*; do
        [ -f "$f" ] || continue
        k=${f##*/}
        [ "$k" = "name" ] && continue
        printf '%s=%s\n' "$k" "$(tr -d '\000' < "$f")"
    done | sort
}

# dtb 反编译为 dts（需要 dtc）
dtb_dts() {
    command -v dtc >/dev/null 2>&1 || return 1
    dtc -I dtb -O dts -q "$1" 2>/dev/null
}

# 从 dtb 提取 aliases，输出 "键=值" 并按行排序
dtb_aliases() {
    dtb_dts "$1" | awk '
        /^[ \t]*aliases \{/ { f = 1; next }
        f && /^[ \t]*\};/     { f = 0 }
        f
    ' | sed -n 's/^[[:space:]]*\([A-Za-z0-9_]*\) = "\(.*\)";$/\1=\2/p' | sort
}

# 从 dtb 提取 model
dtb_model() {
    dtb_dts "$1" | sed -n 's/^[[:space:]]*model = "\(.*\)";$/\1/p' | sed -n '1p'
}

# 两行集对比（无临时文件），输出差异明细
alias_diff() {
    awk -v a="$1" -v b="$2" 'BEGIN{
        n = split(a, x, "\n")
        for (i = 1; i <= n; i++) if (x[i] != "") L[x[i]] = 1
        m = split(b, y, "\n")
        for (i = 1; i <= m; i++) if (y[i] != "") F[y[i]] = 1
        for (k in L) if (!(k in F)) print "    运行态有、文件无：" k
        for (k in F) if (!(k in L)) print "    文件有、运行态无：" k
    }'
}

# ---------- 1. 运行态 DTB 标识 ----------
if [ -r "$DTB_COMPAT" ]; then
    CURR_COMPAT=$(tr '\000' '\n' < "$DTB_COMPAT" | sed -n '1p')
elif [ -r "$DTB_COMPAT_ALT" ]; then
    CURR_COMPAT=$(tr '\000' '\n' < "$DTB_COMPAT_ALT" | sed -n '1p')
else
    CURR_COMPAT="无法读取 /proc/device-tree"
fi

if [ -r "$LIVE_ROOT/model" ]; then
    CURR_MODEL=$(tr -d '\000' < "$LIVE_ROOT/model" 2>/dev/null)
fi

# ---------- 2. 自愈脚本状态与版本 ----------
if [ -x "$SELFHEAL_BIN" ]; then
    SELFHEAL_STATUS="已安装（可执行）"

    SELFHEAL_VER=$("$SELFHEAL_BIN" --version 2>/dev/null | sed -n '1p')
    if [ -z "$SELFHEAL_VER" ]; then
        SELFHEAL_VER=$("$SELFHEAL_BIN" -v 2>/dev/null | sed -n '1p')
    fi
    if [ -z "$SELFHEAL_VER" ]; then
        SELFHEAL_VER="已存在，但无法获取版本"
    fi
elif [ -f "$SELFHEAL_BIN" ]; then
    SELFHEAL_STATUS="存在但不可执行"
    SELFHEAL_VER="N/A"
else
    SELFHEAL_STATUS="不存在（无自愈脚本）"
    SELFHEAL_VER="N/A"
fi

# ---------- 3. fnEnv 指向的 dtb ----------
if [ -r "$FNENV" ]; then
    FNENV_RAW=$(sed -n 's/^[[:space:]]*fdtfile=//p' "$FNENV" | sed -n '1p' | tr -d '\r')
fi

if [ -n "$FNENV_RAW" ]; then
    case "$FNENV_RAW" in
        /*) FNENV_DTB="$FNENV_RAW" ;;
        *)  FNENV_DTB="$DTB_DIR/$FNENV_RAW" ;;
    esac
fi

# ---------- 4. 一致性判定 ----------
if [ -z "$FNENV_DTB" ]; then
    VERDICT="无法判定"
    HINT="未能从 $FNENV 解析出 fdtfile，请检查该文件是否存在、是否含 fdtfile 行"
elif [ ! -f "$FNENV_DTB" ]; then
    VERDICT="不一致"
    DETAIL="    fnEnv 指向的文件不存在：$FNENV_DTB"
    HINT="检查 /boot/fnEnv.txt 的 fdtfile 指向，修正后重启"
else
    FNENV_INFO=$(wc -c < "$FNENV_DTB" | tr -d ' ')" B"
    if command -v sha256sum >/dev/null 2>&1; then
        FNENV_INFO="$FNENV_INFO / sha256 $(sha256sum "$FNENV_DTB" | cut -c1-16)…"
    fi

    LIVE_AL=$(live_aliases)
    FILE_AL=$(dtb_aliases "$FNENV_DTB")
    FILE_MODEL=$(dtb_model "$FNENV_DTB")

    # 本次开机时刻，用于判断 dtb 是否在开机后被替换过
    BOOT_TS=0
    if [ -r /proc/uptime ]; then
        UP=$(cut -d. -f1 /proc/uptime | cut -d' ' -f1)
        NOW=$(date +%s)
        case "$UP" in
            ''|*[!0-9]*) UP=0 ;;
        esac
        BOOT_TS=$((NOW - UP))
    fi
    DTB_MTIME=$(stat -c %Y "$FNENV_DTB" 2>/dev/null)
    case "$DTB_MTIME" in
        ''|*[!0-9]*) DTB_MTIME=0 ;;
    esac

    if [ -z "$FILE_AL" ] && [ -z "$FILE_MODEL" ]; then
        # 没有 dtc，退化为弱判定
        if [ "$DTB_MTIME" -gt "$BOOT_TS" ] && [ "$BOOT_TS" -gt 0 ]; then
            VERDICT="不一致（弱判定）"
            DETAIL="    该 dtb 的修改时间晚于本次开机时刻，内容疑似在开机后被替换"
            HINT="缺少 dtc，无法逐项比对；按时间戳判断需要重启后才能生效"
        else
            VERDICT="无法判定"
            HINT="缺少 dtc，无法解析 dtb；只能确认文件存在与时间戳"
        fi
    else
        AL_DIFF=$(alias_diff "$LIVE_AL" "$FILE_AL")
        MODEL_NOTE=""
        if [ -n "$FILE_MODEL" ] && [ "$CURR_MODEL" != "$FILE_MODEL" ]; then
            MODEL_NOTE="    model 不同：运行态 [$CURR_MODEL] / 文件 [$FILE_MODEL]"
        fi

        if [ -z "$AL_DIFF" ] && [ -z "$MODEL_NOTE" ]; then
            VERDICT="一致"
            if [ "$DTB_MTIME" -gt "$BOOT_TS" ] && [ "$BOOT_TS" -gt 0 ]; then
                DETAIL="    内容一致，但文件在本次开机后被重写过（内容未变，无需处理）"
            fi
        else
            VERDICT="不一致"
            DETAIL=$(printf '%s\n%s' "$AL_DIFF" "$MODEL_NOTE" | sed '/^[[:space:]]*$/d')
            if [ "$DTB_MTIME" -gt "$BOOT_TS" ] && [ "$BOOT_TS" -gt 0 ]; then
                DETAIL="$DETAIL
    该 dtb 的修改时间晚于本次开机时刻，属于开机后替换、尚未生效"
            fi
            HINT="当前运行的 DTB 与 fnEnv 指向的不是同一个，请检查 /boot/fnEnv.txt 后重启"
        fi
    fi
fi

# ---------- 5. rtc0 别名与节点 ----------
RTC0_LINE="未声明"
RTC0_NODE=""
RTC0_PATH=""
if [ -r "$LIVE_ROOT/aliases/rtc0" ]; then
    RTC0_PATH=$(tr -d '\000' < "$LIVE_ROOT/aliases/rtc0")
    RTC0_LINE="$RTC0_PATH"
    if [ -d "$LIVE_ROOT$RTC0_PATH" ]; then
        RTC0_NODE="节点存在"
    else
        RTC0_NODE="节点不存在（别名指向空）"
    fi
fi

# ---------- 6. 硬件清单核对 ----------
BLK_DTS=""
OK_N=0
NG_N=0

# 截取 dts 中某个节点块（含嵌套）
blk() {
    printf '%s\n' "$BLK_DTS" | awk -v h="$1" '
        !f && $0 ~ h { f = 1; d = 0 }
        f {
            print
            d += gsub(/\{/, "{")
            d -= gsub(/\}/, "}")
            if (d <= 0) exit
        }
    '
}

in_dts() { printf '%s\n' "$BLK_DTS" | grep -q -- "$1"; }

ok() { printf '%s\n' "[正确] $1 —— $2"; OK_N=$((OK_N + 1)); }
ng() { printf '%s\n' "[错误] $1 —— $2"; NG_N=$((NG_N + 1)); }

hw_check() {
    # 1. RTC
    if in_dts 'compatible = "haoyu,hym8563"'; then
        case "$FILE_AL" in
            *"rtc0=/i2c@fdd40000/rtc@51"*)
                ok "RTC HYM8563" "在 i2c0(0xfdd40000) 地址 0x51，aliases rtc0 指向正确" ;;
            *)
                ng "RTC HYM8563" "节点存在，但 aliases rtc0 缺失或未指向 i2c0/0x51（挂错总线或未定名）" ;;
        esac
    else
        ng "RTC HYM8563" "dtb 中没有 hym8563 节点，该 RTC 不会注册"
    fi

    # 2. PMIC
    if in_dts 'compatible = "rockchip,rk809"'; then
        ok "PMIC RK809" "在 i2c0 上，含 regulator 子节点"
    else
        ng "PMIC RK809" "未找到 rk809 节点，各供电域无法建立"
    fi

    # 3. 有线网口（S2 只有 PCIe 2.5G 一路；两路 gmac 基线为 disabled）
    G_ALL=$(printf '%s\n' "$BLK_DTS" | grep -c 'rockchip,rk3568-gmac')
    G_ON=0
    for a in fe2a0000 fe010000; do
        if blk "^[ \t]*ethernet@$a [{]" | grep -q 'status = "okay"'; then
            G_ON=$((G_ON + 1))
        fi
    done
    if [ "$G_ALL" -eq 2 ] && [ "$G_ON" -eq 0 ]; then
        ok "有线网口" "仅 RTL8125 2.5G 一路；两路 gmac 均 disabled（符合基线）"
    else
        ng "有线网口" "gmac 节点 ${G_ALL}/2，其中被启用 ${G_ON} 路（基线：两路全 disabled）"
    fi

    # 4. PCIe 控制器
    P=$(printf '%s\n' "$BLK_DTS" | grep -c 'pcie@fe2[678]0000 [{]')
    if [ "$P" -ge 3 ]; then
        ok "PCIe 控制器" "fe260000 / fe270000 / fe280000 共 ${P} 个"
    else
        ng "PCIe 控制器" "只找到 ${P} 个，应为 3 个"
    fi

    # 5. PCIe 2.5G 网卡
    if in_dts 'pci10ec,8125'; then
        ok "PCIe 网卡" "RTL8125 2.5G（pci10ec,8125）"
    else
        ng "PCIe 网卡" "未找到 RTL8125 节点"
    fi

    # 6. eMMC
    if blk '^[ \t]*mmc@fe310000 [{]' | grep -q 'status = "okay"'; then
        ok "eMMC" "mmc@fe310000（dwcmshc）status=okay"
    else
        ng "eMMC" "mmc@fe310000 缺失或未启用"
    fi

    # 7. SD 卡
    if blk '^[ \t]*mmc@fe2b0000 [{]' | grep -q 'status = "okay"'; then
        ok "SD 卡" "mmc@fe2b0000 status=okay"
    else
        ng "SD 卡" "mmc@fe2b0000 缺失或未启用"
    fi

    # 8. SATA
    SATA_N=0
    for a in fc400000 fc800000; do
        if blk "^[ \t]*sata@$a [{]" | grep -q 'status = "okay"'; then
            SATA_N=$((SATA_N + 1))
        fi
    done
    if [ "$SATA_N" -eq 2 ]; then
        ok "SATA" "sata@fc400000 / fc800000 均 status=okay"
    else
        ng "SATA" "只有 ${SATA_N}/2 个控制器启用"
    fi

    # 9. USB3
    USB3_N=0
    for a in fcc00000 fd000000; do
        if blk "^[ \t]*usb@$a [{]" | grep -q 'status = "okay"'; then
            USB3_N=$((USB3_N + 1))
        fi
    done
    if [ "$USB3_N" -eq 2 ]; then
        ok "USB3" "usb@fcc00000 / fd000000 均 status=okay"
    else
        ng "USB3" "只有 ${USB3_N}/2 个控制器启用"
    fi

    # 10. USB2
    EH=$(printf '%s\n' "$BLK_DTS" | grep -c 'compatible = "generic-ehci"')
    OH=$(printf '%s\n' "$BLK_DTS" | grep -c 'compatible = "generic-ohci"')
    if [ "$EH" -ge 2 ] && [ "$OH" -ge 2 ]; then
        ok "USB2" "ehci ×${EH} + ohci ×${OH}"
    else
        ng "USB2" "ehci ×${EH} / ohci ×${OH}，应各 2 组"
    fi

    # 11. 风扇
    if blk '^[ \t]*pwm-fan [{]' | grep -q 'cooling-levels = <0x00 0x4c 0x80 0xb2 0xe0 0xff>'; then
        ok "风扇 PWM" "pwm-fan 六档 0/76/128/178/224/255"
    else
        ng "风扇 PWM" "pwm-fan 缺失或 cooling-levels 与基线不一致"
    fi

    # 12. 温控
    TRIP_N=0
    for tp in 0x11170 0x124f8 0x14c08 0x17318; do
        if in_dts "temperature = <$tp>"; then
            TRIP_N=$((TRIP_N + 1))
        fi
    done
    TSHUT=$(blk '^[ \t]*tsadc@fe710000 [{]' | sed -n 's/.*hw-tshut-temp = <\(.*\)>;/\1/p' | sed -n '1p')
    if [ "$TRIP_N" -eq 4 ] && [ "$TSHUT" = "0x19a28" ]; then
        ok "温控 tsadc" "trips 70/75/85/95℃，硬件关断 105℃"
    else
        ng "温控 tsadc" "trip 命中 ${TRIP_N}/4，hw-tshut=${TSHUT}（基线 0x19a28=105℃）"
    fi

    # 13. 状态灯
    if in_dts 'compatible = "gpio-leds"'; then
        ok "状态灯" "gpio-leds 已声明"
    else
        ng "状态灯" "未找到 gpio-leds 节点"
    fi

    # 14. HDMI 输出（vop + dw-hdmi，伴生 i2s 声卡；开机自检信息流与 IP 显示走这里，不可禁用）
    HDMI_OK=1
    blk '^[ \t]*hdmi@fe0a0000 [{]' | grep -q 'status = "okay"' || HDMI_OK=0
    blk '^[ \t]*vop@fe040000 [{]' | grep -q 'status = "okay"' || HDMI_OK=0
    in_dts 'compatible = "simple-audio-card"' || HDMI_OK=0
    if [ "$HDMI_OK" -eq 1 ]; then
        ok "HDMI 输出" "vop + dw-hdmi + 伴生 i2s 声卡均启用（开机自检/IP 显示依赖此项）"
    else
        ng "HDMI 输出" "vop / dw-hdmi / 伴生声卡 有一项未启用，开机信息流会看不到"
    fi

    # 15. GPU
    if blk '^[ \t]*gpu@fde60000 [{]' | grep -q 'status = "okay"'; then
        ok "GPU" "Mali Bifrost status=okay"
    else
        ng "GPU" "gpu@fde60000 缺失或未启用"
    fi

    # 16. VPU 硬解
    if in_dts 'compatible = "rockchip,rk3568-vpu"'; then
        ok "视频硬解 VPU" "rockchip,rk3568-vpu 已声明"
    else
        ng "视频硬解 VPU" "未找到 VPU 节点"
    fi

    # 17. RGA
    if in_dts 'compatible = "rockchip,rk3568-rga'; then
        ok "2D 加速 RGA" "rockchip,rk3568-rga 已声明"
    else
        ng "2D 加速 RGA" "未找到 RGA 节点"
    fi

    # 18. NPU
    if blk '^[ \t]*npu@fde40000 [{]' | grep -q 'status = "okay"' && in_dts 'rockchip,rk3568-rknpu'; then
        ok "NPU" "npu@fde40000（rk3568-rknpu）status=okay"
    else
        ng "NPU" "npu@fde40000 缺失或未启用"
    fi

    # 19. 硬件随机数
    if blk '^[ \t]*rng@fe388000 [{]' | grep -q 'status = "okay"'; then
        ok "硬件随机数" "cryptov2-rng status=okay"
    else
        ng "硬件随机数" "rng@fe388000 缺失或未启用"
    fi
}

# ---------- 7. 输出报告 ----------
printf '%s\n' "==== S2 状态检测报告 ===="
printf '%s\n' "自愈脚本状态：${SELFHEAL_STATUS}"
printf '%s\n' "自愈版本：${SELFHEAL_VER}"
printf '%s\n' "当前运行 DTB compatible：${CURR_COMPAT}"
printf '%s\n' "当前运行 DTB model：${CURR_MODEL}"
if [ -n "$FNENV_DTB" ]; then
    if [ -n "$FNENV_INFO" ]; then
        printf '%s\n' "fnEnv 指向：${FNENV_RAW} (${FNENV_INFO})"
    else
        printf '%s\n' "fnEnv 指向：${FNENV_RAW}"
    fi
else
    printf '%s\n' "fnEnv 指向：未解析到 fdtfile"
fi

printf '%s\n' ""
printf '%s\n' "==== DTB 硬件配置核对（基线 dtb-r2） ===="
if [ -n "$FNENV_DTB" ] && [ -f "$FNENV_DTB" ] && command -v dtc >/dev/null 2>&1; then
    BLK_DTS=$(dtb_dts "$FNENV_DTB")
fi
if [ -n "$BLK_DTS" ]; then
    hw_check
    printf '%s\n' "汇总：正确 ${OK_N} 项 / 错误 ${NG_N} 项"
else
    printf '%s\n' "无法展开 dtb（缺少 dtc 或文件不可读），跳过硬件核对"
fi

printf '%s\n' ""
printf '%s\n' "运行态 rtc0 别名：${RTC0_LINE}${RTC0_NODE:+（${RTC0_NODE}）}"
printf '%s\n' "DTB 一致性：${VERDICT}"
if [ -n "$DETAIL" ]; then
    printf '%s\n' "$DETAIL"
fi
if [ -n "$HINT" ]; then
    printf '%s\n' "提示：${HINT}"
fi
printf '%s\n' "========================"

exit 0