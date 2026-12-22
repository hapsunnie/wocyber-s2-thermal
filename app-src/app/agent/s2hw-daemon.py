#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""s2hw-daemon —— s2hwctl 唯一的硬件守护进程。

只走内核标准接口，不认 GPIO 号、不认 pwmchip 号、不认板名：
  LED    /sys/class/leds/*              按 label 发现（power:green / sata1:green / buzzer …）
  风扇   /sys/class/thermal/cooling_device*/cur_state（type=pwm-fan，首选）
         /sys/class/thermal/thermal_zone*/mode（接管前关 governor、退出前恢复）
         /sys/class/hwmon/hwmon*/pwm1（pwmfan，0-255；只回读，老 DTB 才直写）
  温度   /sys/class/thermal/thermal_zone*/temp
         /sys/class/hwmon/hwmon*/temp1_input（drivetemp / nvme）
  链路   /sys/class/net/*/carrier

DTB 已经把 LED、蜂鸣器、pwm-fan 做成标准节点，这里只把「策略」翻译成 sysfs 写入：
  - 电源灯：三档 —— auto（网络 up=绿/down=红）、off（全灭）、
    restore（写回出厂态后交还 fnOS 原生，不再干预）。
    开机闪 / 关机橙灯属于系统级指示，由 S2电源灯美化包的 led-indicator.sh
    （led-boot.service / led-shutdown.service）负责；它们跑着时（写 /run/led-boot、
    /run/led-shutdown）守护绝不碰电源灯，免得两边抢同一支灯。开机、关机那两声提示音
    也由那个包播放，开关读 /etc/s2hwctl/beep.conf 的 BEEP_PROMPT。
  - 盘位灯：heartbeat（默认）在盘休眠（standby / sleeping）时做单绿心跳 —— 每拍点亮
    2 s 再熄灭、灭 2 s，缓慢明灭（本机灯是二值灯、也没有 timer / transient 触发器，
    内核心跳的快双跳节律看着像读写灯，故由守护自己点亮）；开销只有每拍两次 sysfs 写
    与一次 sleep，不占 CPU / 内存。盘醒着时照样交回内核 ata 闪；orange（历史档位名，
    观感为黄）在盘休眠时让红绿两支灯同时常亮 —— 常量亮度、只在进出休眠各写两次节点，
    不做软件 PWM、不做用户态翻转，单核开销为零；auto 每拍纠偏、只读亮度上报；
    restore 写一次就放手；off 强制全灭。
  - 风扇：CPU 与硬盘温度各自 4 锚点插值取大者，翻译成内核已注册的冷却档位
    （DTB cooling-levels 0/76/128/178/224/255，新 DTB 实测），写 cooling_device 的
    cur_state —— 不自造档位表、也不直接写 pwm1_enable（该驱动不实现标准语义）。
    接管前先把 governor 关掉（thermal_zone/mode=disabled），否则和内核 step_wise 互抢；
    曲线不足 30% 不起转（启动保护约 25%）；起停与升降不靠温度回差，改由恒定速率
    限速器执行 —— 输出直写 hwmon 的 pwm1（256 级），升档恒定 1.30 %/s、降档恒定
    0.45 %/s（`fan.conf` 的 `FAN_RISE_RATE` / `FAN_FALL_RATE` 可调），与档宽无关，
    因此跨锚点没有换挡突变、没有平台段；cur_state
    同时跟到最近的量化档，只作内核接手时的兜底。目标为最高档立即 100%，目标为 0
    需先在 30% 门槛连守 3 拍（详见 Fan._step）。
    MODE=native（卡片「系统默认」）与停用 / 卸载：把 mode 写回 enabled，交回内核
    thermal 兜底（本机 DTB r3：62℃ 起转 30%、70℃ 50%、75℃ 88%、80℃ 满速、85℃ 降频，到线由内核按 cooling-levels 调档）；交不回去时
    守护继续按曲线跑，绝不把风扇晾在旧档位上。

配置（都由控制台/卡片写，守护每拍重读）：
  /etc/s2hwctl/fan.conf         曲线锚点 + 生效 profile（MODE=native 时另带 NATIVE_OWNER）
  /etc/s2hwctl/led-override.conf  POWER_LED=auto|off|restore
                                  SATA_LED=heartbeat|orange|auto|restore|off

没有任何补丁、没有 DTB 刷写、没有自愈、没有 chattr。
"""

import glob
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

TICK = 4                       # 秒；风扇与灯的状态机节拍
MIN_FAN_DUTY = 30              # 起转门槛（%）：曲线算出来 ≥30 才转，<30 直接关 0
                               # 这块风扇的启动保护约 25%，20% 级有可能根本起不来
FAN_RISE_RATE = 1.30           # 升档速率（%/s，恒定）：目标升高时每秒最多抬多少，
                               # 与"落在哪一段"无关。1.30 等价于原先的 15 s/档。
                               # 目标为最高档时不走这里 —— 立即 100%。
FAN_FALL_RATE = 0.45           # 降档速率（%/s，恒定）：目标降低时每秒最多落多少。
                               # 0.45 相当于 100→70 走 68 s、70→0 走约 104 s
                               # （含 30% 起转门槛上守 3 拍）。
FAN_OFF_TICKS = 3              # 目标为 0 时，先降到起转门槛（30%），再连守 3 拍
                               # （12 s）才真降到 0。门槛那一点的抖动由这条时间确认
                               # 压住，替代原来的 2℃ 温度回差。
HDD_SAMPLE_S = 15              # 秒；机械盘温度的采样间隔，与 TICK 解耦。
DISK_IDLE_CONF = "/usr/trim/etc/disk_idle"   # fnOS 自己的「空闲多久让盘停转」策略
# [pwr-hint] 界面核对出的「每盘真实电源状态」，由服务端（hwctl）按需查询后写进 tmpfs。
# 只读、可缺、90 秒过期：有人在看界面时用它把灯和休眠指示立刻对齐真实状态，
# 没人看时文件过期即失效，退回本守护的内核 I/O 账本。它绝不参与温度采样口径，
# 只影响「这盘现在算不算睡着」。格式：ts=<epoch> + sda=standby 这样的逐盘行。
PWR_HINT = "/run/s2hwctl/hdd-pwr"
PWR_HINT_TTL = 90
ASLEEP_EARLY = 30              # 秒；比系统阈值**提前**这么多就判「睡下」。
                               # 方向必须是提前而不是滞后：读 temp1_input 会唤醒盘，
                               # 一旦判晚，就会在盘刚停转时把它读醒、永远睡不住；
                               # 判早的代价只是灯早亮半分钟、温度晚采一会儿，无害。
_io_state = {}                 # dev -> [上次 I/O 计数, 上次变化时刻]；见 disk_power
_pwr_known = {}                # dev -> 启动后是否已校准过一次（此后不再问盘）
                               # TICK=4 s 是给界面刷新的节拍，盘温本身在这台机器上
                               # 15 s 才变一次（drivetemp 的值在 15 s 窗口内恒定），
                               # 4 s 一采等于同一次实测值读 4 遍，白付一次 hdparm -C
                               # 的子进程开销。fan.conf 里 HDD_SAMPLE_S 可调。
FAN_MODE_NATIVE = "native"     # MODE=native（卡片「系统默认」）：把 pwm1 交回系统
                               # （内核 thermal 或 fnOS 自带风扇服务），守护不再写
# 镜像内嵌温控引擎（s2-base-pkg 1.0.6 起由基础包落地：引擎 + service + timer）。
# 「系统默认」在本机有它的时候 = 交回它（SoC+HDD 两路都在算），不是交回内核。
# 只探三件事，不调 systemctl（守护每 4 秒一拍，别为它 fork 进程）：
#   ① 引擎可执行文件在  ② timer unit 在  ③ 该 timer 已进 timers.target.wants（= enabled）
EXT_FAN_ENGINE = "/usr/local/sbin/s2-fan-hdd.sh"
EXT_FAN_TIMER = "/etc/systemd/system/s2-fan-hdd.timer"
EXT_FAN_TIMER_WANTS = "/etc/systemd/system/timers.target.wants/s2-fan-hdd.timer"
EXT_FAN_OWNER = "/run/s2-fan-hdd.owner"
CONF_DIR = "/etc/s2hwctl"
FAN_CONF = os.path.join(CONF_DIR, "fan.conf")
LED_CONF = os.path.join(CONF_DIR, "led-override.conf")
# [status-tmpfs] 实时快照落 /run（tmpfs=内存），不落 /var/lib（eMMC）：
# 这份快照的唯一用途是"守护进程 → web 后端 / 卡片脚本 / 诊断脚本"的跨进程读数，
# 每 4 秒整文件重写一次，写 eMMC 等于每天 2 万多笔 btrfs CoW（元数据 + 新 extent，
# 实际写放大 3~4 倍），而它的内容下一秒就作废、掉电/重启后守护一拍内自己重建。
# 因此放内存盘：读写依旧是普通文件（shell 与 python 都能直接读），零 eMMC 写入。
# 旧路径 /var/lib/s2hwctl/fan-status 只用于升级时清掉上一版留下的那份残留，不读也不写。
STATUS = "/run/s2hwctl/fan-status"
STATUS_LEGACY = "/var/lib/s2hwctl/fan-status"
LOG = "/var/log/s2hw-daemon.log"
LOG_MAX = 256 * 1024                 # 日志上限 256 KB，超过即轮转一份 .1 后重开
                                     # （按实测 80~100 B/行、稳态几十行/天，够存半年以上，
                                     #  一年写 eMMC 不到 10 MB，故留在 /var/log 而不搬 /run，
                                     #  重启后仍能回看上一轮的状态跳变与异常）
LED_DIR = "/sys/class/leds"
SHUTDOWN_FLAG = "/run/led-shutdown"   # 美化包 led-shutdown 写的关机标记，与本应用无关
LED_BOOT_FLAG = "/run/led-boot"        # 系统级开机指示（永久层 led-boot.service 在闪，守护让位）
HANDOFF_FLAG = "/run/s2hw-handback"    # 「应用被停用 / 卸载」标记：由 cmd/main stop 与
                                       # uninstall_callback 先写，守护退出前据此把灯和风扇
                                       # 交还系统；升级时的 systemctl restart 不写标记，
                                       # 因此不会在重启瞬间把风扇交出去再抢回来
# 指示类 /run 标记：全是「一次性事件」的凭证，留着不删就会被下一次启动 / 关机误读
# （例如 led-boot 残留 → 下次开机钩子以为还在闪，直接跳过；pid 文件残留 → 下次不上电）。
RUN_STALE_FLAGS = ("/run/led-boot", "/run/led-shutdown", "/run/led-standby",
                   "/run/led-boot.done", "/run/s2-glow-pwm.pid", "/run/led-indicator.pid")
HWMON_GLOB = "/sys/class/hwmon/hwmon*"
THERMAL_GLOB = "/sys/class/thermal/thermal_zone*"
COOLDEV_GLOB = "/sys/class/thermal/cooling_device*"
SATA_LABEL_RE = re.compile(r"^(?:sata|hdd|disk)(\d*):(green|red|blue)$")

PWM_DUTY_GREEN = 45           # 软 PWM 混色用的绿光占空比（%）——仅历史遗留常量。
                              # 「休眠黄常亮」已改成红绿双灯常量同亮（零开销），
                              # 不再有用户态翻转，这个值和下面的周期只作备用。
PWM_PERIOD = 0.010            # 100 Hz，肉眼看不到闪烁
SATA_BEAT_MS = 2000           # 休眠「绿心跳」每次亮起的毫秒数：亮 2 s、灭 2 s。
                              # 盘位灯是二值灯（max_brightness=1），这块板子又没编
                              # timer / transient 触发器，内核 heartbeat 的节律写死成
                              # 「快双跳 + 停顿」，观感就是硬盘读写灯。所以心跳不再交给
                              # 内核触发器，改成守护每拍（TICK=4 s）亮 2 s 再灭 2 s：
                              # 一拍里半亮半灭，是缓慢的明灭。主循环按 TICK 补偿时间，
                              # 这 2 s 不会把节拍拖慢。代价只有两次 sysfs 写和一个 sleep
                              #（睡不占 CPU），比软件 PWM 便宜三个数量级

RUNNING = True


def log(msg):
    line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    sys.stderr.write(line)
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX:
            os.replace(LOG, LOG + ".1")
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def read(path, default=""):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except (OSError, IOError):
        return default


def read_int(path, default=None):
    try:
        return int(read(path, ""))
    except (TypeError, ValueError):
        return default


def write(path, val):
    try:
        with open(path, "w") as f:
            f.write(str(val))
        return True
    except (OSError, IOError):
        return False


def read_kv(path):
    out = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def write_kv_atomic(path, kv, header):
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(header + "\n")
            for k, v in kv.items():
                f.write("%s=%s\n" % (k, v))
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


# ---------------- 发现 ----------------
def led_list():
    try:
        return sorted(os.listdir(LED_DIR))
    except OSError:
        return []


def power_leds():
    names = led_list()
    green = next((n for n in names
                  if n.startswith("power") and ("green" in n or ":" not in n)), "")
    red = next((n for n in names if n.startswith("power") and "red" in n), "")
    return green, red


def buzzer_led():
    return next((n for n in led_list()
                 if "buzzer" in n or "beeper" in n or n == "beep"), "")


# 蜂鸣提示音（开机一声 / 关机一声）不在本守护里响：由 S2电源灯美化包的
# led-indicator.sh 播放，它读的就是 /etc/s2hwctl/beep.conf 的 BEEP_PROMPT。
# 这里保留 buzzer_led() 只为了让「/sys/class/leds 里到底有没有蜂鸣器」这件事
# 能从本文件查（诊断用），不再承担发声。


def sata_leds():
    """[(槽位, green 名, red 名)]，槽位号取自 label 本身，不来自脚本常量。"""
    out = {}
    for n in led_list():
        m = SATA_LABEL_RE.match(n)
        if m:
            out.setdefault(m.group(1) or "1", {})[m.group(2)] = n
    return [(slot, d.get("green", ""), d.get("red", "")) for slot, d in sorted(out.items())]


def slot_device(slot):
    """sataN 管的是 host(N-1) 上的盘，找回它的 /dev/sdX 名字。"""
    try:
        host = "host%d" % (int(slot) - 1)
    except ValueError:
        return ""
    for b in sorted(glob.glob("/sys/class/block/sd*")):
        name = os.path.basename(b)
        if not re.match(r"sd[a-z]$", name):
            continue
        if ("/" + host + "/") in os.path.realpath(os.path.join(b, "device")):
            return name
    return ""


def io_sig(dev):
    """盘的累计 I/O 次数（读完成 + 写完成）。

    只读 /sys 里的计数器，一个字节都不碰盘：有真实 I/O 就说明它已经醒了，
    拿来给电源状态缓存做失效判据 —— 这样「盘到底醒没醒」不必每次都去问盘。
    """
    try:
        with open("/sys/block/%s/stat" % dev) as f:
            p = f.read().split()
        return int(p[0]) + int(p[4])
    except Exception:
        return None


def disk_idle_s():
    """fnOS 的硬盘休眠阈值，单位秒；0 = 从不休眠。

    fnOS 把「空闲多少分钟让盘停转」写在 /usr/trim/etc/disk_idle（本机 = 30）。
    直接读它，而不是去问盘：盘就是按这个时间表被系统设置停转的，读表即知。
    """
    try:
        with open(DISK_IDLE_CONF) as f:
            for line in f:
                t = line.strip().split()
                if t and t[0].isdigit():
                    return int(t[0]) * 60
    except Exception:
        pass
    return 30 * 60


def disk_power(dev):
    """盘的电源状态：active / standby / unknown —— **一个 ATA 命令都不发**。

    [no-ask] 这里原来靠 ATA CHECK POWER MODE（hdparm -C）判休眠。实测这台机器上
    的 Seagate（ST12000VN0008）收到这条命令会立刻从 standby 起转：既发出一声
    「嗒」，又把空闲计时清零 —— 每拍问一次 = 每 4 秒吵一次、盘永远睡不住。
    fnOS 自己的资源监控之所以干净，是因为它平时根本不问盘（我们监控 180 秒，
    smartctl / hdparm 一次都没出现），只在界面打开时才查。

    所以改成被动推断，两条判据都来自内核现成的计数，不碰盘：
      · /sys/block/<dev>/stat 的累计 I/O 计数一变 → 盘一定醒着（active）；
      · 连续无 I/O 超过 fnOS 的休眠阈值（提前 30 s）→ 判 standby（它按这张时间表停转）。
    只在守护启动后**每个盘问一次**做初始校准（那一次可能出声，之后就再不问了）；
    盘若设成「从不休眠」，阈值 0 会让我们一直报 active，不会误闪心跳。
    """
    if not dev:
        return "unknown"
    cur = io_sig(dev)
    if cur is None:
        return "unknown"
    now = time.time()
    st = _io_state.get(dev)
    if st is None or cur != st[0]:
        _io_state[dev] = [cur, now]      # 有新 I/O：盘在动，时钟归零
        state = "active"
    else:
        idle = disk_idle_s()
        if idle <= 0:
            state = "active"                     # 系统设了「从不休眠」，盘一直在转
        else:
            state = "standby" if (now - st[1]) >= max(0, idle - ASLEEP_EARLY) else "active"
    if not _pwr_known.get(dev):
        # 启动后第一次：此时盘可能本来就睡着了，被动推断没有历史可依，问一次校准
        _pwr_known[dev] = True
        try:
            r = subprocess.run(["hdparm", "-C", "/dev/" + dev],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=3, universal_newlines=True)
            t = (r.stdout or "").lower()
            if "sleeping" in t or "standby" in t:
                state = "standby"
            elif "active" in t or "idle" in t:
                state = "active"
        except Exception:
            pass
    return state


def fan_hwmon():
    """找 pwm1 所在 hwmon。本机 name=pwmfan（内核驱动名），老版本叫 pwm-fan，两个都认。"""
    best = ""
    for hw in glob.glob(HWMON_GLOB):
        if not os.path.exists(os.path.join(hw, "pwm1")):
            continue
        if read(os.path.join(hw, "name"), "") in ("pwm-fan", "pwmfan"):
            return hw
        best = best or hw
    return best


def pwmfan_cooldev():
    """内核 thermal 给 pwm-fan 注册的冷却设备（type=pwm-fan），返回路径，没有返回空。

    新 DTB（RK3568 S2）的链路：cpu-thermal → cdev0 → cooling_device0(pwm-fan)
    → hwmon0(pwmfan)/pwm1，cooling-levels = 0 76 128 178 224 255。
    用户态接管走 cooling_device 的 cur_state（指南方法 B），不碰 pwm1_enable：
    该驱动不实现标准语义，写 2 没有意义。
    """
    for cd in glob.glob(COOLDEV_GLOB):
        if read(os.path.join(cd, "type"), "") in ("pwm-fan", "pwmfan"):
            return cd
    return ""


def thermal_zone_for(cool):
    """找到绑定该 cooling_device 的 thermal_zone（读 cdev 符号链接，不猜编号）。"""
    if not cool:
        return ""
    want = os.path.basename(cool)
    for z in glob.glob(THERMAL_GLOB):
        for link in glob.glob(os.path.join(z, "cdev*")):
            if os.path.basename(os.path.realpath(link)) == want:
                return z
    for z in glob.glob(THERMAL_GLOB):
        if os.path.exists(os.path.join(z, "mode")):
            return z
    return ""


def cooling_levels(cool):
    """DTB 里 pwm-fan 的 cooling-levels：每个 cur_state 对应的 pwm 值（0-255）。

    属性是裸的大端 u32 数组，节点挂在 /proc/device-tree/<name>/cooling-levels。
    读不到（老 DTB 没有 pwm-fan 节点）才按 max_state 均分兜底，兜底只用于 pwm1 直写路径。
    """
    vals = []
    for p in glob.glob("/proc/device-tree/*/cooling-levels") + \
               glob.glob("/proc/device-tree/cooling-levels"):
        try:
            with open(p, "rb") as f:
                raw = f.read()
            if len(raw) >= 8:
                vals = [int(v) for v in struct.unpack(">%dI" % (len(raw) // 4), raw)]
                if vals:
                    return vals
        except (OSError, struct.error):
            continue
    n_state = read_int(os.path.join(cool, "max_state"), 0) if cool else 0
    return [int(round(255.0 * i / n_state)) for i in range(n_state + 1)] if n_state else vals


def cpu_temp():
    other = []
    for z in glob.glob(THERMAL_GLOB):
        raw = read_int(os.path.join(z, "temp"))
        if raw is None:
            continue
        typ = read(os.path.join(z, "type"), "").lower()
        if "cpu" in typ or "soc" in typ:
            return raw / 1000.0
        other.append(raw)
    return max(other) / 1000.0 if other else None


# [ssd-exclude] 2.0.7.6 起永久排除 SSD / NVMe 的温度采集：它们与机箱风扇无关，
# 且常年 40℃+，盘一多就把曲线一直顶在中高转速。判定见 disk_kind()。
# 旧开关 /etc/s2hwctl/thermal-ssd.conf 不再读取（文件留着无害，可自行删除）。


def disk_kind(dev):
    """块设备类型：nvme / mmc 一律 SSD，其余只看 queue/rotational。

    rotational=0 即 SSD，1 即 HDD；读不到返回 unknown（按 HDD 处理，与打补丁前一致）。
    """
    if not dev:
        return "unknown"
    if dev.startswith("nvme") or dev.startswith("mmcblk"):
        return "ssd"
    base = os.path.join("/sys/block", dev)
    try:
        with open(os.path.join(base, "queue", "rotational")) as f:
            rot = f.read().strip()
    except (OSError, IOError):
        return "unknown"
    if rot != "0":
        return "hdd"
    return "ssd"


HDD_AWAKE = []      # 本拍真正读到温度的盘
HDD_ASLEEP = []     # 本拍因休眠被跳过的盘（用于快照里如实报 standby）

# [hdd-cache] 最近一次真实取样的结果与时刻（见 hdd_temps 的 TTL 说明）
_hdd_cache_at = 0.0
_hdd_cache_t = None     # [(设备名, ℃)]；None = 还没采过


def pwr_hint():
    """界面核对出来的每盘真实电源状态（90 秒内有效），读不到 / 过期就返回空。

    来源是服务端 `smartctl -a --json -n standby`（与 fnOS 资源管理同一条命令），
    只有有人在看界面时才会被刷新；没人看 → 过期 → 我们退回账本，零打扰。
    """
    d = read_kv(PWR_HINT)
    try:
        ts = float(d.pop("ts", 0) or 0)
    except (TypeError, ValueError):
        return {}
    if time.time() - ts > PWR_HINT_TTL:
        return {}
    return {k: v for k, v in d.items() if k.startswith("sd")}


def io_recent(dev, within=12):
    """最近 within 秒内这个盘有没有真实 I/O（账本里的最后变化时刻）。"""
    st = _io_state.get(dev)
    return bool(st) and (time.time() - st[1]) <= within


def pwr_effective(dev, hint=None):
    """这盘现在算不算睡着：账本 + 界面真值，取最保守的那条。

    优先级（从高到低）：
      1) 最近 12 秒有真实 I/O → 一定醒着（内核计数不会骗人，真值可能是 30 秒前的）；
      2) 90 秒内的界面真值（smartctl -n standby）→ 信它，比账本准；
      3) 账本推断（disk_power：满阈值判睡）。
    这样：有人看界面时灯立刻跟真值走；没人看时退回账本，绝不为此多发一条 ATA 命令。
    """
    if io_recent(dev):
        return "active"
    h = (hint if hint is not None else pwr_hint()).get(dev, "")
    if h in ("standby", "sleeping", "active", "idle"):
        return "standby" if h in ("standby", "sleeping") else "active"
    return disk_power(dev)


def hdd_temps(conf=None):
    """drivetemp / nvme / sata hwmon 暴露的硬盘温度，返回 [(设备名, ℃)]。

    不调 smartctl：那会唤醒休眠盘。没有 drivetemp 就是空列表，界面显示 —。
    [ssd-exclude] SSD / NVMe 一律跳过：它们的温度与风扇无关，而且常年 40℃+，
    盘一多就把曲线一直顶在中高转速。判定见 disk_kind()。
    [no-wake] 休眠盘连 drivetemp 的 temp1_input 都不能读：sysfs 读会下发一条
    ATA SMART READ（512B passthrough），对 SMART 命令敏感的盘会当场转起来并重置
    空闲计时，于是永远睡不过 4 秒。故先判电源状态，standby / sleeping 直接跳过。
    判定用 hdparm -C（见 disk_power）：只查状态、不读扇区、不转盘、不重置倒计时。
    盘被真实 I/O 唤醒后下一拍自动恢复读温度，不需要额外重置。
    [hdd-cache] 结果按 HDD_SAMPLE_S（默认 15 s）缓存，主循环 4 s 一拍但只在这一拍
    真正去 hdparm + 读 temp1_input：盘温在这台机器上 15 s 才变一次，窗口内重复采
    得到的是同一个数，纯属多 fork 一次 hdparm。缓存只跳过"整段取样"，不改变
    "先查电源状态再读温度"的顺序，所以休眠盘照样不会被读、不会醒；代价只是盘的
    睡/醒状态最多晚 TTL 才反映到快照与曲线上。
    """
    global HDD_AWAKE, HDD_ASLEEP, _hdd_cache_at, _hdd_cache_t
    ttl = HDD_SAMPLE_S
    if conf:
        try:
            ttl = float(conf.get("HDD_SAMPLE_S", HDD_SAMPLE_S))
        except (TypeError, ValueError):
            ttl = HDD_SAMPLE_S
    if ttl > 0 and _hdd_cache_t is not None and (time.time() - _hdd_cache_at) < ttl:
        return list(_hdd_cache_t)
    out = []
    awake = []
    asleep = []
    hint = pwr_hint()          # 有人看界面时才有值；过期即空，退回账本
    for hw in glob.glob(HWMON_GLOB):
        if read(os.path.join(hw, "name"), "") not in ("drivetemp", "nvme", "sata"):
            continue
        dev = ""
        try:
            rp = os.path.realpath(os.path.join(hw, "device")) if os.path.exists(
                os.path.join(hw, "device")) else ""
        except OSError:
            rp = ""
        blk = os.path.join(rp, "block") if rp else ""
        if blk and os.path.isdir(blk):
            names = sorted(os.listdir(blk))
            dev = names[0] if names else ""
        elif rp:
            dev = os.path.basename(rp)
        if disk_kind(dev) == "ssd":
            continue
        # [no-wake] 休眠盘绝不读 temp1_input；盘睡着时本来也不热，风扇按 CPU 跑。
        # 判定顺序见 pwr_effective：近 12 s 有 I/O → 醒着；否则 90 s 内的界面真值优先；
        # 都没有才用账本（满阈值判睡）。
        if dev.startswith("sd") and pwr_effective(dev, hint) in ("standby", "sleeping"):
            asleep.append(dev)
            continue
        raw = read_int(os.path.join(hw, "temp1_input"))
        # 0 / 负值 = 该盘没有温度传感器或读不到，不当成 0℃ 参与取最大值。
        if raw is None or raw <= 0:
            continue
        out.append((dev, raw / 1000.0))
        awake.append(dev)
    HDD_AWAKE = awake
    HDD_ASLEEP = asleep
    _hdd_cache_at = time.time()
    _hdd_cache_t = list(out)
    return out


def kernel_trip_c():
    """内核 thermal 的 passive trip 温度（℃，取最低的一个）。

    只读标准 sysfs 的 trip_point_*_temp / trip_point_*_type，不写、不猜 DTB 数值；
    读不到返回 None。守护用它做自己的兜底线：到这个温度直接满转。
    """
    best = None
    for z in glob.glob(THERMAL_GLOB):
        for tp in glob.glob(os.path.join(z, "trip_point_*_temp")):
            if read(tp.replace("_temp", "_type"), "").lower() != "passive":
                continue
            raw = read_int(tp, None)
            if raw is None:
                continue
            c = raw / 1000.0
            if best is None or c < best:
                best = c
    return best


def system_stopping():
    """是否已进入关机流程：关机钩子写的标记优先，其次问 systemd。"""
    if os.path.exists(SHUTDOWN_FLAG):
        return True
    try:
        out = subprocess.run(["systemctl", "is-system-running"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=3)
        return b"stopping" in (out.stdout or b"")
    except (OSError, subprocess.SubprocessError):
        return False


def default_iface():
    try:
        with open("/proc/net/route", "r") as f:
            for line in f.read().splitlines()[1:]:
                p = line.split()
                if len(p) >= 2 and p[1] == "00000000":
                    return p[0]
    except OSError:
        pass
    for n in sorted(glob.glob("/sys/class/net/*")):
        name = os.path.basename(n)
        if name != "lo" and read(os.path.join(n, "carrier"), "") == "1":
            return name
    return ""


# ---------------- 曲线 ----------------
def interp(t, t1, t2, t3, t4, d2, d3, d1=30, d4=100):
    """4 锚点线性插值；T1 以下 0（停转），T4 以上 d4。"""
    if t is None or t < t1 or t4 <= t1:
        return 0
    if t >= t4:
        return d4
    if t < t2:
        return int(round(d1 + (d2 - d1) * (t - t1) / float(t2 - t1))) if t2 > t1 else d1
    if t < t3:
        return int(round(d2 + (d3 - d2) * (t - t2) / float(t3 - t2))) if t3 > t2 else d2
    return int(round(d3 + (d4 - d3) * (t - t3) / float(t4 - t3))) if t4 > t3 else d3


def curve_duty(conf, ct, ht):
    def gi(k, d):
        try:
            return int(conf.get(k, d))
        except (TypeError, ValueError):
            return d
    c = interp(ct, gi("CPU_T1", 60), gi("CPU_T2", 65), gi("CPU_T3", 72), gi("CPU_T4", 80),
               gi("CPU_D2", 30), gi("CPU_D3", 70))
    h = interp(ht, gi("HDD_T1", 42), gi("HDD_T2", 48), gi("HDD_T3", 52), gi("HDD_T4", 55),
               gi("HDD_D2", 30), gi("HDD_D3", 70))
    return max(c, h), c, h


# ---------------- 风扇 ----------------

def ext_fan_engine():
    """镜像内嵌温控引擎是否在位并在跑（2.0.5）。

    返回 True 时，本守护在「系统默认」下不再把 governor 写回 enabled ——
    否则两边每拍互改同一个 thermal_zone/mode：守护 4 s 一次 enabled、
    引擎 5 s 一次 disabled，cur_state 被内核与引擎交替写，档位抖、硬盘温度
    实际不参与调速（2.0.4 实测现象）。交回内嵌引擎后只有一个写者。
    """
    if not (os.path.isfile(EXT_FAN_ENGINE) and os.access(EXT_FAN_ENGINE, os.X_OK)):
        return False
    if not os.path.isfile(EXT_FAN_TIMER):
        return False
    return os.path.exists(EXT_FAN_TIMER_WANTS)


class Fan(object):
    """风扇：复用内核 pwm-fan 冷却设备（诊断指南「方法 B」，不自造档位表）。

    链路：thermal_zone(cpu-thermal) → cdev → cooling_device(pwm-fan)
          → DTB cooling-levels（0 76 128 178 224 255）→ hwmon0(pwmfan)/pwm1。
    接管 = 先关 governor（thermal_zone/mode=disabled），再写 cooling_device/cur_state；
    交还 = 只把 mode 写回 enabled，内核 step_wise 自己按 trip 与冷却档调速。
    全程不写 pwm1_enable（该驱动不实现标准语义），也不直写 pwm1（方法 C 不推荐）。
    只有老 DTB（没有 pwm-fan 冷却链路）才退回按百分比直写 pwm1。
    """

    def __init__(self):
        self.hw = ""          # pwm1 所在 hwmon（只用来回读实际占空比）
        self.cool = ""        # cooling_deviceN（type=pwm-fan）
        self.tz = ""          # 绑定该冷却设备的 thermal_zone
        self.levels = []      # cooling-levels：每个 cur_state 对应的 pwm 值（0-255）
        self.owned = False    # governor 是否已被本守护关掉（退出前必须恢复）
        self.take_fail_logged = False  # 「接管失败」只记一次，别每拍刷日志
        self.last_state = ""
        self.native_ok = None # 1=已交回内核 thermal；0=交不回去；None=不在系统默认
        self.duty = None      # 连续占空比（%）；None = 未初始化，按实际回读起步
        self.duty_t = 0.0     # 上一次积分的时刻（time.time()），算真实 dt 用
        self.off_n = 0        # 目标为 0 时在门槛上守的拍数（起转边界的时间确认）

    def _resolve(self):
        if self.cool and self.tz and self.levels:
            return
        self.hw = fan_hwmon()
        self.cool = pwmfan_cooldev()
        self.tz = thermal_zone_for(self.cool)
        self.levels = cooling_levels(self.cool)
        if self.cool:
            log("风扇后端 = %s（%s，cur_state 0-%s，cooling-levels=%s），governor=%s" % (
                self.cool, read(os.path.join(self.cool, "type"), "?"),
                read(os.path.join(self.cool, "max_state"), "?"),
                " ".join(str(v) for v in self.levels), self.tz or "?"))
        elif self.hw:
            log("风扇后端 = %s（没有 cooling_device，退回 pwm1 直写）" % self.hw)

    def _level_for(self, duty):
        """百分比 → cooling-levels 里「不低于该值」的最低档（宁可多转，不可欠转）。"""
        if not self.levels:
            return 0
        duty = max(0.0, min(100.0, duty))
        if duty <= 0:
            return 0
        for i, v in enumerate(self.levels):
            if v * 100.0 / 255.0 >= duty - 0.5:
                return i
        return len(self.levels) - 1

    def _level_duty(self, level):
        if not self.levels or level >= len(self.levels):
            return 0
        return int(round(self.levels[level] * 100.0 / 255.0))

    def _rate_cfg(self, conf, key, default, legacy):
        """速率（%/s）：认新键；只有旧「每档秒数」键时按 20 % 名义档宽换算；都没有用常量。"""
        def num(v, d):
            try:
                x = float(v)
            except (TypeError, ValueError):
                x = float(d)
            return max(0.02, min(100.0, x))
        if key in conf:
            return num(conf.get(key), default)
        if legacy and legacy in conf:
            return num(20.0 / max(1.0, num(conf.get(legacy), 20.0)), default)
        return float(default)

    def _step(self, target_duty, conf):
        """恒定速率限速器：升档、降档各用一个固定 %/s，输出是真的连续值。

        锚点只决定目标值的形状，风扇只看到 change rate —— 因此跨过锚点时
        没有"档"、没有停留、没有换挡突变；中途目标变了，就在当前 duty 上
        按新方向继续走，不回摆、不重排。
        升档 FAN_RISE_RATE（%/s，默认 1.30）；降档 FAN_FALL_RATE（%/s，默认 0.45）。
        目标为最高档：立即 100%。目标为 0：先降到起转门槛 30%，再连守
        FAN_OFF_TICKS 拍才真降到 0（这一段保留时间确认，替代原来的温度回差）。
        """
        rise = self._rate_cfg(conf, "FAN_RISE_RATE", FAN_RISE_RATE, "FAN_UP_STEP_S")
        fall = self._rate_cfg(conf, "FAN_FALL_RATE", FAN_FALL_RATE, "FAN_DOWN_STEP_S")
        try:
            off_ticks = int(float(conf.get("FAN_OFF_TICKS", FAN_OFF_TICKS)))
        except (TypeError, ValueError):
            off_ticks = FAN_OFF_TICKS
        off_ticks = max(1, min(60, off_ticks))
        target = max(0.0, min(100.0, float(target_duty)))
        now = time.time()

        if self.duty is None:                     # 首次：按实际输出起步，别凭空从 0 开始爬
            p = read_int(os.path.join(self.hw, "pwm1"), None) if self.hw else None
            if p is not None:
                self.duty = p * 100.0 / 255.0
            else:
                cur = read_int(os.path.join(self.cool, "cur_state"), None) if self.cool else None
                self.duty = float(self._level_duty(cur)) if cur is not None else 0.0
            self.duty_t = now
        dt = now - self.duty_t
        self.duty_t = now
        if not 0.0 < dt <= 10.0 * TICK:            # 首拍 / 时钟跳变：按一拍算
            dt = float(TICK)

        if target >= 100.0:                        # 最高档：立即满转
            self.duty, self.off_n = 100.0, 0
        elif target <= 0.0:                        # 停转：先到门槛，再守几拍
            if self.duty <= 0.0:
                self.duty, self.off_n = 0.0, 0
            elif self.duty > MIN_FAN_DUTY:
                self.duty = max(float(MIN_FAN_DUTY), self.duty - fall * dt)
                self.off_n = 0
            else:
                self.duty = float(MIN_FAN_DUTY)
                self.off_n += 1
                if self.off_n >= off_ticks:
                    self.duty, self.off_n = 0.0, 0
        elif target > self.duty:                   # 升档：恒定速率
            self.off_n = 0
            if self.duty <= 0.0:
                self.duty = min(target, float(MIN_FAN_DUTY))    # 停转起步直接给到门槛
            else:
                self.duty = min(target, self.duty + rise * dt)
        else:                                      # 降档：恒定速率
            self.off_n = 0
            self.duty = max(target, self.duty - fall * dt)
        return self.duty

    def _take(self):
        """接管：关 governor（指南「方法 B」的前置动作，不关就会和内核互抢档位）。

        每拍都会调一次，兼做「归属校验」：已经接管的情况下回读 mode，若被外部
        （fnOS OTA、别的风扇服务）改回 enabled，就重新关一次；关不掉则返回 False，
        调用方必须因此放弃写 cur_state —— 同一时刻只能有一个写者。
        """
        if not self.cool or not self.tz:
            return False
        mode = os.path.join(self.tz, "mode")
        if not os.path.exists(mode):
            return False
        if self.owned:
            if read(mode, "") == "disabled":
                return True
            self.owned = False
            log("风扇 governor 被外部撤销（%s/mode=%s），重新接管"
                % (os.path.basename(self.tz), read(mode, "?")))
        if write(mode, "disabled") and read(mode, "") == "disabled":
            self.owned = True
            self.take_fail_logged = False
            log("风扇接管：%s/mode=disabled，改由本守护写 cur_state"
                % os.path.basename(self.tz))
            return True
        if not self.take_fail_logged:
            log("风扇接管失败：%s/mode 写不进 disabled（当前 %s），此时再写 cur_state 会与"
                "内核 governor 互抢；本次不接管，交内核调速"
                % (self.tz, read(mode, "?")))
            self.take_fail_logged = True
        return False

    def _lowest_active_trip(self):
        """该 zone 上最低的 active trip（℃）；没有 active trip 返回 None。

        只读 sysfs 的 trip_point_*_type/_temp，不猜 DTB 数值（r1 是 70/75℃，
        换 DTB 也不用改代码）。
        """
        if not self.tz:
            return None
        lo = None
        for tp in glob.glob(os.path.join(self.tz, "trip_point_*_temp")):
            if read(tp.replace("_temp", "_type"), "").lower() != "active":
                continue
            v = read_int(tp, None)
            if v is None:
                continue
            c = v / 1000.0
            lo = c if lo is None else min(lo, c)
        return lo

    def _to_kernel(self):
        """交回系统兜底：mode=enabled，内核 step_wise 按 trip 温度 + cooling-levels 调速。"""
        if not self.tz:
            self.native_ok = 0
            log("风扇不交回系统：没有 thermal_zone（内核没有 pwm-fan 冷却链路）")
            return False
        mode = os.path.join(self.tz, "mode")
        # 交回前清残留：温度还没到最低 active trip 时先把档位归零，
        # 否则内核要等下一个 polling 周期才重算，这一秒里风扇会停在守护最后写的档。
        ct = cpu_temp()
        lo = self._lowest_active_trip()
        if self.cool and ct is not None and lo is not None and ct < lo:
            write(os.path.join(self.cool, "cur_state"), 0)
        if write(mode, "enabled") and read(mode, "") == "enabled":
            self.owned = False
            self.native_ok = 1
            log("风扇交回系统：%s/mode=enabled，内核 thermal 接管（本守护不再写 cur_state/pwm1）"
                % os.path.basename(self.tz))
            return True
        self.native_ok = 0
        log("风扇交回系统失败：%s/mode 写不进 enabled（当前 %s），仍按曲线调速"
            % (self.tz, read(mode, "?")))
        return False

    def _native_state(self, src="kernel"):
        """系统默认下只回读、不写：占空比按真实 pwm1 报，来源记接管方。

        src=kernel  内核 thermal 接管；
        src=service fnOS 原生风扇服务接管（卡片侧显示「原生服务」）；
        src=engine  镜像内嵌温控引擎接管（卡片侧显示「内嵌引擎」，2.0.5）。
        """
        real = read_int(os.path.join(self.hw, "pwm1"), None)
        duty = 0 if real is None else int(round(real * 100.0 / 255))
        if self.last_state != "native":
            log("风扇接管：系统默认（%s），守护退出调速（pwm1=%s）" % (src, real))
            self.last_state = "native"
        return "native", duty, src

    def _leave_native(self):
        """MODE 不再是 native：清标记，下一拍 _take() 重新关 governor 接管。"""
        if self.native_ok is None:      # 本来就在自己调速，别每拍重置斜坡
            return
        if self.native_ok == 1:
            log("风扇收回调速：守护重新接管 cur_state")
        elif self.native_ok == 2:
            log("风扇收回调速：不再交回内嵌引擎，守护重新接管 cur_state（引擎会让位）")
        self.native_ok = None
        # 交回系统的这段时间里风扇被内核/引擎写过，档位中间量已经作废，
        # 下一拍按实际 cur_state 重新起步，免得按旧值算出一次假跌落。
        self.duty = None
        self.duty_t = 0.0
        self.off_n = 0

    def _resume(self):
        # 老 DTB 的 pwm1 直写路径才用：pwm1_enable 必须保持 1，0 会连稳压器一起关。
        if self.hw and read_int(os.path.join(self.hw, "pwm1_enable"), None) != 1:
            write(os.path.join(self.hw, "pwm1_enable"), 1)

    def release(self, why="应用停用"):
        """把风扇交还系统（应用停用 / 卸载时调用，重启 / 升级不走）。

        有冷却链路：只把 governor 恢复 enabled —— 指南要求的「退出必须恢复 governor」，
        之后由内核按 DTB trip（r1：70/75℃ 起转提档）+ cooling-levels 自己调速（这就是系统兜底方案）；
        老 DTB 没有冷却设备：把手动档位抬到满速，别停在一个没人管的低档上。
        返回 kernel / engine / full / none，供调用方记日志。
        """
        self._resolve()
        if self.cool and self.tz and ext_fan_engine():
            # 2.0.5：有内嵌引擎就别把 governor 打开（打开 = 内核与引擎双写）。
            # 引擎自己会在下一拍（≤5 s）接管并 hold disabled，档位不会掉地上。
            self.native_ok = 2
            log("风扇交还(%s)：本机有内嵌温控引擎，保持 governor 现状交给它（不交内核）" % why)
            return "engine"
        if self.cool and self.tz:
            if self._to_kernel():
                return "kernel"
            # 交不回 governor：内核不会接手，必须自己把档位抬到最高，
            # 否则应用停用后风扇可能停在守护最后写的 0%，等于没人管。
            mx = read_int(os.path.join(self.cool, "max_state"), None)
            if mx:
                write(os.path.join(self.cool, "cur_state"), mx)
            log("风扇交还(%s)：governor 交不回，cur_state 置满档防过热" % why)
            return "full"
        if self.hw:
            self._resume()
            if write(os.path.join(self.hw, "pwm1"), 255):
                log("风扇交还(%s)：无内核冷却链路，置满速 pwm1=255 防过热" % why)
                return "full"
        log("风扇交还(%s)：没有可交还的风扇后端" % why)
        return "none"

    def tick(self, conf, ct, ht, override):
        self._resolve()
        if not self.hw and not self.cool:
            return "none", 0, "未找到 pwm-fan"
        if override == FAN_MODE_NATIVE:
            owner = (conf.get("NATIVE_OWNER") or "kernel").lower()
            if owner == "service":
                # fnOS 原生风扇服务自己在写 pwm1：本守护一概不碰 governor、不碰 cur_state
                self.native_ok = 1
                return self._native_state("service")
            if ext_fan_engine():
                # 2.0.5：本机有镜像内嵌温控（SoC+HDD）。这是唯一写者，守护不恢复
                # governor —— 恢复一次就等于把引擎每 5 s 关掉的 governor 又打开，
                # 内核 step_wise 便与引擎交替写 cur_state（2.0.4 的抖动根因）。
                self.owned = False
                self.native_ok = 2
                return self._native_state("engine")
            if self._to_kernel():
                return self._native_state("kernel")
        else:
            self._leave_native()
        if override == "off":
            self.duty = 0.0
            self.duty_t = time.time()
            self.off_n = 0
            duty, src = 0.0, "manual"
        else:
            duty, _, _ = curve_duty(conf, ct, ht)
            src = "curve"
            # 起转门槛：曲线算出来不到 30% 就按停转处理（这块风扇启动保护约 25%，
            # 低于门槛的占空比既起不了转，又只是半死不活地耗电）。
            if duty < MIN_FAN_DUTY:
                duty = 0
            trip = kernel_trip_c()
            # governor 关掉后内核不会自己救场：到 trip−1℃ 由本守护直接给最高档
            if ct is not None and trip is not None and ct >= trip - 1:
                duty, src = 100, "thermal"
            # 恒定速率：升 / 降各一个 %/s 在这里生效，跨锚点不换挡、不停留
            duty = self._step(duty, conf)

        level = self._level_for(duty) if self.levels else None
        if self.cool:
            if not self._take():
                # governor 关不掉：这一拍绝不写 cur_state / pwm1，否则就是和内核 governor
                # 互抢。报 error 让界面看见「没接管成功」，而不是静默拉锯。
                cur = read_int(os.path.join(self.cool, "cur_state"), None)
                return "error", (0 if cur is None else self._level_duty(cur)), "kernel"
            if self.hw:
                # 细调值直写 pwm1（256 级）：档位写面只有 6 个值，做不出「跨档不停留」。
                self._resume()                    # pwm1_enable 必须保持 1，写 0 会连稳压器一起关
                # 内核侧档位跟着最近的量化档走：万一 governor 被 OTA/原生服务重新
                # 打开，内核接手时落在合理档上，而不是停在我们最后写的旧值。
                cur = read_int(os.path.join(self.cool, "cur_state"), None)
                if level is not None and cur != level:
                    write(os.path.join(self.cool, "cur_state"), level)
                pwm = int(round(max(0.0, min(100.0, duty)) * 255 / 100.0))
                real = read_int(os.path.join(self.hw, "pwm1"), None)
                if real != pwm:                   # 与回读值比，别的程序改过就纠偏
                    if not write(os.path.join(self.hw, "pwm1"), pwm):
                        return "error", int(round(duty)), "pwm1 写入失败"
                    back = read_int(os.path.join(self.hw, "pwm1"), None)
                    if back is not None and back != pwm:
                        log("pwm1 回读不一致：写 %d，回读 %s" % (pwm, back))
                duty = int(round(duty))
            else:
                # 只有冷却档位、读不到 hwmon：只能按档量化，跨档必然有平台（物理无解）
                cur = read_int(os.path.join(self.cool, "cur_state"), None)
                if cur != level:
                    if not write(os.path.join(self.cool, "cur_state"), level):
                        return "error", self._level_duty(level), "cur_state 写入失败"
                    back = read_int(os.path.join(self.cool, "cur_state"), None)
                    if back is not None and back != level:
                        log("cur_state 回读不一致：写 %d，回读 %s" % (level, back))
                duty = self._level_duty(level)
                self.duty = float(duty)
        else:
            self._resume()                        # 老 DTB：直写 pwm1
            pwm = int(round(max(0, min(100, duty)) * 255 / 100.0))
            real = read_int(os.path.join(self.hw, "pwm1"), None)
            if real != pwm:
                if not write(os.path.join(self.hw, "pwm1"), pwm):
                    return "error", duty, "pwm1 写入失败"
                back = read_int(os.path.join(self.hw, "pwm1"), None)
                if back is not None and back != pwm:
                    log("pwm1 回读不一致：写 %d，回读 %s" % (pwm, back))
        st = "manual" if src == "manual" else "curve"
        if self.last_state != st:
            log("风扇接管：%s 模式，%d%%（%s）" % (
                st, duty,
                "cur_state=%d/pwm1=%d" % (level, int(round(duty * 255 / 100.0)))
                if (self.cool and level is not None) else "pwm 直写"))
            self.last_state = st
        return st, duty, src


# ---------------- 灯 ----------------
class Leds(object):
    """电源灯 / 盘位灯写面。全部按 label 发现，写完一律回读确认。

    按 LED 诊断指南的口径：
      · `trigger != none` 时 brightness 写入会被忽略 —— 要手控亮度必须先切 none；
      · DTB 默认：power:green = default-on（内核常亮）、sataN:green = ataN、
        power:red / sataN:red = 无触发器（none，默认灭）；
      · 目标 trigger 必须先看这支灯支持不支持（sysfs 的 trigger 文件会把全部候选
        列出来，当前项带 []），不支持就按候选回落，不硬写；
      · 不碰 /sys/class/gpio（会和 leds-gpio 抢引脚）。
    这台板子的 LED 没有 timer 触发器时，想闪只能用户态翻 brightness，
    所以有一个 0.5s 的后台线程专门做闪烁；主循环只管「这支灯要不要闪」。
    """

    def __init__(self):
        self._blink_name = ""
        self._lock = threading.Lock()
        self._restored = False
        self._sata_restored = False      # 盘位灯已交回 ataN：之后每拍不再写，免得打断内核闪烁
        self._sata_states = []           # 交回时的最后一组槽状态，供页面预览灯上色
        self._pwm_names = set()          # 正在做软件 PWM 的灯（橙色常亮时的盘位绿灯）
        self._pwm_lock = threading.Lock()
        self._warned = set()             # 已经记过「不支持该 trigger」的灯，别每拍刷日志
        self._t = threading.Thread(target=self._blink_loop, daemon=True)
        self._t.start()
        self._pt = threading.Thread(target=self._pwm_loop, daemon=True)
        self._pt.start()

    # ---- 单支灯：写并回读确认，实际状态与期望不一致就重写一次 ----
    @staticmethod
    def _cur_trigger(base):
        txt = read(os.path.join(base, "trigger"), "")
        hit = re.findall(r"\[(.*?)\]", txt)
        return hit[0] if hit else "none"

    @staticmethod
    def _trigger_list(base):
        """候选触发器清单：sysfs 把全部可选值平铺在 trigger 文件里，当前项带 []。"""
        txt = read(os.path.join(base, "trigger"), "")
        return txt.replace("[", " ").replace("]", " ").split()

    def _has_trigger(self, base, name):
        return name in self._trigger_list(base)

    def _apply(self, name, on, trigger="none"):
        if not name:
            return False
        base = os.path.join(LED_DIR, name)
        want_br = "1" if on else "0"
        ok = False
        for _ in (0, 1):                      # 一次不成就再写一次：原生脚本可能刚好在抢
            if trigger != "none":
                if not self._has_trigger(base, trigger):
                    if (name, trigger) not in self._warned:
                        self._warned.add((name, trigger))
                        log("LED %s 不支持 trigger=%s（候选：%s），跳过"
                            % (name, trigger, " ".join(self._trigger_list(base)) or "空"))
                    return False
                if self._cur_trigger(base) != trigger:
                    write(os.path.join(base, "trigger"), trigger)
                if self._cur_trigger(base) == trigger:
                    return True
                continue
            if self._cur_trigger(base) != "none":
                write(os.path.join(base, "trigger"), "none")
            if read(os.path.join(base, "brightness"), "") != want_br:
                write(os.path.join(base, "brightness"), want_br)
            ok = (self._cur_trigger(base) == "none"
                  and read(os.path.join(base, "brightness"), "") == want_br)
            if ok:
                return True
        return ok

    def _power_native(self):
        """电源灯回 DTB 原生：绿=default-on（内核常亮），红=none + 灭。

        指南里 power:green 的 default-trigger 就是 default-on，且 trigger 不是 none 时
        写 brightness 无效 —— 所以还原必须写 trigger，而不是「切 none 再写 1」。
        """
        green, red = power_leds()
        ok = self._apply(green, True, trigger="default-on")
        if not ok:                        # 这支灯没有 default-on 才退回手控常亮
            ok = self._apply(green, True)
        self._apply(red, False)
        return ok

    def _sata_native(self, slot, green, red):
        """盘位灯回 DTB 原生：绿=ataN（读写才闪、休眠灭），红=none + 灭。

        指南场景一：ataN 不被这支灯支持时回落 disk-activity（全局块设备活动），
        两者都没有才退回手控灭，不硬写不存在的触发器。
        """
        ok = False
        if green:
            if self._apply(green, False, trigger="ata%s" % slot):
                ok = True
            elif self._apply(green, False, trigger="disk-activity"):
                ok = True
                if (slot, "disk-activity") not in self._warned:
                    self._warned.add((slot, "disk-activity"))
                    log("盘位 %s 没有 ata%s 触发器，回落 disk-activity" % (slot, slot))
            else:
                # 一个触发器都没有：宁可绿灯常亮，也不要留成黑的（实机上「灯不亮」
                # 会被当成卸载/停用坏了）。真·系统默认由 led-set 服务负责。
                self._apply(green, True)
                if (slot, "steady") not in self._warned:
                    self._warned.add((slot, "steady"))
                    log("盘位 %s 无 ata%s / disk-activity 触发器，保持绿灯常亮" % (slot, slot))
        if red:
            self._apply(red, False)
        return ok

    def _blink_loop(self):
        phase = 0
        while True:
            name = self._blink_name
            if name:
                phase ^= 1
                base = os.path.join(LED_DIR, name)
                if read(os.path.join(base, "trigger"), "none").find("[none]") < 0:
                    write(os.path.join(base, "trigger"), "none")
                write(os.path.join(base, "brightness"), phase)
            time.sleep(0.5)

    def blink(self, name):
        with self._lock:
            self._blink_name = name

    def steady(self):
        with self._lock:
            self._blink_name = ""

    # ---- 软件 PWM：橙色常亮时把绿色压到半亮 ----
    def _pwm_loop(self):
        """100Hz 开关，视觉上是半亮。句柄常开（sysfs 每轮 open/close 太费）。"""
        on = PWM_PERIOD * PWM_DUTY_GREEN / 100.0
        off = PWM_PERIOD - on
        handles = {}
        phase = True
        while True:
            with self._pwm_lock:
                names = set(self._pwm_names)
            for n in list(handles):
                if n not in names:
                    try:
                        handles[n].write("0")
                        handles[n].flush()
                        handles[n].close()
                    except (OSError, ValueError):
                        pass
                    handles.pop(n, None)
            for n in names - set(handles):
                try:
                    handles[n] = open(os.path.join(LED_DIR, n, "brightness"), "w")
                except OSError:
                    pass
            if not handles:
                time.sleep(0.2)
                continue
            val = "1" if phase else "0"
            for f in handles.values():
                try:
                    f.write(val)
                    f.flush()
                except (OSError, ValueError):
                    pass
            time.sleep(on if phase else off)
            phase = not phase

    def _pwm_set(self, names):
        with self._pwm_lock:
            self._pwm_names = set(names)

    def power(self, mode, link_up, stopping):
        """mode: auto | off | restore

        auto     链路通=绿亮、断=红亮
        off      两支全灭
        restore  交回 DTB 原生：绿=default-on（内核常亮）、红=灭，写一次后不再干预
        stopping 关机流程：红灯交内核 heartbeat（这块板子没有 timer 触发器，
                 内核自己闪才能撑到断电；永久层的关机钩子也会做同一件事）
        开机闪 / 关灯闪这类「系统指示」不在本应用里做，由永久层 led-boot.service
        与 fix-fnenv-shutdown.service 负责；它们跑的时候主循环根本不会进这里。
        """
        green, red = power_leds()
        if mode == "off":
            self.steady()
            self._apply(green, False)
            self._apply(red, False)
            self._restored = False
            return "off"
        if stopping:
            self._restored = False
            self.steady()
            self._apply(green, False)
            # 红灯优先 heartbeat（内核心跳，撑到断电）；不支持就用 timer 500ms；
            # 都没有就常亮 —— 关机过程宁可亮着，不能黑。
            red_ok = self._apply(red, True, trigger="heartbeat")
            if not red_ok:
                red_ok = self._apply(red, True, trigger="timer")
                if red_ok:
                    write(os.path.join(LED_DIR, red, "delay_on"), "500")
                    write(os.path.join(LED_DIR, red, "delay_off"), "500")
            if not red_ok:
                self._apply(red, True)
            return "blink_red"
        if mode == "restore":
            if not self._restored:
                self.steady()
                self._power_native()
                self._restored = True
                log("电源灯已还原为 DTB 原生（绿=default-on 常亮、红=灭），此后不再干预")
            return "restore"
        self._restored = False
        # auto
        self.steady()
        self._apply(green, bool(link_up))
        self._apply(red, not bool(link_up))
        return "green" if link_up else "red"

    def _read_slot_states(self):
        """只读每槽绿灯的真实亮度，供界面示意灯与「系统实际显示」对齐。

        on=亮 / off=灭 / empty=没插盘 / error=盘名还在但块节点没了（掉盘、链路故障）。
        一个字节都不写 —— 这是原生档下唯一允许做的事。
        """
        out = []
        blk = "/sys/block"
        gone = getattr(self, "_slot_gone", None)
        if gone is None:
            gone = self._slot_gone = {}
        for slot, green, red in sata_leds():
            dev = slot_device(slot)
            if not dev:
                out.append("empty")
                gone[slot] = 0
                continue
            if not green:
                out.append("error")            # 有盘却没有对应的绿灯：硬件异常
                continue
            if os.path.isdir(blk) and not os.path.isdir(os.path.join(blk, dev)):
                # 盘名还在、块节点没了 = 掉盘。刚插上的盘会有一两拍没就绪，
                # 所以连续两拍才判故障，避免界面闪一下红。
                gone[slot] = gone.get(slot, 0) + 1
                out.append("error" if gone[slot] >= 2 else "off")
                continue
            gone[slot] = 0
            br = read_int(os.path.join(LED_DIR, green, "brightness"), None)
            out.append("error" if br is None else ("on" if br > 0 else "off"))
        return out

    def _beat(self, names, ms=SATA_BEAT_MS):
        """休眠盘位灯的「绿心跳」：亮 ms 毫秒再灭，每拍（TICK=4 s）做一次，
        默认 2 s 亮 / 2 s 灭 —— 一拍正好半亮半灭。

        为什么不交给内核 heartbeat 触发器（代码里早就这么写过）：
        灯是二值灯，内核心跳的节律固定为「快双跳 + 停顿」，实机观感就是硬盘读写灯，
        用户要的是缓慢的明灭。这块板子没编 timer / transient 触发器，也没有
        delay_on/delay_off、duration 可调，唯一能改观感的办法就是用户在进程侧点亮。
        开销：每拍 2 次 sysfs 写 + 1 次 sleep，睡不占 CPU，比软 PWM 便宜三个数量级。
        主循环末尾按 TICK 补偿，这 2 s 占用不会把节拍拖慢。
        """
        bases = []
        for n in names:
            base = os.path.join(LED_DIR, n)
            if self._cur_trigger(base) != "none":     # 内核 ata 会钉住亮度
                write(os.path.join(base, "trigger"), "none")
            if write(os.path.join(base, "brightness"), "1"):
                bases.append(base)
        if not bases:
            return
        time.sleep(ms / 1000.0)
        for base in bases:
            write(os.path.join(base, "brightness"), "0")

    def sata(self, override):
        """auto：绿灯交回内核 ata 触发器（活动闪、休眠灭），红灯灭。
        restore（原生）：只在切换进来的第一拍把绿=ataN / 红=灭 写一次，之后本守护
                一支盘位灯都不写 —— 真的「不干预」，内核与 DTB 是唯一主人。
                与 auto 的区别就在这里：auto 每拍回读纠偏，restore 放手。
        heartbeat（默认）：只在**盘休眠时**做单绿心跳 —— 每拍（4 s）把绿灯点亮
                2 s 再熄灭，一拍里半亮半灭，是缓慢的明灭。内核 heartbeat 触发器
                的节律是快双跳，看着跟硬盘读写灯一样，所以不用它；本机灯是二值灯，
                也没有 timer / transient 可调，进程侧点亮是唯一能改观感的做法。
                开销只有每拍两次 sysfs 写和一次 sleep（睡不占 CPU），不占内存。
                红色一律灭，不再靠混色显橙。盘醒着时照旧交回内核 ata 读写闪。
                绿灯写不动（别的机型 / 别的 DTB）时回落 orange，保证「睡下的盘一眼可见」。
        orange：休眠黄常亮只在**盘休眠时**出现 —— 盘 standby/sleeping 时红、绿两支灯
                **同时**点亮，两支独立二值灯同亮呈草黄；盘醒着时照样交回内核 ata，
                有读写就闪。常量亮度：进入/退出休眠各写两次 sysfs，此后一个字节都不写，
                不做软件 PWM、不做用户态翻转，单核开销为零。
                档位值沿用历史名 orange（老配置、老前端都这么写），观感是黄。
        off：全灭。
        breathe 是旧档位名，等价 auto（老配置里可能还留着），照样受理。

        返回每一槽的逻辑状态，供页面右上角的预览灯按真实状态上色：
        on=绿灯亮 / off=绿灯灭 / empty=空槽 / error=故障 /
        beat=休眠绿心跳 / orange=休眠黄常亮（历史档位名，观感为黄）/ off(强制)=全灭。
        auto 与 restore 两档返回的是**实测亮度**（只读），界面与系统实际显示一致。
        """
        if override == "breathe":
            override = "auto"
        if override == "restore":
            if not self._sata_restored:
                self._pwm_set([])
                for slot, green, red in sata_leds():
                    if not slot_device(slot):
                        self._apply(green, False)
                        self._apply(red, False)
                        continue
                    self._sata_native(slot, green, red)
                self._sata_restored = True
                log("盘位灯已交回 DTB 原生（绿=ataN 活动闪 / 红=灭），此后不再干预")
            # 之后每拍只读真实亮度：界面示意灯必须跟系统实际显示一致
            self._sata_states = self._read_slot_states()
            return self._sata_states
        self._sata_restored = False
        self._sata_states = []
        greens = []
        beat_greens = []
        states = []
        for slot, green, red in sata_leds():
            dev = slot_device(slot)
            if override == "off":
                self._apply(green, False)
                self._apply(red, False)
                states.append("off")
                continue
            if not dev:
                self._apply(green, False)
                self._apply(red, False)
                states.append("none")
                continue
            pwr = disk_power(dev)
            if override == "heartbeat" and pwr in ("standby", "sleeping"):
                # 单绿心跳：这里只把灯停在「灭」，真正的亮由本拍末尾的 _beat() 统一做一次
                #（一次 sleep 管所有睡下的盘，别一槽睡一个 300 ms）
                if green and self._apply(green, False):
                    self._apply(red, False)          # 红一律灭，不再混色
                    beat_greens.append(green)
                    states.append("beat")
                    continue
                # 绿灯写不动（别的机型 / 别的 DTB）：只亮红灯，保住「睡下可见」
                self._apply(red, True)
                states.append("orange")
                continue
            if override in ("orange", "yellow") and pwr in ("standby", "sleeping"):
                # 休眠黄常亮：红、绿两支灯同时点亮，两支独立二值灯同亮即呈草黄。
                # 常量亮度 —— 不做软件 PWM、不做用户态翻转，只在进出休眠各写两次 sysfs。
                # 档位值仍是历史名 orange（老配置、老前端都写它），yellow 一并受理。
                if green and self._apply(green, True):
                    self._apply(red, True)
                    states.append("yellow")
                    continue
                # 绿灯写不动（别的机型 / 别的 DTB）：只亮红灯，仍能一眼看出盘睡下了
                self._apply(red, True)
                states.append("orange")
                continue
            # 醒着（或 auto）：绿灯交内核 ata 读写闪，红灯灭（都按 DTB 原生口径）
            self._sata_native(slot, green, red)
            states.append("dark" if pwr in ("standby", "sleeping") else "work")
        self._pwm_set(greens)
        if beat_greens:
            self._beat(beat_greens)
        if override == "auto":
            # auto 也是交内核 ata：同样只读实测亮度，界面才和真实灯一致
            return self._read_slot_states()
        return states

    def release(self, why="应用停用", steady_sata=False, skip_power=False):
        """把 LED 交还 DTB 原生（应用停用、卸载时调用）。

        电源灯：绿=default-on（内核常亮）、红=灭（power:red 的 DTB 默认就是 none）；
        硬盘灯：绿=ataN（有读写才闪、休眠灭，不被支持时回落 disk-activity）、红=灭。
        steady_sata=True 时盘位绿灯改成「trigger=none + 亮度 1」常亮 —— 本机没有
        原生 led-set（`systemctl list-unit-files` 里查不到该单元），ataN 只在 ATA
        事件里点灯，空闲就是黑的，实机表现为「停用 → 黑 → 等好久才绿」。
        skip_power=True 时一根电源灯线都不写：关机流程里电源灯已由系统级关机钩子
        （led-shutdown / fix-fnenv-shutdown）切成橙灯，我们再写 default-on 会把它改回绿色。
        先停掉两个后台线程再写，否则 100Hz 那个线程会把手写的亮度冲掉。
        """
        self.steady()
        self._pwm_set([])
        time.sleep(PWM_PERIOD * 2)
        self._restored = False
        if not skip_power:
            self._power_native()
        n = 0
        for slot, g, r in sata_leds():
            # 只写 trigger，亮度交给内核 ata 管；某一槽失败不影响其它槽
            if steady_sata:
                self._apply(g, True)          # 绿灯常亮（立即可见，不等 IO）
                if r:
                    self._apply(r, False)
                n += 1
            elif self._sata_native(slot, g, r):
                n += 1
        log("LED 交还(%s)：%s，%d 个盘位绿灯%s" % (
            why,
            "电源灯不动（关机流程已由系统钩子接管）" if skip_power
            else "电源灯 green=default-on / red=灭",
            n, "常亮（本机无 led-set，不用 ataN 等 IO）" if steady_sata else "回 ataN 触发器"))
        return n


def release_buzzer():
    """蜂鸣器归零：本应用只在「测试」里响，但那次若正好被 kill / 异常打断，
    brightness 会停在 1 → 一直响。交还时无条件按 trigger=none + brightness=0 收尾。"""
    name = buzzer_led()
    if not name:
        return False
    base = os.path.join(LED_DIR, name)
    write(os.path.join(base, "trigger"), "none")
    write(os.path.join(base, "brightness"), "0")
    ok = (read(os.path.join(base, "brightness"), "") == "0")
    if ok:
        log("蜂鸣器交还：%s trigger=none / brightness=0" % name)
    else:
        log("蜂鸣器交还失败：%s brightness=%s" % (name, read(os.path.join(base, "brightness"), "?")))
    return ok


def clear_run_flags():
    """清掉一次性指示标记与残留 pid：这些不属于应用，但停在 /run 会被下一次
    开机 / 关机钩子误读成「那件事还在进行」，于是静默跳过自己的动作。"""
    gone = []
    for p in RUN_STALE_FLAGS:
        if not os.path.exists(p):
            continue
        try:
            os.remove(p)
            gone.append(p)
        except OSError as e:
            log("清理残留标记失败 %s：%r" % (p, e))
    if gone:
        log("已清理残留标记：%s" % " ".join(gone))
    return gone


def release_all(fan, leds, why="应用停用", steady_sata=False):
    """把手里的硬件整体交还系统：先风扇（不能等），再灯，最后蜂鸣器与 /run 标记。"""
    fan_state = fan.release(why)
    # 关机/重启中途被 systemd 停掉（或 /run/led-shutdown 已存在）时，电源灯已经归系统级
    # 关机钩子管，这里只交风扇和盘位灯，绝不把橙灯写回绿色。
    skip_power = system_stopping()
    try:
        leds.release(why, steady_sata=steady_sata, skip_power=skip_power)
    except Exception as e:            # 灯写失败不能挡住风扇的交还
        log("LED 交还(%s)异常：%r" % (why, e))
    release_buzzer()
    clear_run_flags()
    log("硬件交还完成(%s)：风扇=%s" % (why, fan_state))
    return fan_state


def ensure_native_conf():
    """首次启动兜底：配置文件不存在时写「原生」默认。

    规则只有一条：**只看文件在不在，绝不改写已有文件** ——
    新装 = 全部系统原生（风扇交回系统、灯光原色）；
    升级 / 覆盖安装 / 用户改过 = 一个字节都不动。
    用 O_CREAT|O_EXCL 原子创建，与 server 侧 ensure_native_defaults() 并行也不会互相覆盖。
    """
    made = []
    os.makedirs(CONF_DIR, exist_ok=True)
    for path, body in (
        (FAN_CONF,
         "# 风扇策略（新装默认 native = 交回系统；曲线锚点由界面/卡片写入）\n"
         "MODE=native\nPOLICY=native\nTEMP_PROFILE=native\nFAN_UI_MODE=native\n"),
        (LED_CONF,
         "# 灯光覆盖（新装默认 heartbeat = 休眠盘单绿心跳：亮 2 s、灭 2 s 缓慢明灭，\n"
         "#  只多两次 sysfs 写不占 CPU；yellow 要红绿同亮常亮、进出休眠各两次写，零开销；\n"
         "#  橙色 orange 要用户态软 PWM，约 3.8% 单核；\n"
         "#  restore = 写一次就交还原生）\n"
         "POWER_LED=restore\nSATA_LED=heartbeat\n"),
    ):
        if os.path.exists(path):
            continue
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            with os.fdopen(fd, "w") as f:
                f.write(body)
            made.append(path)
        except (FileExistsError, OSError) as e:
            if not isinstance(e, FileExistsError):
                log("写原生默认失败 %s：%r" % (path, e))
    if made:
        log("首次启动：已写入原生默认 %s" % " ".join(made))
    return made


def main():
    fan = Fan()
    leds = Leds()
    ensure_native_conf()
    log("s2hw-daemon 启动（pid=%d，tick=%ds）" % (os.getpid(), TICK))
    # 开机 / 关机那两声不在这里响：它们属于系统级指示，由 S2电源灯美化包的
    # led-indicator.sh（led-boot.service / led-shutdown.service）播放，并且那个包读的
    # 就是控制台写下的 /etc/s2hwctl/beep.conf（BEEP_PROMPT）。守护再响一声只会变成
    # 一声变两声，所以这里一条都不发。
    try:
        os.makedirs(os.path.dirname(STATUS), exist_ok=True)
        # 升级过渡：上一版把快照写在 eMMC 上，这里清掉那份残留，避免读者误读旧数
        if os.path.exists(STATUS_LEGACY):
            os.remove(STATUS_LEGACY)
    except OSError:
        pass
    hdd_pwr_last = ""
    while RUNNING:
        t0 = time.time()
        conf = read_kv(FAN_CONF)
        lc = read_kv(LED_CONF)
        ct = cpu_temp()
        ht_list = hdd_temps(conf)
        ht = max([t for _, t in ht_list]) if ht_list else None
        fan_mode, duty, src = fan.tick(conf, ct, ht, (conf.get("MODE") or "auto").lower())
        iface = default_iface()
        up = read("/sys/class/net/%s/carrier" % iface, "") == "1" if iface else False
        p_mode = (lc.get("POWER_LED") or "auto").lower()
        # 开机/关机指示由 S2电源灯美化包（led-boot.service / led-shutdown.service）负责，
        # 它们跑着的时候守护绝不碰电源灯，免得两边抢同一支灯。
        led_state = "system_indicator"
        if not (os.path.exists(LED_BOOT_FLAG) or os.path.exists(SHUTDOWN_FLAG)):
            led_state = leds.power(p_mode, up, system_stopping())
        sata_state = leds.sata((lc.get("SATA_LED") or "heartbeat").lower()) or []
        disks = " ".join("%s=%d" % (d or "-", round(t)) for d, t in ht_list)
        if ht_list:
            hdd_pwr = "active"
        elif HDD_ASLEEP:
            hdd_pwr = "standby"        # 全在睡：如实报 standby，别写成 unknown
        else:
            hdd_pwr = "unknown"
        kv = {
            # 温度一律整数：界面/卡片都按原样输出，写盘这一层就是唯一口径
            # （1.4.12 之前用 round(x,1)，面板与卡片就都变成 57.2 这种小数）
            "cpu_temp": "" if ct is None else int(round(ct)),
            "hdd_max_temp": "" if ht is None else int(round(ht)),
            "duty_pct": "" if duty is None else duty,
            "mode": fan_mode,
            "native_ok": "" if fan.native_ok is None else fan.native_ok,
            "hdd_source": "hwmon" if ht_list else "none",
            "source": src,
            "hdd_pwr": hdd_pwr,
            "disks": disks,
            "net_iface": iface,
            "net_up": 1 if up else 0,
            "power_led": led_state,
            "sata_state": " ".join(sata_state),
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        write_kv_atomic(STATUS, kv, "# s2hw-daemon 实时快照（tmpfs 内存盘，掉电即丢，守护一拍内重建，不要手改）")
        if hdd_pwr != hdd_pwr_last:
            log("硬盘温度来源=%s（%s）" % ("hwmon" if ht_list else "无", disks or "—"))
            hdd_pwr_last = hdd_pwr
        dt = TICK - (time.time() - t0)
        if dt > 0:
            time.sleep(dt)
    leds._pwm_set([])          # 退出前把做 PWM 的灯归零，别留下半亮的灯
    time.sleep(PWM_PERIOD * 2)
    # 应用被停用 / 卸载：把手里的灯和风扇交还系统；升级重启（没有标记）不做，避免抢一下再收回
    if os.path.exists(HANDOFF_FLAG):
        # 标记里写 "steady" = 本机没有原生 led-set，盘位灯直接常亮（别等 ata 事件）
        try:
            steady = open(HANDOFF_FLAG).read().strip().lower() == "steady"
        except OSError:
            steady = False
        release_all(fan, leds, "应用停用", steady_sata=steady)
        try:
            os.remove(HANDOFF_FLAG)
        except OSError:
            pass


def _stop(signum, frame):
    global RUNNING
    RUNNING = False


if __name__ == "__main__":
    if "--handback" in sys.argv[1:]:
        # 一次性交还：卸载 / 停用兜底用（守护已经不在跑时直接执行本命令）
        # --steady-sata：本机没有原生 led-set 时，由 cmd/main 传进来，盘位绿灯直接常亮，
        # 不再等 ata 事件（否则停用后先黑，等有读写才亮）。
        steady = "--steady-sata" in sys.argv[1:]
        fan = Fan()
        leds = Leds()
        release_all(fan, leds, "命令行 --handback", steady_sata=steady)
        try:
            os.remove(HANDOFF_FLAG)
        except OSError:
            pass
        sys.exit(0)
    if os.path.exists(HANDOFF_FLAG):      # 上一次停用留下的标记，别让它影响本次升级重启
        try:
            os.remove(HANDOFF_FLAG)
        except OSError:
            pass
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    try:
        main()
    except Exception as e:      # 守护不能静默死掉：写日志 + 非零退出让 systemd 拉起
        log("守护异常退出：%r" % (e,))
        raise
