#!/bin/bash
# s2-power-schedule.sh —— 定时开关机（标准 RTC 唤醒 + systemd timer，与板型无关）
# 用法: s2-power-schedule.sh apply|status|clear
#
#   /etc/s2-power-schedule.conf:
#     ENABLED=0|1
#     SHUTDOWN_TIME=HH:MM     每天关机
#     BOOT_TIME=HH:MM         每天 RTC 唤醒开机（写 /sys/class/rtc/rtc*/wakealarm）
#
# 不写任何厂商 hook、不碰 DTB、不 chattr；卸载时 clear 即可完整还原。
set -u

CONF=${S2_POWER_SCHED_CONF:-/etc/s2-power-schedule.conf}
UNIT_DIR=/etc/systemd/system
HELPER=/usr/local/sbin/s2-power-wake.sh
RTC_WAKE=""

kv() { sed -n "s/^$1=//p" "$CONF" 2>/dev/null | tail -1; }

rtc_path() {
    for p in /sys/class/rtc/rtc*/wakealarm; do
        [ -w "$p" ] && { echo "$p"; return 0; }
    done
    return 1
}

write_units() {
    local shut boot
    shut=$(kv SHUTDOWN_TIME); boot=$(kv BOOT_TIME)
    mkdir -p "$UNIT_DIR"

    cat > "$UNIT_DIR/s2-power-shutdown.service" <<'EOF'
[Unit]
Description=s2hwctl scheduled shutdown
[Service]
Type=oneshot
ExecStart=/bin/systemctl poweroff
EOF

    cat > "$UNIT_DIR/s2-power-shutdown.timer" <<EOF
[Unit]
Description=s2hwctl daily shutdown at ${shut}
[Timer]
OnCalendar=*-*-* ${shut}:00
Persistent=false
[Install]
WantedBy=timers.target
EOF

    cat > "$HELPER" <<'EOF'
#!/bin/bash
# 开机后把「下一次 BOOT_TIME」写成 RTC 闹钟；不写就别指望定时开机。
CONF=/etc/s2-power-schedule.conf
[ "$(sed -n 's/^ENABLED=//p' "$CONF" 2>/dev/null | tail -1)" = "1" ] || exit 0
BOOT=$(sed -n 's/^BOOT_TIME=//p' "$CONF" 2>/dev/null | tail -1)
[ -n "$BOOT" ] || exit 0
if [ "$(date +%s)" -ge "$(date -d "today $BOOT" +%s 2>/dev/null || echo 0)" ]; then
    NEXT=$(date -d "tomorrow $BOOT" +%s)
else
    NEXT=$(date -d "today $BOOT" +%s)
fi
for p in /sys/class/rtc/rtc*/wakealarm; do
    [ -w "$p" ] || continue
    echo 0 > "$p" 2>/dev/null
    echo "$NEXT" > "$p" 2>/dev/null && exit 0
done
exit 1
EOF
    chmod 0755 "$HELPER"

    cat > "$UNIT_DIR/s2-power-wake.service" <<EOF
[Unit]
Description=s2hwctl arm RTC wakealarm for next scheduled boot
After=rtc-time-set.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$HELPER
[Install]
WantedBy=multi-user.target
EOF
}

apply() {
    local en boot shut
    en=$(kv ENABLED); boot=$(kv BOOT_TIME); shut=$(kv SHUTDOWN_TIME)
    write_units
    systemctl daemon-reload

    if [ "$en" = "1" ] && [ -n "$shut" ]; then
        systemctl enable --now s2-power-shutdown.timer >/dev/null 2>&1
    else
        systemctl disable --now s2-power-shutdown.timer >/dev/null 2>&1
    fi

    if [ "$en" = "1" ] && [ -n "$boot" ]; then
        systemctl enable s2-power-wake.service >/dev/null 2>&1
        RTC_WAKE=$(rtc_path)
        if [ -n "$RTC_WAKE" ]; then
            "$HELPER" || echo "warn: RTC wakealarm 写入失败" >&2
        else
            echo "warn: 本机没有可写的 RTC wakealarm，定时开机不可用" >&2
        fi
    else
        systemctl disable s2-power-wake.service >/dev/null 2>&1
        RTC_WAKE=$(rtc_path) && echo 0 > "$RTC_WAKE" 2>/dev/null
    fi
    echo "ok: ENABLED=$en SHUTDOWN_TIME=$shut BOOT_TIME=$boot"
}

status() {
    echo "enabled=$(kv ENABLED) shutdown=$(kv SHUTDOWN_TIME) boot=$(kv BOOT_TIME)"
    echo "timer=$(systemctl is-active s2-power-shutdown.timer 2>/dev/null)"
    echo "rtc_wake=$([ -n "$(rtc_path)" ] && echo yes || echo no)"
    [ -n "$(rtc_path)" ] && echo "wakealarm=$(cat "$(rtc_path)" 2>/dev/null)"
    return 0
}

clear() {
    systemctl disable --now s2-power-shutdown.timer >/dev/null 2>&1
    systemctl disable s2-power-wake.service >/dev/null 2>&1
    rm -f "$UNIT_DIR/s2-power-shutdown.timer" "$UNIT_DIR/s2-power-shutdown.service" \
          "$UNIT_DIR/s2-power-wake.service" "$HELPER"
    systemctl daemon-reload
    p=$(rtc_path) && echo 0 > "$p" 2>/dev/null
    echo "ok: 定时开关机已清除"
}

case "${1:-status}" in
    apply)  apply ;;
    status) status ;;
    clear)  clear ;;
    *) echo "用法: $0 apply|status|clear" >&2; exit 2 ;;
esac
