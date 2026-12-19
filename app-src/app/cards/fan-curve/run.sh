#!/bin/bash
# =============================================================
# fan-curve 卡片执行端（曲线锚点的唯一写面）
#
#   status   读 /etc/s2hwctl/fan.conf + /var/lib/s2hwctl/fan-status，回显预置与实测
#   apply    写 /etc/s2hwctl/fan.conf（白名单键），由 s2hw-daemon 下一拍生效
#
# 四个方案（MODE 决定守护怎么干）：
#   quiet / performance / custom  → MODE=auto，守护按锚点算百分比，落 DTB 冷却档位
#                                  （cooling_device/cur_state，档位值来自 cooling-levels）
#   native（系统默认）            → MODE=native，把风扇交回系统后守护不再写，锚点原样留着：
#                                  · 设备有 fnOS 自带风扇服务 pwm-fancontrol 且真能起来 → 恢复它
#                                  · 否则把 thermal_zone/mode 恢复 enabled，交回内核 thermal
#                                    （本机 board.json 与设备树不匹配，服务一直 failed，走这条）
#
# 口径（1.4.0 起，去补丁化）：
#   本卡片        = 曲线来源，只产出"温度 → 百分比"的锚点
#   s2hw-daemon   = 唯一执行层：接管前关 governor（thermal_zone/mode=disabled），
#                   再按锚点写 cooling_device 的 cur_state；退出/停用/卸载恢复 mode=enabled
#   内核 thermal  = 系统兜底：mode=enabled 时按 DTB 分档（r1：70/75℃ 起转提档、85℃ 降频）与 cooling-levels 自己调档；
#                   不写 pwm1_enable（该驱动不实现标准语义），也不直写 pwm1
#
# 本卡片【不】做这些事：
#   × 写 /etc/fan-control.conf / /var/lib/fan-driver/params.conf（厂商驱动已退场）
#   × 调 fanctl / 重启 fan-control / fan-policy（没有这些服务了）
#   × 直接写 PWM / sysfs（那是守护的活，卡片只给意图）
# =============================================================
set -u
OP="${1:-status}"
PJ="${2-}"
[ -z "$PJ" ] && PJ='{}'

CONF="${FAN_CONF:-/etc/s2hwctl/fan.conf}"
STATUS="${FAN_STATUS:-/var/lib/s2hwctl/fan-status}"
SSD_CONF="${SSD_GUARD_CONF:-/etc/s2hwctl/thermal-ssd.conf}"   # [ssd-guard]

# ---------- 小工具 ----------
jstr() {   # jstr 键 JSON → 字符串值（去掉引号与转义）
    printf '%s' "$2" | tr -d '\n' \
        | sed -n 's/.*"'"$1"'"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -1 | tr -d '\\'
}
jnum() {   # jnum 键 JSON → 数字（取不到给空）
    printf '%s' "$2" | tr -d '\n' \
        | sed -n 's/.*"'"$1"'"[[:space:]]*:[[:space:]]*\([0-9]\{1,\}\).*/\1/p' | head -1
}
num() {    # num 值 下限 上限 默认值 → 夹到区间内
    local v="$1"
    case "$v" in ''|*[!0-9]*) v="$4" ;; esac
    [ "$v" -lt "$2" ] 2>/dev/null && v="$2"
    [ "$v" -gt "$3" ] 2>/dev/null && v="$3"
    printf '%s' "$v"
}
nz() {     # 空值 / 非数字输出 null，保证 JSON 合法（温度是浮点，小数点必须放行）
    case "$1" in ''|*[!0-9.-]*) echo null ;; *) echo "$1" ;; esac
}
kv() {     # 只读 fan.conf 的键（剥注释/空格）
    [ -r "$CONF" ] || return 0
    sed -n 's/^'"$1"'=//p' "$CONF" | head -1 | sed 's/#.*//' | tr -d ' \t\r'
}
skv() {    # 读守护写的实时快照
    [ -r "$STATUS" ] || return 0
    sed -n 's/^'"$1"'=//p' "$STATUS" | head -1 | tr -d ' \t\r'
}

# [ssd-guard] SSD 温度开关（IGNORE_SSD_TEMP）：1 = SSD / NVMe 只显示、不参与调速
ssd_on() {
    local v
    [ -r "$SSD_CONF" ] || { echo 0; return 0; }
    v=$(sed -n 's/^IGNORE_SSD_TEMP=//p' "$SSD_CONF" | head -1 | sed 's/#.*//' | tr -d ' \t\r"')
    case "$v" in 1|on|yes|true) echo 1 ;; *) echo 0 ;; esac
}

# 执行层是否已带 [ssd-guard] 判定：没打补丁时开关只写配置、不生效
ssd_engine() {
    grep -qsF '[ssd-guard]' /usr/local/bin/s2hw-daemon 2>/dev/null && echo 1 || echo 0
}

# 执行层是否在位：任何一个 hwmon 暴露 pwm1（pwmfan / pwm-fan 标签优先，但不写死）
fan_hwmon() {
    local h
    for h in /sys/class/hwmon/hwmon*; do
        [ -e "$h/pwm1" ] || continue
        case "$(cat "$h/name" 2>/dev/null)" in
            pwm-fan|pwmfan) echo "$h"; return 0 ;;
        esac
    done
    for h in /sys/class/hwmon/hwmon*; do
        [ -e "$h/pwm1" ] && { echo "$h"; return 0; }
    done
    return 1
}
capable() { fan_hwmon >/dev/null 2>&1; }

# fnOS 自带的风扇服务：安装本应用时被临时停用（卸载时恢复）。
# 「系统默认」要还的正是它；本应用其它方案要占着风扇，所以反过来把它停用。
NF_UNIT="pwm-fancontrol"
nf_unit_exists() {
    [ -d /run/systemd/system ] || return 1
    command -v systemctl >/dev/null 2>&1 || return 1
    systemctl list-unit-files 2>/dev/null | grep -q "^${NF_UNIT}.service"
}

# 预置（与内置卡同口径）
preset_quiet()       { PH1=42; PH2=48; PH3=52; PH4=55; PHD2=30; PHD3=70; PC1=60; PC2=65; PC3=72; PC4=80; PCD2=30; PCD3=70; }
preset_performance() { PH1=40; PH2=45; PH3=50; PH4=55; PHD2=50; PHD3=85; PC1=60; PC2=65; PC3=75; PC4=80; PCD2=60; PCD3=85; }

UI_MODE=""
read_ui_mode() {
    local t
    t=$(kv FAN_UI_MODE)
    case "$t" in quiet|performance|custom|native) UI_MODE="$t"; return 0 ;; esac
    t=$(kv TEMP_PROFILE)
    case "$t" in quiet|performance|custom|native) UI_MODE="$t"; return 0 ;; esac
    UI_MODE="quiet"
}

# ---------- status ----------
do_status() {
    local h1 h2 h3 h4 hd2 hd3 c1 c2 c3 c4 cd2 cd3
    local duty src cpu hdd tsrc pwr exec note="" nkind="" nok own dmin=30 ply="curve" ssd=0 ssdeng=0

    h1=$(kv HDD_T1); h2=$(kv HDD_T2); h3=$(kv HDD_T3); h4=$(kv HDD_T4)
    hd2=$(kv HDD_D2); hd3=$(kv HDD_D3)
    c1=$(kv CPU_T1); c2=$(kv CPU_T2); c3=$(kv CPU_T3); c4=$(kv CPU_T4)
    cd2=$(kv CPU_D2); cd3=$(kv CPU_D3)
    [ -z "$h1" ] && { preset_quiet; h1=$PH1; h2=$PH2; h3=$PH3; h4=$PH4; hd2=$PHD2; hd3=$PHD3; }
    [ -z "$h2" ] && h2=$h1; [ -z "$h3" ] && h3=$h2; [ -z "$h4" ] && h4=$h3
    [ -z "$hd2" ] && hd2=$dmin; [ -z "$hd3" ] && hd3=100
    [ -z "$c1" ] && { preset_quiet; c1=$PC1; c2=$PC2; c3=$PC3; c4=$PC4; cd2=$PCD2; cd3=$PCD3; }
    [ -z "$c2" ] && c2=$c1; [ -z "$c3" ] && c3=$c2; [ -z "$c4" ] && c4=$c3
    [ -z "$cd2" ] && cd2=$dmin; [ -z "$cd3" ] && cd3=100

    read_ui_mode
    ssd=$(ssd_on); ssdeng=$(ssd_engine)   # [ssd-guard]
    duty=$(skv duty_pct); src=$(skv source); cpu=$(skv cpu_temp); hdd=$(skv hdd_max_temp)
    tsrc=$(skv hdd_source); pwr=$(skv hdd_pwr); nok=$(skv native_ok); own=$(kv NATIVE_OWNER)

    if ! capable; then
        exec="none"
        if [ "$UI_MODE" = "native" ]; then
            # 没有 pwm-fan 时「系统默认」是天然成立的：守护本来就没有 pwm1 可写，
            # 风扇要么走 /sys/class/pwm 由别的程序直控，要么压根没在后端出现。
            ply="native"
            note="系统默认：本机没有 pwm-fan（/sys/class/hwmon 下无 pwm1），风扇由 /sys/class/pwm 或别的温控程序管；本卡不参与，也不会去抢。"; nkind="info"
        else
            note="未找到 pwm-fan（/sys/class/hwmon 下没有 pwm1）：本卡只存下配置，不会真的改转速。"
        fi
    elif [ "$UI_MODE" = "native" ]; then
        # 系统默认的接管方（NATIVE_OWNER）：service=fnOS 原生风扇服务，kernel=内核 thermal。
        # native_ok 由守护交接后写进快照（1=交出去了，0=没切成，空=还没到下一拍）
        exec="hwmon"; ply="native"
        if [ "$own" = "service" ]; then
            note="系统默认：已交回 fnOS 原生风扇服务（${NF_UNIT}），本卡与守护都不写转速；另装了温控程序以它为准。注意：系统侧只有 CPU 温控，硬盘温度不参与调速。"; nkind="info"
        else
            case "$nok" in
                2)  note="系统默认：本机带内嵌温控（镜像内建 s2-fan-hdd），风扇交回它 —— SoC 70/75/85 与硬盘 45/50/55 两路取高，governor 由它 hold 住（单写者），本卡与守护都不再产出去调。想自定义就选任一曲线方案（管家重新接管，引擎自动让位）。"; nkind="info" ;;
                1)  note="系统默认：governor 已恢复（thermal_zone/mode=enabled），风扇交回内核 thermal —— 按 DTB 本机分档：70℃ 起转（0~50%），75℃ 提到 70~100%，85℃ 降频，95℃ 有序关机；本卡不再产出去调。注意：内核只跟 CPU 温度，DTB 没有硬盘温控通道，硬盘再热风扇也不会加速；盘多的机器建议留在曲线方案。"; nkind="info" ;;
                0)  note="系统默认没切成：thermal_zone 的 mode 写不进 enabled（或本机没有 pwm-fan 冷却链路），守护仍按曲线调速。"; nkind="warn" ;;
                *)  note="系统默认：正在等守护交接（≤4 秒）；交接后本卡不再产出去调。注意：系统侧只有 CPU 温控，硬盘温度不参与调速。"; nkind="info" ;;
            esac
        fi
    else
        exec="hwmon"
        case "$src" in
            thermal) note="CPU 已达内核 passive trip，守护按兜底线给 100%；本卡锚点此时不参与。"; nkind="warn";;
            *)       note="";;
        esac
    fi

    printf '{"ok":true,"data":{"mode":"%s","policy":"%s","duty_pct":%s,"source":"%s","hdd_source":"%s","hdd_pwr":"%s","cpu_temp":%s,"hdd_max_temp":%s,"exec":"%s","duty_min":%s,"native_ok":%s,"conf":{"POLICY":"%s","HDD_T1":%s,"HDD_T2":%s,"HDD_T3":%s,"HDD_T4":%s,"HDD_D2":%s,"HDD_D3":%s,"CPU_T1":%s,"CPU_T2":%s,"CPU_T3":%s,"CPU_T4":%s,"CPU_D2":%s,"CPU_D3":%s},"dflt":{"quiet":{"h":[42,48,52,55],"hd":[30,70],"c":[60,65,72,80],"cd":[30,70]},"performance":{"h":[40,45,50,55],"hd":[50,85],"c":[60,65,75,80],"cd":[60,85]}},"note":"%s","note_kind":"%s","ignore_ssd":%s,"ssd_engine":%s}}\n' \
        "$UI_MODE" "$ply" "$(nz "$duty")" "$(printf '%s' "$src" | tr -d '"\\')" \
        "$(printf '%s' "$tsrc" | tr -d '"\\')" "$(printf '%s' "$pwr" | tr -d '"\\')" \
        "$(nz "$cpu")" "$(nz "$hdd")" "$exec" "$dmin" "$(nz "$nok")" "$ply" \
        "$h1" "$h2" "$h3" "$h4" "$hd2" "$hd3" "$c1" "$c2" "$c3" "$c4" "$cd2" "$cd3" \
        "$(printf '%s' "$note" | tr -d '"\\')" "$nkind" "$ssd" "$ssdeng"
}

# ---------- apply ----------
do_apply() {
    local md ply mkey NOWN
    md=$(jstr mode "$PJ")
    case "$md" in
        quiet|performance|custom) ;;
        native|system|kernel|default) md="native" ;;
        *) md="quiet" ;;
    esac
    UI_MODE="$md"
    if [ "$md" = "native" ]; then ply="native"; mkey="native"; else ply="curve"; mkey="auto"; fi

    # 系统默认的接管方：fnOS 自带风扇服务在、且真能跑起来 → 交给它（安装期被本应用停用过，
    # 这里恢复）；起不来的（本机 board.json 的 model.id=nanopi-r5s 与设备树不匹配，
    # pwm-fancontrol 一直 failed）就退回安装期状态，交回内核 thermal —— 后者才是本机的
    # 系统兜底（thermal_zone0 mode=enabled，按 DTB cooling-levels 调速）。
    # 曲线方案相反：把这个服务重新停用，回到本应用的控制。
    NOWN=""
    if [ "$md" = "native" ]; then
        if nf_unit_exists; then
            systemctl enable --now "$NF_UNIT" >/dev/null 2>&1
            if systemctl is-active --quiet "$NF_UNIT" 2>/dev/null; then
                NOWN="service"
            else
                systemctl disable "$NF_UNIT" >/dev/null 2>&1
            fi
        fi
        [ -n "$NOWN" ] || NOWN="kernel"
    elif nf_unit_exists && systemctl is-active --quiet "$NF_UNIT" 2>/dev/null; then
        systemctl disable --now "$NF_UNIT" >/dev/null 2>&1
    fi

    if [ "$md" = "native" ]; then
        # 系统默认：锚点原样留着（切回任一曲线方案还能接着用），只把 MODE 改成 native，
        # 并写明接管方（NATIVE_OWNER）。守护据此把 pwm1 交出去，本卡从此不再产出去调。
        H1=$(kv HDD_T1); H2=$(kv HDD_T2); H3=$(kv HDD_T3); H4=$(kv HDD_T4)
        D2V=$(kv HDD_D2); D3V=$(kv HDD_D3)
        C1=$(kv CPU_T1); C2=$(kv CPU_T2); C3=$(kv CPU_T3); C4=$(kv CPU_T4)
        CD2V=$(kv CPU_D2); CD3V=$(kv CPU_D3)
        preset_quiet
        [ -z "$H1" ] && H1=$PH1
        [ -z "$H2" ] && H2=$PH2
        [ -z "$H3" ] && H3=$PH3
        [ -z "$H4" ] && H4=$PH4
        [ -z "$D2V" ] && D2V=$PHD2
        [ -z "$D3V" ] && D3V=$PHD3
        [ -z "$C1" ] && C1=$PC1
        [ -z "$C2" ] && C2=$PC2
        [ -z "$C3" ] && C3=$PC3
        [ -z "$C4" ] && C4=$PC4
        [ -z "$CD2V" ] && CD2V=$PCD2
        [ -z "$CD3V" ] && CD3V=$PCD3
    elif [ "$md" = "performance" ]; then
        preset_performance
        H1=$PH1; H2=$PH2; H3=$PH3; H4=$PH4; D2V=$PHD2; D3V=$PHD3
        C1=$PC1; C2=$PC2; C3=$PC3; C4=$PC4; CD2V=$PCD2; CD3V=$PCD3
    elif [ "$md" = "quiet" ]; then
        preset_quiet
        H1=$PH1; H2=$PH2; H3=$PH3; H4=$PH4; D2V=$PHD2; D3V=$PHD3
        C1=$PC1; C2=$PC2; C3=$PC3; C4=$PC4; CD2V=$PCD2; CD3V=$PCD3
    else
        # 自定义：夹到安全区间，并强制单调（T1<T2<T3<T4，D2<=D3）
        H1=$(num "$(jnum HDD_T1 "$PJ")" 30 54 42)
        H2=$(num "$(jnum HDD_T2 "$PJ")" $((H1 + 1)) 55 48)
        H3=$(num "$(jnum HDD_T3 "$PJ")" $((H2 + 1)) 56 52)
        H4=$(num "$(jnum HDD_T4 "$PJ")" $((H3 + 1)) 60 55)
        C1=$(num "$(jnum CPU_T1 "$PJ")" 40 84 60)
        C2=$(num "$(jnum CPU_T2 "$PJ")" $((C1 + 1)) 85 65)
        C3=$(num "$(jnum CPU_T3 "$PJ")" $((C2 + 1)) 86 72)
        C4=$(num "$(jnum CPU_T4 "$PJ")" $((C3 + 1)) 90 80)
        local dmin
        dmin=$(kv FAN_DUTY_MIN); [ -z "$dmin" ] && dmin=30
        D2V=$(num "$(jnum HDD_D2 "$PJ")" "$dmin" 100 "$dmin")
        D3V=$(num "$(jnum HDD_D3 "$PJ")" "$D2V" 100 70)
        CD2V=$(num "$(jnum CPU_D2 "$PJ")" "$dmin" 100 "$dmin")
        CD3V=$(num "$(jnum CPU_D3 "$PJ")" "$CD2V" 100 70)
    fi

    mkdir -p "$(dirname "$CONF")" 2>/dev/null

    # 白名单键 + 保留其它键（用户手工加的注释/键原样留着）
    local tmp="$CONF.tmp.$$"
    {
        echo "# 由 fan-curve 卡片写入 $(date '+%Y-%m-%d %H:%M:%S')（四方案 · 双路 4 锚点）"
        echo "POLICY=$ply"
        echo "MODE=$mkey"
        if [ "$md" = "native" ]; then echo "NATIVE_OWNER=$NOWN"; fi
        echo "TEMP_PROFILE=$UI_MODE"
        echo "FAN_UI_MODE=$UI_MODE"
        echo "HDD_T1=$H1"
        echo "HDD_T2=$H2"
        echo "HDD_T3=$H3"
        echo "HDD_T4=$H4"
        echo "HDD_D2=$D2V"
        echo "HDD_D3=$D3V"
        echo "CPU_T1=$C1"
        echo "CPU_T2=$C2"
        echo "CPU_T3=$C3"
        echo "CPU_T4=$C4"
        echo "CPU_D2=$CD2V"
        echo "CPU_D3=$CD3V"
        if [ -r "$CONF" ]; then
            grep -vE '^(POLICY|MODE|NATIVE_OWNER|FAN_UI_MODE|TEMP_PROFILE|HDD_T1|HDD_T2|HDD_T3|HDD_T4|HDD_D2|HDD_D3|CPU_T1|CPU_T2|CPU_T3|CPU_T4|CPU_D2|CPU_D3)=' "$CONF" \
                | grep -vE '^# 由 fan-curve 卡片写入' || true
        fi
    } > "$tmp" 2>/dev/null
    if [ ! -s "$tmp" ]; then
        rm -f "$tmp" 2>/dev/null
        printf '{"ok":false,"msg":"写入 %s 失败（权限或磁盘）"}\n' "$CONF"
        exit 0
    fi
    mv -f "$tmp" "$CONF" 2>/dev/null || {
        rm -f "$tmp" 2>/dev/null
        printf '{"ok":false,"msg":"写入 %s 失败（权限或磁盘）"}\n' "$CONF"
        exit 0
    }

    # [ssd-guard] 开关跟曲线同一次保存：只认 0/1，写独立配置，守护下一拍重读
    local sv stmp
    sv=$(jnum IGNORE_SSD_TEMP "$PJ")
    case "$sv" in 0|1) ;; *) sv="" ;; esac
    if [ -n "$sv" ]; then
        mkdir -p "$(dirname "$SSD_CONF")" 2>/dev/null
        stmp="$SSD_CONF.tmp.$$"
        {
            echo "# SSD 温度过滤（由 fan-curve 卡片写入 $(date '+%Y-%m-%d %H:%M:%S')）"
            echo "# 1 = SSD / NVMe 返回的温度不参与风扇调速；0 = 所有盘都参与"
            echo "IGNORE_SSD_TEMP=$sv"
        } > "$stmp" 2>/dev/null
        if [ -s "$stmp" ]; then
            mv -f "$stmp" "$SSD_CONF" 2>/dev/null || rm -f "$stmp" 2>/dev/null
        else
            rm -f "$stmp" 2>/dev/null
        fi
    fi

    if ! capable; then
        if [ "$md" = "native" ]; then
            printf '{"ok":true,"msg":"已切到系统默认并保存：本机没有 pwm-fan（无 pwm1），本卡与守护本来就不写转速；曲线锚点原样保留。","data":{"mode":"native","policy":"native","duty_pct":null}}\n'
            exit 0
        fi
        printf '{"ok":false,"msg":"已保存到 %s，但未生效：本机没有 pwm-fan（/sys/class/hwmon 下无 pwm1）。"}\n' "$CONF"
        exit 0
    fi

    local msg
    if [ "$md" = "native" ]; then
        if [ "$NOWN" = "service" ]; then
            msg="已交回系统：MODE=native，已恢复 fnOS 原生风扇服务 ${NF_UNIT}，s2hw-daemon 不再写 pwm1；曲线锚点原样保留"
        else
            msg="已交回系统：MODE=native，s2hw-daemon 下一拍（≤4 秒）把 pwm1 交回内核 thermal 并停止干预；曲线锚点原样保留"
        fi
    else
        msg=$(printf '已应用：%s · CPU %s/%s/%s/%s · 硬盘 %s/%s/%s/%s；s2hw-daemon 下一拍（≤4 秒）按新曲线调速' \
            "$UI_MODE" "$C1" "$C2" "$C3" "$C4" "$H1" "$H2" "$H3" "$H4")
    fi
    # [ssd-guard] 把开关结果拼进提示，别让人以为没存
    if [ -n "${sv:-}" ]; then
        if [ "$sv" = "1" ]; then msg="$msg；SSD 温度：只让 HDD 参与"; else msg="$msg；SSD 温度：全部参与"; fi
    fi
    printf '{"ok":true,"msg":"%s","data":{"mode":"%s","policy":"%s","duty_pct":%s}}\n' \
        "$msg" "$UI_MODE" "$ply" "$(nz "$(skv duty_pct)")"
}

case "$OP" in
    status) do_status ;;
    apply)  do_apply ;;
    read|get|info|list) do_status ;;
    *) printf '{"ok":false,"msg":"不支持的 op：%s"}\n' "$(printf '%s' "$OP" | tr -d '"\\')" ;;
esac
