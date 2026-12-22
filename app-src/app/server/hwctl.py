#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
hwctl —— S2 硬件控制台的硬件控制层

设计要点
--------
1) 所有操作统一抽象为 {op, params}，由 OPS 表分发。
   这样「root 直接执行」与「本地 agent 代理执行」两条路径完全同构：
   非 root 时把同样的 op 转发给以 root 常驻的 s2hw-agent 即可。
2) 配置写入采用「保留注释的 KEY=VALUE 就地替换」，不破坏原 conf 文件的说明文字。
3) 任何写操作都不会直接改动系统自带脚本，只改 conf + 重启对应服务，
   保证卸载/回滚后系统仍可自洽。
"""

import glob
import json
import math
import os
import re
import shutil
import subprocess
import time

# ---------------- 路径 ----------------
# 所有硬件配置都收在本应用自己的目录里，不再读写厂商补丁的 conf。
APP_CONF_DIR = "/etc/s2hwctl"
APP_BEEP_CONF = os.path.join(APP_CONF_DIR, "beep.conf")
# 开关机声光特效（内置脚本 20-开关机声光特效.sh）的「固定」标记：
#   1 = 卸载 / 停用本应用后仍保留脚本与两个 glow unit；0 = 随卸载撤除。
APP_GLOW_CONF = os.path.join(APP_CONF_DIR, "glow-persist.conf")
LED_OVERRIDE_CONF = os.path.join(APP_CONF_DIR, "led-override.conf")
FAN_CONF = os.path.join(APP_CONF_DIR, "fan.conf")          # 曲线锚点：卡片与 CLI 的唯一写面
FAN_STATUS = "/run/s2hwctl/fan-status"                        # 守护进程每拍写的实时快照（tmpfs，不占 eMMC）
APP_SCHED_CONF = "/etc/s2-power-schedule.conf"

VAR_DIR = os.environ.get("S2_VAR_DIR", "/var/apps/s2hwctl/var")
SCRIPTS_DIR = os.path.join(VAR_DIR, "scripts")
def share_scripts_dir():
    """外置脚本目录（唯一真源）。

    server.py 和本模块都用它，避免两处各写一份解析逻辑后取值不一致 ——
    那正是"文件搬走了、列表里却看不到"的原因。

    优先 TRIM_DATA_SHARE_PATHS（fnOS 安装/升级回调注入）；常驻的 cmd/main
    目前不注入它，所以按设备上真实存在的外置目录挑一个。**绝不回退内置区**：
    回退会把外来脚本落进 VAR_DIR/scripts，进而被误标成内置、删不掉。
    """
    env = os.environ.get("TRIM_DATA_SHARE_PATHS", "").split(":")[0]
    if env:
        return env
    for c in ("/vol1/@appshare/s2hwctl-scripts",
              "/vol1/@appshare/s2hwctl/scripts",
              "/home/s2hwctl/scripts"):
        if os.path.isdir(os.path.dirname(c)):
            return c
    return ""


SHARE_SCRIPTS = share_scripts_dir()


# 随包模块目录：fpk 里的 app/modules 落到 <app>/target/modules（target 指向 @appcenter）。
# 只为清单里那句「随包 vX / 本地 vY · 有新版」服务；目录不在就当作没有随包版本。
def pkg_modules_dir():
    env = os.environ.get("S2_MODULES_DIR", "")
    if env:
        return env
    base = os.path.dirname(VAR_DIR)
    for c in (os.path.join(base, "target", "modules"), os.path.join(base, "modules")):
        if os.path.isdir(c):
            return c
    return os.path.join(base, "target", "modules")


PKG_MODULES = pkg_modules_dir()

_S2PKG_VER_RE = re.compile(r"#S2PKG:.*ver=([0-9][0-9A-Za-z.]*)")


def s2pkg_ver(path):
    """读模块包声明头里的版本（前 5 行那行 #S2PKG:... ver=x.y.z）；取不到返回空。

    与 cmd/install_callback 的 s2mod_ver()、server.py 的同名函数同口径。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            head = "".join(f.readline() for _ in range(5))
    except OSError:
        return ""
    m = _S2PKG_VER_RE.search(head)
    return m.group(1) if m else ""


def s2ver_cmp(a, b):
    """按点分段逐段比数字，返回 -1/0/1；读不到版本号的一概当最旧。"""
    pa = [x for x in (a or "").split(".") if x]
    pb = [x for x in (b or "").split(".") if x]
    for i in range(max(len(pa), len(pb))):
        xa = pa[i] if i < len(pa) and pa[i].isdigit() else "0"
        xb = pb[i] if i < len(pb) and pb[i].isdigit() else "0"
        ia, ib = int(xa), int(xb)
        if ia > ib:
            return 1
        if ia < ib:
            return -1
    return 0

# 卡片待安装区：界面里「移除这张卡」把卡片目录整体搬到这里，卡片位真的空出来，
# 本体不丢。它跟着卡片状态文件走（同一目录），所以换 S2_CARDS_STATE 做夹具时
# 待安装区也跟着换，不会写到真实系统路径上。
CARDS_PENDING = os.path.join(
    os.path.dirname(os.environ.get("S2_CARDS_STATE", "/var/lib/s2-cards/active.json")),
    "pending")

# 卡片位本身（装上来的卡住这）。只为判断待安装区里的条目是不是已经装回去了：
# 用 .run 重装会把文件直接铺回卡片位，待安装区里那份同名旧副本就成了指向已装卡的
# 死条目，清单里不该再出现。
CARDS_LIVE = os.environ.get("S2_CARDS_DIR", "/usr/local/share/s2-cards")

# ---------------- 脚本/模块三态 ----------------
# 同一个模块只允许出现在下面三者之一，否则清单里会冒出「安装包」「待安装」两个同名条目：
#   未装：外置脚本区里的 .run 安装包（清单里 🧩，左键装）
#   已装：安装跑成功（退出码 0）后，安装包搬到 MOD_INSTALLED，清单里自动消失；
#         模块本体由它自己的位置代表（卡片位 / 自定义模块区）
#   待装：清单里删 .run → 搬到 MOD_PENDING（不真删）；自定义模块区「删除」→
#         模块目录整体搬到同一处。清单里 📦，左键装回、右键丢弃
MOD_HOME = os.environ.get("S2_MOD_STATE", "/var/lib/s2-modules")
MOD_INSTALLED = os.path.join(MOD_HOME, "installed")
MOD_PENDING = os.path.join(MOD_HOME, "pending")

# 内置一键脚本判定只认名字，不看目录（见文件末尾 BUILTIN_SCRIPT_NAMES）

LED_DIR = "/sys/class/leds"
HWMON_GLOB = "/sys/class/hwmon/hwmon*"
THERMAL_GLOB = "/sys/class/thermal/thermal_zone*"
COOLING_GLOB = "/sys/class/thermal/cooling_device*"

# 本应用自己的常驻服务。没有厂商补丁服务：灯 / 风扇 / 蜂鸣器全部由 s2hw-daemon
# 通过标准 sysfs（leds class、hwmon、thermal）驱动。
HW_SERVICES = ["s2hw-daemon", "s2-power-schedule"]


# ---------------- 基础工具 ----------------
def sh(cmd, timeout=20, shell=True):
    """执行命令，返回 (rc, output)"""
    try:
        p = subprocess.run(cmd, shell=shell, capture_output=True,
                           text=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except Exception as e:  # noqa
        return 1, str(e)


def is_root():
    return os.geteuid() == 0


def read_kv(path):
    """解析 KEY=VALUE（忽略 # 注释）"""
    out = {}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if "=" not in s:
                    continue
                k, v = s.split("=", 1)
                out[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return out


def read_fan_conf():
    """风扇策略快照：唯一来源 /etc/s2hwctl/fan.conf（s2hw-daemon 每拍读它）。"""
    return read_kv(FAN_CONF)


def write_kv(path, updates, header=None):
    """就地替换 KEY=VALUE，保留注释与未涉及的键；文件不存在则新建"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = []
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.read().splitlines()
    seen = set()
    new_lines = []
    for line in lines:
        s = line.strip()
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=", s)
        if m and m.group(1) in updates:
            k = m.group(1)
            new_lines.append("%s=%s" % (k, updates[k]))
            seen.add(k)
        else:
            new_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append("%s=%s" % (k, v))
    if header and not lines:
        new_lines.insert(0, header)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(new_lines) + "\n")
    os.replace(tmp, path)
    return True


def sysfs_write(path, value):
    try:
        with open(path, "w") as f:
            f.write(str(value))
        return True
    except Exception:
        return False


def sysfs_read(path, default=""):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except Exception:
        return default


def power_schedule_state():
    """
    定时开关机是“按需配置”的功能：没配就根本没有 unit，被关掉也是 inactive。
    这两种都不算故障，返回 idle（前端显示“未配置”，不标红）。
    真正的 unit 是 s2-power-shutdown.timer，不是 s2-power-schedule。
    """
    if not os.path.exists(APP_SCHED_CONF):
        return "idle"
    rc, out = sh("systemctl is-active s2-power-shutdown.timer 2>/dev/null", timeout=8)
    st = (out.strip().splitlines() or [""])[0].strip()
    return "active" if st == "active" else "idle"


def service_active(name):
    """
    返回服务状态串，供前端着色：
      active  -> 常驻服务正在运行（绿）
      done    -> 一次性(oneshot)服务已成功执行并退出（绿/中性，非故障）
      idle    -> 按需功能未配置 / 已关闭（灰，不算异常）
      unknown -> 服务单元不存在（前端隐藏）
      其它    -> 真正的异常（红）
    关键点：s2-power-schedule 不是真实 unit 名，真实的是 s2-power-shutdown.timer，
    没配定时开关机时它本来就不存在；oneshot 服务开机跑一次就退出，inactive 是正常终态。
    """
    if name == "s2-power-schedule":
        return power_schedule_state()
    rc, out = sh("systemctl is-active %s 2>/dev/null" % name, timeout=8)
    st = (out.strip().splitlines() or ["unknown"])[0].strip()
    if st in ("active", "unknown"):
        return st
    # inactive / failed / dead：先分清“单元不存在”与“真的挂了”
    rc2, info = sh("systemctl show -p LoadState,Type,Result %s 2>/dev/null" % name, timeout=8)
    load = ""
    typ = ""
    result = ""
    for line in info.splitlines():
        if line.startswith("LoadState="):
            load = line.split("=", 1)[1].strip()
        elif line.startswith("Type="):
            typ = line.split("=", 1)[1].strip()
        elif line.startswith("Result="):
            result = line.split("=", 1)[1].strip()
    if load in ("not-found", ""):
        return "unknown"
    if typ == "oneshot" and result in ("success", ""):
        return "done"
    return st


def restart_service(name):
    rc, out = sh("systemctl restart %s 2>&1 | head -5" % name, timeout=40)
    if rc != 0 and "not found" in out.lower():
        return False, "服务 %s 不存在" % name
    return True, out.strip() or "已重启"


# ---------------- LED ----------------
def list_leds():
    leds = []
    if not os.path.isdir(LED_DIR):
        return leds
    for name in sorted(os.listdir(LED_DIR)):
        base = os.path.join(LED_DIR, name)
        triggers = sysfs_read(os.path.join(base, "trigger"), "")
        leds.append({
            "name": name,
            "brightness": sysfs_read(os.path.join(base, "brightness"), "0"),
            "max_brightness": sysfs_read(os.path.join(base, "max_brightness"), "255"),
            "trigger": (re.findall(r"\[(.*?)\]", triggers) or ["none"])[0],
        })
    return leds


def apply_led(name, mode="on", brightness=None, on_ms=500, off_ms=500):
    """
    通用 LED class 写面（按 label 选择，不依赖 GPIO 编号与极性）。
    mode: on | off | blink
    返回 (ok, msg)
    """
    base = os.path.join(LED_DIR, name)
    if not os.path.isdir(base):
        return False, "LED %s 不存在" % name
    maxb = sysfs_read(os.path.join(base, "max_brightness"), "255")
    try:
        maxb = int(maxb) or 255
    except ValueError:
        maxb = 255
    if mode == "blink":
        sysfs_write(os.path.join(base, "trigger"), "timer")
        sysfs_write(os.path.join(base, "delay_on"), str(int(on_ms)))
        sysfs_write(os.path.join(base, "delay_off"), str(int(off_ms)))
        return True, "已设置为闪烁 %sms/%sms" % (on_ms, off_ms)
    sysfs_write(os.path.join(base, "trigger"), "none")
    val = maxb if mode == "on" else 0
    if brightness is not None and mode == "on":
        val = max(0, min(maxb, int(brightness)))
    sysfs_write(os.path.join(base, "brightness"), str(val))
    return True, "已%s" % ("点亮" if val else "熄灭")


# ---------------- 标准 sysfs 发现（不写死 GPIO / pwmchip / 网卡名） ----------------
LED_LABEL_RE = re.compile(r"^(?:sata|hdd|disk)(\d*):(green|red|blue)$")


def _read_int(path, default=None):
    v = sysfs_read(path, "")
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _led_by(pred):
    if not os.path.isdir(LED_DIR):
        return ""
    for name in sorted(os.listdir(LED_DIR)):
        if pred(name):
            return name
    return ""


def power_leds():
    """按 label 找电源灯：power:green / power:red；单色板只回一支。"""
    return {
        "green": _led_by(lambda n: n.startswith("power") and ("green" in n or ":" not in n)),
        "red": _led_by(lambda n: n.startswith("power") and "red" in n),
    }


def sata_led_map():
    """按 label 找盘位灯：sata1:green / sata1:red ……，槽位号取自 label 本身。"""
    out = {}
    if not os.path.isdir(LED_DIR):
        return out
    for name in sorted(os.listdir(LED_DIR)):
        hit = LED_LABEL_RE.match(name)
        if not hit:
            continue
        slot = hit.group(1) or "1"
        out.setdefault(slot, {})[hit.group(2)] = name
    return out


def buzzer_led():
    return _led_by(lambda n: "buzzer" in n or "beeper" in n or n == "beep")


def fan_hwmon():
    """找 pwm-fan 的 hwmon；以 name=pwm-fan 优先，其次任何暴露 pwm1 的 hwmon。"""
    best = ""
    for hw in glob.glob(HWMON_GLOB):
        if not os.path.exists(os.path.join(hw, "pwm1")):
            continue
        if sysfs_read(os.path.join(hw, "name"), "") == "pwm-fan":
            return hw
        if not best:
            best = hw
    return best


def cpu_temp():
    """优先 cpu / soc 类 thermal zone；否则取所有 zone 的最大值（℃）。"""
    other = []
    for z in glob.glob(THERMAL_GLOB):
        raw = _read_int(os.path.join(z, "temp"), None)
        if raw is None:
            continue
        typ = (sysfs_read(os.path.join(z, "type"), "") or "").lower()
        if "cpu" in typ or "soc" in typ:
            return round(raw / 1000.0, 1)
        other.append(raw)
    return round(max(other) / 1000.0, 1) if other else None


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


_PWR_CACHE = {}      # dev -> (time, state)
PWR_TTL = 30         # 秒；面板开着时最多每 30 s 问一次盘，面板关掉后一个命令都不发


def hdd_devs():
    """所有机械盘（queue/rotational=1 的 sd*），按名字排序。"""
    out = []
    for p in sorted(glob.glob("/sys/block/sd*")):
        d = os.path.basename(p)
        if disk_kind(d) == "hdd":
            out.append(d)
    return out


def disk_power(dev, force=False):
    """盘的电源状态：active / idle / standby / sleeping / unknown。

    口径与 fnOS 资源管理完全一致：`smartctl -a --json -n standby`。
    `-n standby` = 只发一次 ATA CHECK POWER MODE，盘在待机就当场退出、
    不读 SMART 数据、不读扇区 —— 资源管理面板实测就是这样，用户侧既没声音
    也不会把盘问醒。JSON 里的 power_mode 字段就是权威答案。

    [why-not-hdparm] 旧版用 `hdparm -C` 解析英文文本，脆弱且与 fnOS 口径不同；
    smartctl 一条命令给出结构化字段，还顺带能拿到型号/温度（本函数只用状态）。

    [ttl] 结果缓存 PWR_TTL 秒：面板 4 s 刷一次，但不会每 4 s 问一次盘；
    只有在"有人看界面"（read_fan_status 被调用）时才可能触发查询，
    没人看 → 零查询，盘该睡就睡。
    """
    if not dev:
        return "unknown"
    now = time.time()
    c = _PWR_CACHE.get(dev)
    if c and not force and (now - c[0]) < PWR_TTL:
        return c[1]
    st = ""
    try:
        r = subprocess.run(["smartctl", "-a", "--json", "-n", "standby", "/dev/" + dev],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=5, universal_newlines=True)
        out = r.stdout or ""
        j = json.loads(out) if out.strip().startswith("{") else {}
        pm = str(j.get("power_mode", "")).lower()
        if "standby" in pm:
            st = "standby"
        elif "sleep" in pm:
            st = "sleeping"
        elif "active" in pm or "idle" in pm:
            st = "active"
    except Exception:
        st = ""
    if not st:
        # smartctl 缺失 / 老盘不认 -n：退回 hdparm 文本解析
        try:
            r = subprocess.run(["hdparm", "-C", "/dev/" + dev],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               timeout=3, universal_newlines=True)
            out = (r.stdout or "").lower()
            if "sleeping" in out:
                st = "sleeping"
            elif "standby" in out:
                st = "standby"
            elif "active" in out or "idle" in out:
                st = "active"
        except Exception:
            st = ""
    st = st or "unknown"
    _PWR_CACHE[dev] = (now, st)
    return st


def disk_power_all(force=False):
    """[(dev, state)]：所有机械盘的电源状态（与 fnOS 资源管理同口径）。"""
    return [(d, disk_power(d, force)) for d in hdd_devs()]


PWR_HINT = "/run/s2hwctl/hdd-pwr"
_pwr_hint_last = ""      # 上次写进去的逐盘内容（不含 ts）
_pwr_hint_at = 0.0       # 上次写的时刻


def write_pwr_hint(pwr):
    """把「每盘真实电源状态」写进 tmpfs，供 s2hw-daemon 用来点亮休眠指示。

    [why] 守护平时靠内核 I/O 账本推断，必然慢于真实停转时刻；界面给人看的那一刻
    必须是真值（smartctl -n standby），灯却由守护写。这份提示文件就是两者之间的桥：
    90 秒内有效、只写 tmpfs（不碰 eMMC、不碰盘），过期后守护自动退回账本。
    [rewrite] 逐盘内容变了立刻重写；没变也最多每 30 秒补一次 ts，让"有人在看"这件事
    持续有效，同时不做无意义的每拍写文件。
    """
    global _pwr_hint_last, _pwr_hint_at
    if not pwr:
        return
    head = "".join("%s=%s\n" % (k, v) for k, v in sorted(pwr.items()))
    now = time.time()
    if head == _pwr_hint_last and (now - _pwr_hint_at) < 30:
        return
    body = "ts=%d\n" % int(now) + head
    try:
        os.makedirs(os.path.dirname(PWR_HINT), exist_ok=True)
        tmp = PWR_HINT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("# 每盘真实电源状态（界面按需核对，90 s 过期；守护只读）\n" + body)
        os.replace(tmp, PWR_HINT)
        _pwr_hint_last = head
        _pwr_hint_at = now
    except OSError:
        pass


def hdd_temps():
    """drivetemp / nvme / sata hwmon 暴露的硬盘温度，返回 [(设备名, ℃)]。

    不调 smartctl：那会唤醒休眠盘。没有 drivetemp 就是空列表，界面显示 —。
    [ssd-exclude] SSD / NVMe 一律跳过：它们的温度与风扇无关，而且常年 40℃+，
    盘一多就把曲线一直顶在中高转速。判定见 disk_kind()。
    [no-wake] 休眠盘绝不读 temp1_input：sysfs 读会下发 ATA SMART READ，
    对 SMART 命令敏感的盘会当场转起来。先判电源状态，休眠就跳过；
    盘被真实 I/O 唤醒后立刻恢复（与 s2hw-daemon 同口径）。
    """
    out = []
    for hw in glob.glob(HWMON_GLOB):
        if sysfs_read(os.path.join(hw, "name"), "") not in ("drivetemp", "nvme", "sata"):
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
        # [no-wake] 休眠盘先跳过，绝不读 temp1_input（敏感盘读一次就转起来）。
        if dev.startswith("sd") and disk_power(dev) in ("standby", "sleeping"):
            continue
        raw = _read_int(os.path.join(hw, "temp1_input"))
        # 0 / 负值 = 该盘没有温度传感器或读不到，不当成 0℃ 参与取最大值。
        if raw is None or raw <= 0:
            continue
        out.append((dev, raw / 1000.0))
    return out


def fan_cooling_cdev():
    """DTB 把 pwm-fan 注册成了哪个 thermal cooling_device（返回 type，没有就空串）。

    不能拿 cur_state>0 判断「内核接管」：这台 RK3568 的 pwm-fan 驱动会让 cur_state
    跟着 pwm1 一起走（写 76→1、128→2…），用户态自己写出来的档位也会让 cur_state>0。
    """
    for cd in glob.glob(COOLING_GLOB):
        typ = (sysfs_read(os.path.join(cd, "type"), "") or "").strip()
        if "pwm" in typ.lower() or "fan" in typ.lower():
            return typ
    return ""


def _default_iface():
    """取默认路由网卡；没有默认路由时取第一块 carrier=1 的非 lo 网卡。"""
    try:
        with open("/proc/net/route", "r") as f:
            for line in f.read().splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "00000000":
                    return parts[0]
    except OSError:
        pass
    try:
        for n in sorted(os.listdir("/sys/class/net")):
            if n == "lo":
                continue
            if sysfs_read("/sys/class/net/%s/carrier" % n, "0") == "1":
                return n
    except OSError:
        pass
    return ""


def net_link_info():
    """电源灯的网络状态输入：链路 up/down + 网卡名。全部读标准 /sys/class/net。"""
    iface = _default_iface()
    if not iface:
        return {"up": None, "iface": "", "deployed": False}
    carrier = sysfs_read("/sys/class/net/%s/carrier" % iface, "")
    oper = sysfs_read("/sys/class/net/%s/operstate" % iface, "")
    up = True if carrier == "1" else (False if carrier == "0" else oper == "up")
    return {"up": up, "iface": iface, "deployed": True}


def _temp_int(v):
    """温度展示统一成整数 ℃（四舍五入）。

    系统原始值是毫摄氏度整数（如 52375），应用层除以 1000.0 才产生 .375 这种小数。
    旧版 fan-api.py 用 int() 收敛，1.3.x 迁移到 daemon+hwctl 时丢掉了这步，
    导致界面从整数变小数。这里只收敛「展示出口」，cpu_temp()/hdd_temps() 的
    计算精度保持不变（风扇曲线插值仍用原浮点值）。
    空值 / 非数字原样返回，前端照旧显示 —。
    """
    if v is None or v == "":
        return v
    try:
        return int(math.floor(float(v) + 0.5))
    except (TypeError, ValueError):
        return v


def read_fan_status():
    """守护写下的实时快照；守护没起来时用 sysfs 直读兜底，界面不至于一片 —。"""
    d = read_kv(FAN_STATUS)
    ct = cpu_temp()
    # [no-wake] 守护在跑（快照有 ts）就以快照为准，不再重复读温度——
    # 否则每打开一次面板就等于对所有盘补发一轮 SMART READ，把休眠盘吵醒。
    ht = [] if d.get("ts") else hdd_temps()
    disk_txt = " ".join("%s=%d" % (dev or "-", int(math.floor(t + 0.5))) for dev, t in ht)
    # [live-pwr] 硬盘电源状态取真值：与 fnOS 资源管理同一条 `smartctl -n standby`，
    # 带 PWR_TTL 缓存（面板开着最多每 30 s 问一次，关掉面板零查询）。
    # 守护的账本是"连续无 I/O 满阈值才判睡"，必然慢于真实停转时刻；界面给人看的
    # 那一刻必须是真值，所以这里按需核对一次，而不是等账本到期。
    pwr = {}
    try:
        for dev, st in disk_power_all():
            pwr[dev] = st
    except Exception:
        pwr = {}
    pwr_txt = " ".join("%s=%s" % (k, v) for k, v in sorted(pwr.items()))
    if pwr:
        # 顺手把真值交给守护点灯（tmpfs、90 s 有效；没人看界面就自然过期）
        write_pwr_hint(pwr)
    hdd_pwr = d.get("hdd_pwr", "unknown")
    if pwr:
        vals = list(pwr.values())
        if all(v in ("standby", "sleeping") for v in vals):
            hdd_pwr = "standby"
        elif any(v in ("active", "idle") for v in vals):
            hdd_pwr = "active"
        elif any(v == "unknown" for v in vals):
            hdd_pwr = "unknown"
    return {
        "cpu_temp": _temp_int(d.get("cpu_temp", "" if ct is None else ct)),
        "hdd_max_temp": _temp_int(d.get("hdd_max_temp", "" if not ht else max(t for _, t in ht))),
        "fan_level": d.get("duty_pct", ""),
        "fan_mode": d.get("mode", ""),
        "fan_source": d.get("hdd_source", "hwmon" if ht else "none"),
        "duty_source": d.get("source", "default"),
        "hdd_pwr": hdd_pwr,
        "disk_pwr": pwr_txt,
        "disks": d.get("disks", disk_txt),
        "sata_state": d.get("sata_state", ""),
        "power_led": d.get("power_led", ""),
    }


def fan_duty_from_conf(conf, ct, ht):
    """与卡片 / 守护同一套算术：两路 4 锚点线性插值、取高、T1 以下停转。

    T1 处从 0 阶跃到起转值（d1=30），T4 处到 100%，与旧策略层口径一致。
    """

    def one(t, t1, t2, t3, t4, d2, d3, d1=30, d4=100):
        if t is None or t < t1 or t4 <= t1:
            return 0
        if t >= t4:
            return d4
        if t < t2:
            return int(round(d1 + (d2 - d1) * (t - t1) / float(t2 - t1))) if t2 > t1 else d1
        if t < t3:
            return int(round(d2 + (d3 - d2) * (t - t2) / float(t3 - t2))) if t3 > t2 else d2
        return int(round(d3 + (d4 - d3) * (t - t3) / float(t4 - t3))) if t4 > t3 else d3

    def gi(key, default):
        try:
            return int(conf.get(key, default))
        except (TypeError, ValueError):
            return default

    c = one(ct, gi("CPU_T1", 60), gi("CPU_T2", 65), gi("CPU_T3", 72), gi("CPU_T4", 80),
            gi("CPU_D2", 30), gi("CPU_D3", 70))
    h = one(ht, gi("HDD_T1", 42), gi("HDD_T2", 48), gi("HDD_T3", 52), gi("HDD_T4", 55),
            gi("HDD_D2", 30), gi("HDD_D3", 70))
    return max(c, h)


def load_app_conf(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_app_conf(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return True


# ---------------- 定时开关机 ----------------
def rtc_wake_supported():
    """检测 RTC 是否支持定时唤醒（wakealarm 可写即认为支持）"""
    for p in glob.glob("/sys/class/rtc/rtc*/wakealarm"):
        if os.access(p, os.W_OK):
            return True
    return False


def op_set_power_schedule(params):
    enabled = 1 if params.get("enabled") else 0
    shutdown_time = (params.get("shutdown_time") or "").strip()
    boot_time = (params.get("boot_time") or "").strip()

    import re
    hhmm = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
    if shutdown_time and not hhmm.match(shutdown_time):
        return False, "关机时间格式应为 HH:MM（24 小时制）"
    if boot_time and not hhmm.match(boot_time):
        return False, "开机时间格式应为 HH:MM（24 小时制）"

    updates = {
        "ENABLED": str(enabled),
        "SHUTDOWN_TIME": shutdown_time,
        "BOOT_TIME": boot_time,
    }
    write_kv(APP_SCHED_CONF, updates)
    # 应用：写 timer / 设 RTC 闹钟
    rc, out = sh("/usr/local/sbin/s2-power-schedule.sh apply 2>&1", timeout=30)
    if not rtc_wake_supported() and boot_time:
        return True, "已保存，但本机未检测到 RTC 唤醒能力，定时开机可能不生效；定时关机正常。"
    return True, "已保存并应用定时开关机配置"


# ---------------- 蜂鸣器 ----------------
# 30~600ms：再长就只是「难听」，不是提醒了（用户原话：3 秒太长，1 秒都觉得长）
BEEP_MS_MIN, BEEP_MS_MAX = 30, 600


def beep(ms=280):
    """蜂鸣器：标准 LED class（DTB 里 label=buzzer），不碰平台私有 gpio_ctrl。

    用 try/finally 收尾：这一声若正好撞上「停用 / 卸载 / 进程被杀」，没有 finally
    就会把 brightness 停在 1，蜂鸣器一直响到断电。
    """
    ms = max(BEEP_MS_MIN, min(BEEP_MS_MAX, int(ms)))
    led = buzzer_led()
    if not led:
        return False, "未找到蜂鸣器（/sys/class/leds 下没有 buzzer / beeper 标签）"
    base = os.path.join(LED_DIR, led)
    maxb = _read_int(os.path.join(base, "max_brightness"), 1) or 1
    sysfs_write(os.path.join(base, "trigger"), "none")
    try:
        sysfs_write(os.path.join(base, "brightness"), str(maxb))
        time.sleep(ms / 1000.0)
    finally:
        sysfs_write(os.path.join(base, "brightness"), "0")
    return True, "蜂鸣 %dms（%s）" % (ms, led)


# ---------------- 状态汇总 ----------------
def collect_sensor():
    """仅返回实时传感器数据——温度、转速、服务、网络链路、灯光覆盖。
    不读配置文件、不扫脚本/补丁目录。供前端 2 秒轮询使用。"""
    fs = read_fan_status()
    return {
        "root": is_root(),
        "hostname": sysfs_read("/proc/sys/kernel/hostname", ""),
        "port": os.environ.get("PORT", ""),
        "agent": os.environ.get("S2_AGENT_URL", ""),
        "cpu_temp": fs["cpu_temp"],
        "hdd_max_temp": fs["hdd_max_temp"],
        "fan_level": fs["fan_level"],
        "fan_mode": fs["fan_mode"],
        # hdd_source = 硬盘温度从哪读（hwmon / none）
        # duty_source = 占空比由谁给（curve / manual / thermal / default）
        # hdd_pwr = 硬盘电源状态（active / idle / standby / unknown）
        "fan_source": fs["fan_source"],
        "duty_source": fs["duty_source"],
        "hdd_pwr": fs["hdd_pwr"],
        "disk_pwr": fs["disk_pwr"],
        "disks": fs["disks"],
        "sata_state": fs["sata_state"],
        "power_led": fs["power_led"],
        "services": {s: service_active(s) for s in HW_SERVICES},
        "net_link": net_link_info(),
        "uptime": (open("/proc/uptime").read().split()[0] if os.path.exists("/proc/uptime") else ""),
        "led_override": {
            "power": read_kv(LED_OVERRIDE_CONF).get("POWER_LED", "auto"),
            "sata": read_kv(LED_OVERRIDE_CONF).get("SATA_LED", "heartbeat"),
        },
        "leds": list_leds(),
        "conf": {"led_override": {
            "power": read_kv(LED_OVERRIDE_CONF).get("POWER_LED", "auto"),
            "sata": read_kv(LED_OVERRIDE_CONF).get("SATA_LED", "heartbeat"),
        }},
    }


def collect_status():
    fs = read_fan_status()
    st = {
        "root": is_root(),
        "uid": os.geteuid(),
        "hostname": sysfs_read("/proc/sys/kernel/hostname", ""),
        "uptime": (open("/proc/uptime").read().split()[0] if os.path.exists("/proc/uptime") else ""),
        "services": {s: service_active(s) for s in HW_SERVICES},
        "leds": list_leds(),
        "cpu_temp": fs["cpu_temp"],
        "hdd_max_temp": fs["hdd_max_temp"],
        "fan_level": fs["fan_level"],
        "fan_mode": fs["fan_mode"],
        "fan_source": fs["fan_source"],
        "duty_source": fs["duty_source"],
        "hdd_pwr": fs["hdd_pwr"],
        "disk_pwr": fs["disk_pwr"],
        "disks": fs["disks"],
        "sata_state": fs["sata_state"],
        "power_led": fs["power_led"],
        "conf": {
            "beep": load_app_conf(APP_BEEP_CONF),
            "glow": {"persist": read_glow_persist()},
            "fan": read_fan_conf(),
            "led_override": {
                "power": read_kv(LED_OVERRIDE_CONF).get("POWER_LED", "auto"),
                "sata": read_kv(LED_OVERRIDE_CONF).get("SATA_LED", "heartbeat"),
            },
            "power_schedule": {
                "enabled": read_kv(APP_SCHED_CONF).get("ENABLED", "0"),
                "shutdown_time": read_kv(APP_SCHED_CONF).get("SHUTDOWN_TIME", ""),
                "boot_time": read_kv(APP_SCHED_CONF).get("BOOT_TIME", ""),
                "rtc_wake": rtc_wake_supported(),
            },
        },
        # 发现结果：页面据此决定灯 / 风扇 / 蜂鸣器这些块要不要显示，
        # 不再假设某块板一定有某几个 GPIO。
        "hardware": {
            "power_led": power_leds(),
            "sata_leds": sata_led_map(),
            "buzzer": buzzer_led(),
            "fan_hwmon": os.path.basename(fan_hwmon()),
            "thermal_cooling": fan_cooling_cdev(),
        },
        "scripts": list_scripts(),
        "patches": [patch_view(m) for m in scan_patch_modules()],
        "patch_warnings": PATCH_SCAN_WARNINGS,
        "port": os.environ.get("PORT", ""),
        "agent": os.environ.get("S2_AGENT_URL", ""),
        "net_link": net_link_info(),
        # 每项此刻是否等于系统原生默认：界面据此把「改过的项」标橙
        "native": native_flags(),
    }
    return st


# 内置脚本白名单：判定"内置"只看名字，不看目录。
# 按目录判会把误落在内置区的外来脚本一起标成内置，界面上就分不出、也删不掉。
# 这些脚本只读诊断、只用标准 sysfs/网络接口，不刷 DTB、不部署厂商驱动、不做自愈。
BUILTIN_SCRIPT_NAMES = (
    "00-硬件自检.sh",
    "10-收集诊断信息.sh",
    # 20 是安装型（会写 /usr/local/sbin 与 systemd 单元），不是只读诊断；
    # 但它和 00/10 一样是随 fpk 发、由应用自己校验的内置脚本，
    # 用户口径是「00/10/20 一律无条件放行」，所以照样进白名单、不弹风险确认。
    "20-开关机声光特效.sh",
    "_common.sh",
)


def pending_card_items():
    """待安装区里的卡片模块，作为「可安装条目」混进脚本清单。

    条目的 name 就是卡片 id（前端据此调 /api/cards/install），另带 kind="card"
    让前端把它渲染成待安装模块（左键安装、右键丢弃），而不是当脚本执行 ——
    待安装区里放的是卡片目录，不是 .sh/.run，交给脚本执行路径只会失败。
    """
    out = []
    try:
        names = sorted(os.listdir(CARDS_PENDING))
    except OSError:
        return out
    for name in names:
        d = os.path.join(CARDS_PENDING, name)
        cj = os.path.join(d, "card.json")
        if not os.path.isfile(cj):
            continue
        # 已经装回卡片位（例如用户直接用 .run 重装）：这条待安装条目作废，
        # 免得清单里出现一个点了只会回「已经在卡片位上了」的死入口。
        if os.path.isfile(os.path.join(CARDS_LIVE, name, "card.json")):
            continue
        try:
            with open(cj, "r", encoding="utf-8") as f:
                m = json.load(f)
        except Exception:  # noqa
            continue
        if not isinstance(m, dict):
            continue
        size = 0
        try:
            for root, _dirs, files in os.walk(d):
                for fn in files:
                    size += os.path.getsize(os.path.join(root, fn))
        except OSError:
            pass
        try:
            mtime = int(os.path.getmtime(d))
        except OSError:
            mtime = 0
        out.append({"name": name, "path": d, "builtin": False, "ext": True,
                    "size": size, "mtime": mtime, "kind": "card",
                    "title": str(m.get("title") or name),
                    "version": str(m.get("version") or ""),
                    "subclass": str(m.get("subclass") or "")})
    return out


def _mod_basename(name):
    return os.path.basename(str(name or "")).replace("..", "")


def installed_module_ver(name):
    """已装区里那份安装包的版本；没有就是空串（当作最旧）。"""
    return s2pkg_ver(os.path.join(MOD_INSTALLED, _mod_basename(name)))


def pending_module_items(store=True):
    """待安装区里的模块条目，两种形态都折成清单条目：

      <名字>.run   清单里删掉的安装包       → kind="module"
      <模块 id>/   自定义模块区删掉的模块整体 → kind="patchmod"

    和卡片待安装区（kind="card"）一样只当「可安装条目」：既不是 .sh 也不是 .run，
    永不进内置白名单，也不会被当成脚本执行。
    """
    out = []
    try:
        names = sorted(os.listdir(MOD_PENDING))
    except OSError:
        return out
    for nm in names:
        p = os.path.join(MOD_PENDING, nm)
        if os.path.isdir(p):
            cf = os.path.join(p, "module.conf")
            if not os.path.isfile(cf):
                continue
            if os.path.isdir(os.path.join(PATCH_DIR, nm)):
                continue                      # 已经搬回 patches.d 了，这条作废
            kv = read_kv(cf)
            size, mtime = 0, 0
            try:
                for root, _dirs, files in os.walk(p):
                    for fn in files:
                        size += os.path.getsize(os.path.join(root, fn))
                mtime = int(os.path.getmtime(p))
            except OSError:
                pass
            out.append({"name": nm, "path": p, "builtin": False, "ext": True,
                        "size": size, "mtime": mtime, "kind": "patchmod",
                        "title": kv.get("TITLE", nm),
                        "version": kv.get("MODULE_VER", "")})
            continue
        if not nm.endswith(".run") or not os.path.isfile(p):
            continue
        if os.path.isfile(os.path.join(SHARE_SCRIPTS, nm)) or \
                os.path.isfile(os.path.join(SCRIPTS_DIR, nm)):
            continue                          # 又放回清单了，别再重复列
        out.append({"name": nm, "path": p, "builtin": False, "ext": True,
                    "size": os.path.getsize(p), "mtime": int(os.path.getmtime(p)),
                    "kind": "module", "title": _strip_tail_ver(nm[:-4]),
                    "version": s2pkg_ver(p)})
    return _dedupe_pending(out) if store else out


def _archive_pending(path, name):
    """把待安装区里多余的那份（旧壳/重复）收进已装区存档 —— 不真删。"""
    try:
        os.makedirs(MOD_INSTALLED, exist_ok=True)
        dst = os.path.join(MOD_INSTALLED, name)
        if os.path.exists(dst):
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            else:
                os.remove(dst)
        shutil.move(str(path), dst)
        return True
    except (OSError, shutil.Error):
        return False


def _ver_tuple(v):
    """'6.2.0' → (6,2,0)，比版本用；解析不了就 (0,)。"""
    parts = []
    for x in str(v or "").strip().split("."):
        parts.append(int(x) if x.isdigit() else 0)
    return tuple(parts) or (0,)


def _pending_rank(it):
    """同名的几份里谁该留下：模块整体 > 安装包；同形态看版本谁新。"""
    return (2 if it.get("kind") == "patchmod" else 1, _ver_tuple(it.get("version")))


def _list_installer_index():
    """清单里现有的 .run：规范化名 → (文件名, 版本)。

    用来判断"待安装区那份其实清单里也有"，别让同一份安装包两处同时出现。
    """
    idx = {}
    for d in (SCRIPTS_DIR, SHARE_SCRIPTS):
        if not d or not os.path.isdir(d):
            continue
        for f in sorted(glob.glob(os.path.join(d, "*.run"))):
            nm = os.path.basename(f)
            if nm in BUILTIN_SCRIPT_NAMES:
                continue
            n = _norm_mod_name(nm)
            if n:
                idx.setdefault(n, (nm, s2pkg_ver(f)))
    return idx


def _dedupe_pending(items):
    """待安装区里同一个模块只留一条。

    真机上出现过「关机setmac守卫.run」和「关机setmac守卫-6.2.0.run」两份旧壳并排变成
    两条 📦 待安装（名字只差个尾版本）。这里按"标题去空格、去尾版本"归并：
    谁更像本体谁留下（模块整体 > 安装包，同形态比版本），其余收进已装区存档；
    要是这个模块其实已经装回来了（patches.d 里有），也一并收走。
    """
    installed = _module_title_index(include_pending=False)
    list_idx = _list_installer_index()
    kept = {}
    final = []
    for it in items:
        key = _norm_mod_name(it.get("title") or it.get("name"))
        if not key:
            final.append(it)
            continue
        if key in installed and it.get("kind") != "patchmod":
            if _archive_pending(it["path"], it["name"]):
                continue                      # 模块已装回来，这个旧壳收进存档
        if it.get("kind") == "module":
            li = list_idx.get(key)
            if li and _ver_tuple(it.get("version")) <= _ver_tuple(li[1]):
                if _archive_pending(it["path"], it["name"]):
                    continue                  # 清单里还摆着同一份（或更新）的安装包，这条多余
        if key in kept:
            cur = kept[key]
            if _pending_rank(it) > _pending_rank(cur):
                if _archive_pending(cur["path"], cur["name"]):
                    final[final.index(cur)] = it
                    kept[key] = it
                # 存档失败就两份都留着，不制造"看不见但还占地方"的幽灵
            else:
                _archive_pending(it["path"], it["name"])
            continue
        kept[key] = it
        final.append(it)
    return final


def mod_state_snapshot():
    """当前"在位"的模块集合：自定义模块 id + 卡片位目录名。

    用来判断一次 .run 安装到底有没有落位 —— 有些安装器收尾语句的返回码不是 0，
    只看 rc 会把"其实装好了"误判成失败，安装包就一直赖在清单里。
    """
    ids = set()
    try:
        ids |= set("mod:" + x["id"] for x in scan_patch_modules())
    except Exception:                     # noqa
        pass
    try:
        for n in os.listdir(CARDS_LIVE):
            if os.path.isdir(os.path.join(CARDS_LIVE, n)):
                ids.add("card:" + n)
    except OSError:
        pass
    return ids


def park_installed(path):
    """安装跑成功 → 把安装包从外置脚本区搬到「已装」区，清单里自动消失。

    只处理外置 .run；内置脚本和 .sh 不动。模块本体已经落在它自己的位置
    （卡片位 / patches.d），所以清单里不需要再留一份安装包 —— 留着就会出现
    「一个安装包 + 一个待安装」两个同名条目。
    """
    nm = os.path.basename(str(path or ""))
    if not nm.endswith(".run") or nm in BUILTIN_SCRIPT_NAMES:
        return False, ""
    src = os.path.abspath(path)
    for d in (SCRIPTS_DIR, SHARE_SCRIPTS):
        if d and os.path.dirname(src) == os.path.abspath(d):
            break
    else:
        return False, ""                      # 隔离区/别处的文件不归这里管
    try:
        os.makedirs(MOD_INSTALLED, exist_ok=True)
        dst = os.path.join(MOD_INSTALLED, nm)
        if os.path.exists(dst):
            os.remove(dst)          # 同名旧副本（重装同一个包）先清掉，免得 move 闹别扭
        # 外置脚本区在 /vol1（数据卷）、已装区在 /var/lib（系统卷），os.replace 跨
        # 挂载点必报 EXDEV；shutil.move 同盘走 rename、跨盘自动 copy2 + unlink。
        shutil.move(src, dst)
    except (OSError, shutil.Error) as e:
        return False, "搬到已装区失败：%s（安装包先留在清单，可稍后右键再处理）" % e
    return True, "%s 已归入「已装」，清单里自动移走" % nm


def park_pending(src):
    """把清单里的安装包（或已装模块目录）整体搬进待安装区 —— 不真删。

    清单里删掉的 .run、自定义模块区删掉的模块目录，都走这一条：
    文件/目录原样留着，清单里变成 📦 待安装，右键「装回」或「丢弃」。
    """
    if not os.path.exists(src):
        return False, "文件不存在：%s" % src
    try:
        os.makedirs(MOD_PENDING, exist_ok=True)
        dst = os.path.join(MOD_PENDING, os.path.basename(src))
        if os.path.exists(dst):
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            else:
                os.remove(dst)
        shutil.move(src, dst)
    except OSError as e:
        return False, "移到待安装区失败：%s" % e
    return True, "已移入待安装区：%s（右键可「装回」或「丢弃」）" % os.path.basename(src)


def restore_pending(name, kind="module"):
    """把待安装条目装回去。

    module   → 安装包放回外置脚本区（清单里变回 🧩，点一下才装，不会偷偷执行）
    patchmod → 模块目录整体搬回 patches.d，再跑该模块自己的 ENABLE 序列把服务装回来
    """
    name = _mod_basename(name)
    p = os.path.join(MOD_PENDING, name)
    if not os.path.exists(p):
        return False, "待安装区里没有 %s" % name
    if os.path.isdir(p):
        if os.path.isdir(os.path.join(PATCH_DIR, name)):
            return False, "patches.d 里已经有 %s 了，先删掉它再装回" % name
        os.makedirs(PATCH_DIR, exist_ok=True)
        dst = os.path.join(PATCH_DIR, name)
        shutil.move(p, dst)
        m = next((x for x in scan_patch_modules() if x["id"] == name), None)
        if not m:
            return True, "已搬回 %s（模块未通过校验，未自动启用）" % dst
        title = m.get("title") or name
        if not m.get("enable"):
            return True, "已搬回并登记：%s（该模块没声明启用序列）" % title
        ok, msg = op_patch({"id": name, "action": "apply"})
        if ok:
            return True, "已装回并启用：%s" % title
        return False, "已搬回但启用失败：%s" % msg
    base = SHARE_SCRIPTS or SCRIPTS_DIR
    if not base:
        return False, "找不到外置脚本区，%s 留在待安装区" % name
    os.makedirs(base, exist_ok=True)
    dst = os.path.join(base, name)
    if os.path.exists(dst):
        return False, "清单里已有同名文件：%s" % name
    try:
        shutil.move(p, dst)      # 待安装区在 /var/lib、脚本区在 /vol1，跨盘只能 move
    except (OSError, shutil.Error) as e:
        return False, "放回清单失败：%s" % e
    return True, "已放回清单：%s（左键运行即安装）" % name


def discard_pending(name):
    """丢弃待安装区里的条目 —— 只有用户明确要丢才真删。"""
    name = _mod_basename(name)
    p = os.path.join(MOD_PENDING, name)
    if not os.path.exists(p):
        return False, "待安装区里没有 %s" % name
    try:
        if os.path.isdir(p):
            shutil.rmtree(p)
        else:
            os.remove(p)
    except OSError as e:
        return False, "丢弃失败：%s" % e
    return True, "已丢弃 %s" % name


def installed_items():
    """回收站内容：已装区里被收走的安装包 / 模块整体。

    清单里装完就自动收走（见 park_installed / _dedupe_pending / reconcile_installers），
    收走的东西放这儿，能还回去、也能真删 —— 不然这里就是个看不见的垃圾场。
    """
    out = []
    try:
        names = sorted(os.listdir(MOD_INSTALLED))
    except OSError:
        return out
    for nm in names:
        p = os.path.join(MOD_INSTALLED, nm)
        if os.path.isdir(p):
            cf = os.path.join(p, "module.conf")
            if not os.path.isfile(cf):
                continue
            kv = read_kv(cf)
            size = 0
            try:
                for root, _dirs, files in os.walk(p):
                    for fn in files:
                        size += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
            out.append({"name": nm, "kind": "patchmod",
                        "title": kv.get("TITLE", nm),
                        "version": kv.get("MODULE_VER", ""),
                        "size": size, "mtime": int(os.path.getmtime(p))})
            continue
        if not nm.endswith(".run") or not os.path.isfile(p):
            continue
        out.append({"name": nm, "kind": "module",
                    "title": _strip_tail_ver(nm[:-4]),
                    "version": s2pkg_ver(p),
                    "size": os.path.getsize(p), "mtime": int(os.path.getmtime(p))})
    return sorted(out, key=lambda x: -x.get("mtime", 0))


def restore_installed(name):
    """从回收站还原：先搬回待安装区，再走待安装区那套装回逻辑。

    .run → 放回清单（变回 🧩，左键才装，不偷偷跑）
    模块整体 → 搬回 patches.d 并重新启用
    """
    name = _mod_basename(name)
    p = os.path.join(MOD_INSTALLED, name)
    if not os.path.exists(p):
        return False, "回收站里没有 %s" % name
    try:
        os.makedirs(MOD_PENDING, exist_ok=True)
        dst = os.path.join(MOD_PENDING, name)
        if os.path.exists(dst):
            if os.path.isdir(dst):
                shutil.rmtree(dst)
            else:
                os.remove(dst)
        shutil.move(p, dst)              # 系统卷内部，但模块目录可能是目录，move 稳
    except (OSError, shutil.Error) as e:
        return False, "从回收站搬回失败：%s" % e
    return restore_pending(name, "patchmod" if os.path.isdir(dst) else "module")


def discard_installed(name):
    """回收站单项真删 —— 只有用户明确点了才删。"""
    name = _mod_basename(name)
    p = os.path.join(MOD_INSTALLED, name)
    if not os.path.exists(p):
        return False, "回收站里没有 %s" % name
    try:
        if os.path.isdir(p):
            shutil.rmtree(p)
        else:
            os.remove(p)
    except OSError as e:
        return False, "删除失败：%s" % e
    return True, "已彻底删除 %s" % name


def _installed_bulk(fn, verb):
    """回收站整批操作：逐条跑，成功失败都数清，别一句"完成"盖住半失败。"""
    items = installed_items()
    if not items:
        return True, "回收站是空的，没什么可%s" % verb
    done, fail = 0, []
    for it in items:
        ok, msg = fn(it["name"])
        if ok:
            done += 1
        else:
            fail.append(msg)
    if not fail:
        return True, "已%s %d 项" % (verb, done)
    head = "已%s %d 项，%d 项没成：%s" % (verb, done, len(fail), fail[0])
    if len(fail) > 1:
        head += "（其余同类原因，逐条处理即可）"
    return done > 0, head


def restore_all_installed():
    return _installed_bulk(restore_installed, "还原")


def discard_all_installed():
    return _installed_bulk(discard_installed, "清空")


_MOD_TAIL_VER = re.compile(r"[-\s]v?\d+(\.\d+){1,3}$")


def _strip_tail_ver(s):
    """文件名去掉尾版本再当标题用：关机setmac守卫-6.2.0 → 关机setmac守卫。

    版本号单独在条目里显示（v6.2.0），标题里再来一遍就成了"……-6.2.0（待安装） v6.2.0"。
    """
    s = str(s or "").strip()
    s = _MOD_TAIL_VER.sub("", s)
    return re.sub(r"[\s_\-·]+$", "", s).strip() or str(s or "")


def _norm_mod_name(s):
    """安装包文件名 / 模块标题 → 可比的名字：去后缀、去"-6.2.0"这类尾版本、去空格符号。"""
    s = str(s or "").strip()
    s = re.sub(r"\.(run|sh)$", "", s, flags=re.I)
    s = _MOD_TAIL_VER.sub("", s)
    return re.sub(r"[\s_\-·]+", "", s).lower()


def _module_title_index(include_pending=True):
    """"这个模块现在在哪、什么版本"：规范化标题/ID → MODULE_VER。

    已装的（patches.d）和待在待安装区的都算 —— 后者说明本体已经被用户移出去了，
    清单里那个安装包就是它的旧壳，不该再单独列一条。
    include_pending=False 时只看已装区：待安装区去重用这个参数，否则会绕回自己。
    """
    idx = {}
    try:
        for m in scan_patch_modules():
            ver = m.get("module_ver") or ""
            for key in (m.get("title"), m.get("id")):
                n = _norm_mod_name(key)
                if n:
                    idx[n] = ver
    except Exception:                     # noqa
        pass
    if include_pending:
        try:
            for it in pending_module_items():
                if it.get("kind") != "patchmod":
                    continue
                ver = it.get("version") or ""
                for key in (it.get("title"), it.get("name")):
                    n = _norm_mod_name(key)
                    if n:
                        idx.setdefault(n, ver)
        except Exception:                 # noqa
            pass
    return idx


def reconcile_installers():
    """把"已经装过、版本不比它旧"的安装包收进「已装」区。

    从旧版本升级上来时，清单里会留着上次装完没搬走的 .run；模块在位（或已被
    用户移进待安装区），于是清单里同时出现「🧩 安装包」和「📦 待安装」两个同名
    条目。这里在列清单前把这类安装包收进「已装」区；版本比模块新的包不动，
    那是更新包，要留给用户跑。
    """
    moved = []
    dirs = [d for d in (SCRIPTS_DIR, SHARE_SCRIPTS) if d and os.path.isdir(d)]
    idx = _module_title_index()
    if not dirs:
        return moved
    # 待安装区里还躺着的安装包：清单里这份不比它新就算重复，收进已装区存档；
    # 反过来（清单这份更新）由 _dedupe_pending 把待安装区那份收走。
    pend = {}
    for it in pending_module_items(store=False):
        if it.get("kind") != "module":
            continue
        pend.setdefault(_norm_mod_name(it.get("title") or it.get("name")),
                        it.get("version") or "")
    for d in dirs:
        for f in sorted(glob.glob(os.path.join(d, "*.run"))):
            nm = os.path.basename(f)
            if nm in BUILTIN_SCRIPT_NAMES:
                continue
            key = _norm_mod_name(nm)
            lv = s2pkg_ver(f)
            pv = pend.get(key)
            if pv is not None:
                if not (lv and pv and s2ver_cmp(lv, pv) > 0):
                    ok, _msg = park_installed(f)
                    if ok:
                        moved.append(nm)
                continue
            iv = idx.get(key)
            if iv is None:
                continue                  # 没装过这个模块
            if iv and lv and s2ver_cmp(lv, iv) > 0:
                continue                  # 更新的安装包：留着让用户跑
            ok, _msg = park_installed(f)
            if ok:
                moved.append(nm)
    return moved


def list_scripts():
    out = []
    seen = set()
    reconcile_installers()      # 老包遗留：装过的安装包先从清单里收走，免得两个同名
    for d in [SCRIPTS_DIR, SHARE_SCRIPTS]:
        if not d or not os.path.isdir(d):
            continue
        for pat in ("*.sh", "*.run"):   # .run = 单文件自解压安装包（模块热插拔入口）
            for f in sorted(glob.glob(os.path.join(d, pat))):
                nm = os.path.basename(f)
                if nm in seen:          # 同名以内置区优先，不重复列
                    continue
                seen.add(nm)
                item = {"name": nm, "path": f,
                        "builtin": nm in BUILTIN_SCRIPT_NAMES,
                        "ext": d != SCRIPTS_DIR,
                        "size": os.path.getsize(f),
                        "mtime": int(os.path.getmtime(f))}
                if item["ext"] and nm.endswith(".run"):
                    # 清单里这份 / 随包那份 / 已装那份的版本，据此标「⬆ 有新版」：
                    # 已装更旧、随包更新 —— 左键运行（或装回后再运行）就是升级。
                    # 已装那份被收进 MOD_INSTALLED，不在清单里，所以要单独读。
                    item["local_ver"] = s2pkg_ver(f)
                    item["pkg_ver"] = s2pkg_ver(os.path.join(PKG_MODULES, nm))
                    item["installed_ver"] = installed_module_ver(nm)
                    best = item["pkg_ver"] or item["local_ver"]
                    ref = item["installed_ver"] or item["local_ver"]
                    item["newer"] = bool(best) and s2ver_cmp(best, ref) > 0
                out.append(item)
    # 待安装区：被移除的卡片模块、被删的 .run 安装包、被删的补丁模块整体，
    # 统统按清单条目返回，等用户点一下装回来。放在最后，不改内置判定。
    out.extend(pending_card_items())
    for it in pending_module_items():
        if it["name"] in seen:      # 同名安装包已在清单里，优先那份
            continue
        seen.add(it["name"])
        out.append(it)
    return out


# ---------------- 各 op 实现 ----------------
def op_status(params):
    return True, collect_status()


def op_set_power_led(params):
    # 电源灯自 1.4.0 起由 s2hw-daemon 按 /sys/class/leds 的 power:* 标签驱动，统一用 set_led_override 控制。
    # 保留函数以便旧版前端/CLI 调用时得到明确提示（未注册进 OPS）。
    return False, "电源灯由 s2hw-daemon 接管；全灭/恢复请用「灯光覆盖」(set_led_override)"


def op_set_led_override(params):
    """手动覆盖：power=auto|off|restore；sata=heartbeat|orange|off|restore。
    off=强制全灭；heartbeat=盘休眠时单绿心跳（默认，亮 2 s、灭 2 s 缓慢明灭，
    只多两次写节点，不占 CPU / 内存）；
    orange=盘休眠时红绿两支灯同亮呈草黄（常量亮度，进出休眠各写两次节点，零开销）；
    restore=还原系统原生（守护写回出厂态后不再干预）。
    优先级最高（固件守护每节拍重读本配置）。
    开机闪 / 关机闪是系统级指示，由永久层负责，不在这个卡片里。"""
    updates = {}
    power = params.get("power")
    sata = params.get("sata")
    if power in ("auto", "off", "restore"):
        updates["POWER_LED"] = power
    if sata in ("auto", "breathe"):
        # auto / breathe 是历史档位名，语义等于「盘休眠时给提示」。新默认是 heartbeat，
        # 老前端 / 老配置送上来的一律落到 heartbeat（不再是「什么都不做」的 restore）。
        updates["SATA_LED"] = "heartbeat"
    elif sata in ("off", "orange", "restore", "heartbeat"):
        updates["SATA_LED"] = sata
    if not updates:
        return False, "参数应为 power=auto|off|restore，sata=heartbeat|orange|off|restore"
    write_kv(LED_OVERRIDE_CONF, updates,
             header="# S2硬件控制台 灯光手动覆盖（off=全灭；heartbeat=休眠绿心跳(默认,几乎零开销)；orange=休眠黄常亮(红绿同亮,零开销)；auto=自动；restore=还原原生）")
    msg = []
    if "POWER_LED" in updates:
        v = updates["POWER_LED"]
        power_txt = {
            "off": "全灭",
            "auto": "网络状态自动",
            "restore": "还原 fnOS 原生（守护不再干预这支灯）",
        }[v]
        msg.append("电源灯=%s（%s）" % (v, power_txt))
    if "SATA_LED" in updates:
        v = updates["SATA_LED"]
        if v == "off":
            state_txt = "强制全灭"
        elif v == "heartbeat":
            state_txt = "休眠绿心跳（盘休眠时绿灯亮 2 秒、灭 2 秒缓缓明灭；醒着照旧绿闪；几乎不占系统资源）"
        elif v == "orange":
            state_txt = "休眠黄常亮（盘休眠时红绿两支灯同亮呈草黄，常量亮度、零开销；醒着照旧绿闪）"
        elif v == "restore":
            state_txt = "系统原生（绿=ata 读写闪、红=灭；守护写一次后彻底放手）"
        else:
            state_txt = "有盘绿灯自动"
        msg.append("硬盘灯=%s（%s）" % (v, state_txt))
    return True, "已保存：" + "，".join(msg) + "（s2hw-daemon 每拍重读本文件，4 秒内生效）"


def op_set_fan(params):
    """三预置温控策略：quiet / performance / custom。

    ＊不写任何厂商驱动 conf，也不重启厂商 fan-control / fan-policy。

    守护每 4 秒按实际 pwm1 回读纠偏；CPU 到内核 passive trip（读 trip_point_*_temp）
    时守护自己给 100%，不去写 cooling_device，也不存在「让位」。

    params:
      tempProfile: quiet|performance|custom
      hdd: {t1,t2,t3,t4,d2,d3}  硬盘路 4 锚点温度(℃) + 中间两锚点转速(%)
      cpu: {t1,t2,t3,t4,d2,d3}  CPU 路同上
      D1=30% 起转、D4=100% 全速固定，不落盘。
    """
    profile = (params.get("tempProfile") or "custom").strip().lower()
    if profile not in ("quiet", "performance", "custom"):
        return False, "tempProfile 只能是 quiet / performance / custom"
    hdd = params.get("hdd") or {}
    cpu = params.get("cpu") or {}

    def _i(v, default):
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    # ---- 解析锚点，给默认值（与 fan-curve 卡「安静」预设、守护默认值三处一致）----
    h_t1 = _i(hdd.get("t1"), 42); h_t2 = _i(hdd.get("t2"), 48)
    h_t3 = _i(hdd.get("t3"), 52); h_t4 = _i(hdd.get("t4"), 55)
    h_d2 = _i(hdd.get("d2"), 30); h_d3 = _i(hdd.get("d3"), 70)
    c_t1 = _i(cpu.get("t1"), 60); c_t2 = _i(cpu.get("t2"), 65)
    c_t3 = _i(cpu.get("t3"), 72); c_t4 = _i(cpu.get("t4"), 80)
    c_d2 = _i(cpu.get("d2"), 30); c_d3 = _i(cpu.get("d3"), 70)

    # ---- 校验（与前端一致）----
    errs = []
    if h_t1 < 30: errs.append("硬盘 T1 不能低于 30℃")
    if h_t2 <= h_t1: errs.append("硬盘 T2 必须大于 T1")
    if h_t3 <= h_t2: errs.append("硬盘 T3 必须大于 T2")
    if h_t4 <= h_t3 or h_t4 > 55: errs.append("硬盘 T4 必须大于 T3 且 ≤ 55℃")
    if c_t1 < 40: errs.append("CPU T1 不能低于 40℃")
    if c_t2 <= c_t1: errs.append("CPU T2 必须大于 T1")
    if c_t3 <= c_t2: errs.append("CPU T3 必须大于 T2")
    if c_t4 <= c_t3 or c_t4 > 80: errs.append("CPU T4 必须大于 T3 且 ≤ 80℃")
    if not (30 <= h_d2 <= 100): errs.append("硬盘 T2 转速须在 30-100%")
    if h_d3 < h_d2 or h_d3 > 100: errs.append("硬盘 T3 转速必须 ≥ T2")
    if not (30 <= c_d2 <= 100): errs.append("CPU T2 转速须在 30-100%")
    if c_d3 < c_d2 or c_d3 > 100: errs.append("CPU T3 转速必须 ≥ T2")
    if errs:
        return False, "；".join(errs)

    if not fan_hwmon():
        return (False, "未找到 pwm-fan（/sys/class/hwmon 下没有 pwm1），"
                       "风扇曲线无处执行；请确认 DTB 的 pwm-fan 节点已生效")

    updates = {
        "POLICY": "curve", "MODE": "auto", "TEMP_PROFILE": profile, "FAN_UI_MODE": profile,
        "HDD_T1": h_t1, "HDD_T2": h_t2, "HDD_T3": h_t3, "HDD_T4": h_t4,
        "HDD_D2": h_d2, "HDD_D3": h_d3,
        "CPU_T1": c_t1, "CPU_T2": c_t2, "CPU_T3": c_t3, "CPU_T4": c_t4,
        "CPU_D2": c_d2, "CPU_D3": c_d3,
    }
    write_kv(FAN_CONF, {k: str(v) for k, v in updates.items()},
             header="# 风扇曲线锚点（控制台/卡片写入；s2hw-daemon 每拍读取）")

    profile_cn = {"quiet": "节能/安静", "performance": "性能", "custom": "自定义"}[profile]
    return True, ("风扇策略已切换为 %s，曲线写入 %s；s2hw-daemon 下一拍（≤4 秒）按新曲线调速"
                  % (profile_cn, FAN_CONF))


def read_glow_persist():
    """声光特效是否「固定」：缺省按 1 处理（已装的东西不替用户删）。"""
    v = str(read_kv(APP_GLOW_CONF).get("GLOW_PERSIST", "")).strip().lower()
    return 0 if v in ("0", "off", "false", "no") else 1


def op_set_glow_persist(params):
    """开关机声光特效的「固定」开关。只写标记，不碰已装的声光本体。

    1 = 卸载 / 停用本应用后照常生效：安装脚本与 s2-boot-glow / s2-shutdown-glow
        两个 unit、关机末段兜底静音钩子保留、保持 enabled；
    0 = 下次卸载本应用时一并撤除（disable 并删除脚本、unit 与钩子）。"""
    v = params.get("enable", 1)
    en = 1 if str(v).strip().lower() in ("1", "true", "on", "yes") else 0
    write_kv(APP_GLOW_CONF, {"GLOW_PERSIST": str(en)})
    if en:
        return True, ("已固定：卸载或停用本应用后，开关机声光特效照常生效"
                      "（s2-led-glow.sh、两个 glow unit 与关机兜底钩子保留，并保持 enabled）。")
    return True, ("已取消固定：停用或卸载本应用时，都会把开关机声光特效一并停掉并删除"
                  "（disable 并删除 s2-led-glow.sh、两个 glow unit、"
                  "/lib/systemd/system-shutdown/s2-beep-off.sh 与安装标记）；"
                  "下次启用应用时，会按应用脚本区那份自动装回来。")


def op_set_beep(params):
    """蜂鸣器设置：beep_ms 管时长；BEEP_PROMPT 是开机 / 关机两声进程提示音的
    总开关（用户口径：要关就一起关，不存在一个开一个关）。报警类蜂鸣不读这个键。"""
    ms = max(BEEP_MS_MIN, min(BEEP_MS_MAX, int(params.get("ms", 280))))
    conf = load_app_conf(APP_BEEP_CONF)
    conf["beep_ms"] = ms

    cur = conf.get("BEEP_PROMPT", None)
    if cur is None:                       # 兼容 1.4.4 的两个旧键
        cur = conf.get("BEEP_BOOT", 1)
    v = params.get("enable", None)
    en = int(cur) if v is None else (1 if str(v).strip().lower() in ("1", "true", "on", "yes") else 0)
    conf["BEEP_PROMPT"] = en
    for k in ("BEEP_BOOT", "BEEP_SHUTDOWN", "boot_beep"):
        conf.pop(k, None)
    save_app_conf(APP_BEEP_CONF, conf)
    return True, ("已保存：提示音 %s（开机、关机各一声），时长 %d ms。"
                  "注意：本应用只写开关与试听，开关机实际发声要靠内置脚本 20-开关机声光特效.sh，"
                  "没装它时这两声不会响。" % ("开" if en else "关", ms))


def op_beep_test(params):
    ms = params.get("ms")
    if ms is None:
        ms = load_app_conf(APP_BEEP_CONF).get("beep_ms", 280)
    ok, msg = beep(ms)
    return ok, msg


def op_service(params):
    name = params.get("name", "")
    action = params.get("action", "restart")
    if name not in HW_SERVICES:
        return False, "不允许操作服务：%s" % name
    rc, out = sh("systemctl %s %s 2>&1 | head -5" % (action, name), timeout=40)
    return rc == 0, out.strip() or ("%s %s 完成" % (action, name))


def op_logs(params):
    name = params.get("name", "app")
    paths = {
        "fan": "/var/log/s2hw-daemon.log",      # 灯 + 风扇守护的同一份日志
        "led": "/var/log/s2hw-daemon.log",
        "app": os.path.join(VAR_DIR, "server.log"),
    }
    p = paths.get(name, "")
    if not p or not os.path.exists(p):
        return True, {"lines": ["(暂无日志) %s" % (p or name)]}
    with open(p, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.read().splitlines()[-int(params.get("n", 120)):]
    return True, {"lines": lines}


# ---------------- 原生默认 / 交还 / 一键推荐 / 全部恢复 ----------------
# 「原生」= DTB 出厂口径，本应用一个字节都不写：
#   电源灯 绿=default-on 常亮、红=灭；盘位灯 绿=ataN（读写才闪）、红=灭；
#   温控 交回内核 thermal（thermal_zone/mode=enabled）或 fnOS 原生风扇服务；
#   蜂鸣器不响；定时开关机不设。
NATIVE_LED = {"POWER_LED": "restore", "SATA_LED": "restore"}
# 新装默认：电源灯交还原生，盘位灯走「休眠绿心跳」（亮 2 s、灭 2 s，几乎零开销）。
# 与 NATIVE_LED 分开两支：NATIVE_LED 仍用于「全部恢复系统」= 真的什么都不干预。
DEFAULT_LED = {"POWER_LED": "restore", "SATA_LED": "heartbeat"}
NATIVE_FAN = {"MODE": "native", "POLICY": "native", "TEMP_PROFILE": "native",
              "FAN_UI_MODE": "native"}
NATIVE_BEEP = {"BEEP_PROMPT": 0, "beep_ms": 280}
NATIVE_SCHED = {"ENABLED": "0"}
INIT_MARK = os.path.join(APP_CONF_DIR, ".native-defaults")
RUN_STALE = ("/run/led-boot", "/run/led-shutdown", "/run/led-standby",
             "/run/led-boot.done", "/run/s2-glow-pwm.pid", "/run/led-indicator.pid")


def ensure_native_defaults():
    """首次启用 / 新装时，把**还不存在**的配置文件补成系统原生默认。

    已有文件一个字节都不改：升级、覆盖安装、用户改过的设置全靠这一条保住。
    幂等，可反复调用。
    """
    created = []
    if not os.path.exists(LED_OVERRIDE_CONF):
        write_kv(LED_OVERRIDE_CONF, DEFAULT_LED,
                 header="# 灯光覆盖（新装默认：电源灯 restore 交还原生；盘位灯 heartbeat = 休眠绿心跳，亮 2 s 灭 2 s 缓慢明灭，几乎不占系统资源）")
        created.append(LED_OVERRIDE_CONF)
    if not os.path.exists(FAN_CONF):
        write_kv(FAN_CONF, NATIVE_FAN,
                 header="# 风扇策略（新装默认 native = 交回系统；曲线锚点由界面/卡片写入）")
        created.append(FAN_CONF)
    if not os.path.exists(APP_BEEP_CONF):
        save_app_conf(APP_BEEP_CONF, dict(NATIVE_BEEP))
        created.append(APP_BEEP_CONF)
    if not os.path.exists(APP_SCHED_CONF):
        write_kv(APP_SCHED_CONF, NATIVE_SCHED, header="# 定时开关机（新装默认 关）")
        created.append(APP_SCHED_CONF)
    # 等价归一：老配置里 SATA_LED=auto / breathe 是历史默认值，语义是「盘休眠时给个提示」，
    # 统一落到新默认 heartbeat（休眠绿心跳）。只动这一个等价键，其它键一个字节不改。
    try:
        led = read_kv(LED_OVERRIDE_CONF)
        if _s(led.get("SATA_LED")) in ("auto", "breathe"):
            write_kv(LED_OVERRIDE_CONF, {"SATA_LED": "heartbeat"})
            created.append("SATA_LED:auto→heartbeat")
    except OSError:
        pass
    try:
        if created:
            with open(INIT_MARK, "w", encoding="utf-8") as f:
                f.write("首次写入原生默认：%s\n" % " ".join(created))
    except OSError:
        pass
    return created


def _s(v):
    return "" if v is None else str(v).strip().lower()


def native_flags():
    """每项配置此刻是否等于「系统原生默认」，供界面把被改过的项标橙。"""
    led = read_kv(LED_OVERRIDE_CONF)
    fan = read_fan_conf()
    beepc = load_app_conf(APP_BEEP_CONF)
    sched = read_kv(APP_SCHED_CONF)
    return {
        "power_led": _s(led.get("POWER_LED") or "restore") == "restore",
        # 盘位灯：heartbeat（新默认，休眠绿心跳）与 restore / 旧值 auto / breathe 都算「没额外折腾」
        "sata_led": _s(led.get("SATA_LED") or "heartbeat") in (
            "heartbeat", "restore", "auto", "breathe"),
        "fan": _s(fan.get("MODE") or "native") == "native",
        "beep": _s(beepc.get("BEEP_PROMPT", 0)) in ("0", "false", "off", ""),
        "power_schedule": _s(sched.get("ENABLED", "0")) in ("0", ""),
    }


def _thermal_zone():
    """带 governor 的 thermal_zone：优先 cpu / soc（pwm-fan 绑在它上面）。"""
    cands = []
    for z in sorted(glob.glob(THERMAL_GLOB)):
        if not os.path.exists(os.path.join(z, "mode")):
            continue
        typ = (sysfs_read(os.path.join(z, "type"), "") or "").lower()
        cands.append((0 if ("cpu" in typ or "soc" in typ) else 1, z))
    return sorted(cands)[0][1] if cands else ""


def handback_all(why="应用停用"):
    """不依赖 s2hw-daemon 的兜底交还（守护没装 / 已被删 / 已经挂掉时也成立）。

    风扇：有 pwm-fan 冷却链路 → thermal_zone/mode=enabled；没有 → pwm1_enable=1 + pwm1=255。
    灯：电源绿=default-on、红=灭；盘位绿=ataN（不支持退 disk-activity、再退常亮）、红=灭；
        蜂鸣器 trigger=none + brightness=0。
    另清 /run 指示标记、RTC 闹钟、撤掉定时开关机。幂等，可重复调用。
    """
    done = []
    # 1) 风扇
    hw = fan_hwmon()
    if hw:
        if fan_cooling_cdev():
            z = _thermal_zone()
            if z and sysfs_write(os.path.join(z, "mode"), "enabled"):
                done.append("风扇=内核 thermal 接管(%s)" % os.path.basename(z))
            else:
                done.append("风扇=冷却链路在但 mode 写不进")
        else:
            sysfs_write(os.path.join(hw, "pwm1_enable"), 1)
            sysfs_write(os.path.join(hw, "pwm1"), 255)
            done.append("风扇=无冷却链路，pwm1=255 满速防过热")
    else:
        done.append("风扇=本机无 pwm-fan")

    # 2) 电源灯：绿 default-on 常亮、红灭
    pl = power_leds()
    if pl.get("green"):
        base = os.path.join(LED_DIR, pl["green"])
        sysfs_write(os.path.join(base, "trigger"), "default-on")
        if sysfs_read(os.path.join(base, "trigger"), "").find("[default-on]") < 0:
            sysfs_write(os.path.join(base, "trigger"), "none")
            sysfs_write(os.path.join(base, "brightness"), "1")
        done.append("电源灯绿=常亮")
    if pl.get("red"):
        base = os.path.join(LED_DIR, pl["red"])
        sysfs_write(os.path.join(base, "trigger"), "none")
        sysfs_write(os.path.join(base, "brightness"), "0")
        done.append("电源灯红=灭")

    # 3) 盘位灯：绿 ataN、红灭
    for slot, m in sorted(sata_led_map().items()):
        g, r = m.get("green"), m.get("red")
        if g:
            base = os.path.join(LED_DIR, g)
            trig = "ata%s" % slot
            sysfs_write(os.path.join(base, "trigger"), trig)
            cand = sysfs_read(os.path.join(base, "trigger"), "")
            if ("[%s]" % trig) not in cand:
                sysfs_write(os.path.join(base, "trigger"), "disk-activity")
                if "[disk-activity]" not in sysfs_read(os.path.join(base, "trigger"), ""):
                    sysfs_write(os.path.join(base, "trigger"), "none")
                    sysfs_write(os.path.join(base, "brightness"), "1")
        if r:
            base = os.path.join(LED_DIR, r)
            sysfs_write(os.path.join(base, "trigger"), "none")
            sysfs_write(os.path.join(base, "brightness"), "0")
    done.append("盘位灯=ata 原生")

    # 4) 蜂鸣器归零（beep_test 被打断时它可能停在 1 一直响）
    bz = buzzer_led()
    if bz:
        base = os.path.join(LED_DIR, bz)
        sysfs_write(os.path.join(base, "trigger"), "none")
        sysfs_write(os.path.join(base, "brightness"), "0")
        done.append("蜂鸣器=0")

    # 5) /run 指示标记与残留 pid
    freed = []
    for p in RUN_STALE:
        if os.path.exists(p):
            try:
                os.remove(p)
                freed.append(os.path.basename(p))
            except OSError:
                pass
    if freed:
        done.append("清理标记=%s" % " ".join(freed))

    # 6) RTC 闹钟 + 定时开关机
    if os.path.exists("/sys/class/rtc/rtc0/wakealarm"):
        sysfs_write("/sys/class/rtc/rtc0/wakealarm", "0")
        done.append("RTC 闹钟=清")
    if os.path.exists("/usr/local/sbin/s2-power-schedule.sh"):
        sh("/usr/local/sbin/s2-power-schedule.sh clear 2>&1", timeout=20)
        done.append("定时开关机=撤")
    return True, "交还系统完成（%s）：%s" % (why, "；".join(done))


def op_handback(params):
    """显式交还：停用 / 卸载前调用（幂等）。卸载脚本里还有一份纯 shell 的等价兜底。"""
    return handback_all(params.get("why") or "手动交还")


def op_recommend(params):
    """一键推荐：安静曲线 + 电源灯随网络 + 盘位灯「休眠绿心跳」+ 提示音关。

    盘位选心跳：本机没有 led-set，原生 ataN 只在读写时才闪、空闲全黑，多盘机器分不清
    哪块在睡；绿心跳让睡下的盘一眼可见。与老推荐的「橙色」同为视觉提示，但心跳是守护
    在巡检拍里亮 2 s、灭 2 s 的缓慢明灭（不占内存、CPU 开销可忽略），故选它作推荐值。
    推荐值 = 本机实测能用的组合，不覆盖定时开关机（那是用户自己的时间表）。
    """
    ok, msg = op_set_fan({"tempProfile": "quiet"})
    if not ok:
        return False, "推荐失败：%s" % msg
    write_kv(LED_OVERRIDE_CONF, {"POWER_LED": "auto", "SATA_LED": "heartbeat"},
             header="# 灯光覆盖（推荐值：电源随网络、盘位休眠绿心跳）")
    conf = load_app_conf(APP_BEEP_CONF)
    conf["BEEP_PROMPT"] = 0
    conf.setdefault("beep_ms", 280)
    save_app_conf(APP_BEEP_CONF, conf)
    return True, ("已应用推荐：风扇=安静曲线（42/48/52/55 · 60/65/72/80）；"
                  "电源灯=随网络；硬盘灯=休眠时绿灯亮 2 秒、灭 2 秒缓缓明灭，几乎不占系统资源；"
                  "开关机提示音=关。定时开关机未动。全部回原生的入口是「全部恢复系统」。")


def op_restore_all(params):
    """全部恢复系统：配置回原生默认 + 立即把硬件交还（风扇/灯/蜂鸣器/标记/RTC）。

    与「一键推荐」的分界：这里是**原生**（灯原色、温控交回系统、提示音关、定时关），
    推荐是**能用的组合**（安静曲线 + 盘位休眠橙）。"""

    write_kv(LED_OVERRIDE_CONF, NATIVE_LED,
             header="# 灯光覆盖（restore = 交还 DTB 原生）")
    write_kv(FAN_CONF, NATIVE_FAN,
             header="# 风扇策略（native = 交回系统）")
    conf = load_app_conf(APP_BEEP_CONF)
    conf["BEEP_PROMPT"] = 0
    conf.setdefault("beep_ms", 280)
    save_app_conf(APP_BEEP_CONF, conf)
    write_kv(APP_SCHED_CONF, NATIVE_SCHED, header="# 定时开关机（关）")
    ok, msg = handback_all("全部恢复系统")
    return ok, "配置已回原生默认；" + msg


def op_set_port(params):
    """改应用自身端口：写 settings.conf 再由 server 触发重启"""
    port = int(params.get("port", 0))
    if port < 1 or port > 65535:
        return False, "端口非法"
    etc = os.environ.get("S2_ETC_DIR", "/var/apps/s2hwctl/etc")
    settings = os.path.join(etc, "settings.conf")
    write_kv(settings, {"PORT": port})
    return True, "端口已写入 %d，正在重启应用…" % port


# ---------------- 补丁模块（可插拔，运行时发现） ----------------
# 模块来源两处：
#   1) BUILTIN_PATCHES —— 随应用内置的默认模块（fpk 部署路径）。
#   2) PATCH_DIR 扫描 —— 由「单文件 .run」通过 SSH 拖入安装的模块。
#      每个模块一个子目录：/etc/s2hwctl/patches.d/<id>/module.conf（KEY=VALUE）+ 脚本文件。
#      目录注册与内置同 id 时，目录优先（覆盖内置）。
#
# module.conf 字段：
#   ID       唯一标识
#   TITLE    卡片标题
#   CODE     卡片徽标字母
#   DESC     说明文字（可含中文/逗号）
#   SCRIPT   负责 apply/remove/status 的脚本（相对本模块目录或绝对路径）
#   CONF     判定「已启用」的标志文件（存在=已启用）
#   SERVICES 随补丁启停的服务名（逗号分隔）
#   ENABLE   「启用」按钮执行的脚本子命令序列（逗号分隔，可多步）
#   DISABLE  「停用」按钮执行的脚本子命令序列
PATCH_DIR = os.environ.get("S2_PATCH_DIR", "/etc/s2hwctl/patches.d")

# 补丁模块接口规范框架版本（模块 module.conf 的 REQUIRES 与该值比较，见《补丁插件接口规范.md》）
FRAMEWORK_VER = "1.0.0"

# 内置补丁列表（当前为空）。所有补丁一律以「单文件 .run 插件」方式安装：
#   python _tool/make_module_run.py modules/<id> -o <id>-patch.run
# 拖入脚本修复窗口（或 SSH 里 ./<id>-patch.run）执行后写入 /etc/s2hwctl/patches.d/<id>/。
BUILTIN_PATCHES = []

# 最近一次扫描发现的问题（坏 module.conf / 版本不兼容等），随 collect_status 暴露
PATCH_SCAN_WARNINGS = []


def _ver_tuple(v):
    parts = str(v).strip().split(".")
    nums = []
    for p in parts[:3]:
        try:
            nums.append(int(p))
        except ValueError:
            nums.append(0)
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _ver_satisfies(need, have):
    """need 是否 <= have（语义版本，最多 3 段）"""
    return _ver_tuple(need) <= _ver_tuple(have)


def validate_patch_module(mid, kv, base):
    """校验一个补丁模块定义，返回错误列表（空=合法）。

    mid : 目录名（必须与 module.conf 的 ID 一致）
    kv  : module.conf 解析出的键值（由 read_kv 产出）
    base: module.conf 所在目录（用于解析相对路径并做越界检查）
    """
    errs = []
    ident = kv.get("ID", "").strip()
    if not ident or not re.match(r"^[a-z0-9][a-z0-9_-]{0,63}$", ident):
        errs.append("ID 缺失或非法（须 ^[a-z0-9][a-z0-9_-]{0,63}$）")
    elif ident != mid:
        errs.append("ID=%s 与目录名 %s 不一致" % (ident, mid))
    if not kv.get("TITLE", "").strip():
        errs.append("TITLE 缺失")
    code = kv.get("CODE", "PCH").strip()
    if code and not re.match(r"^[A-Z0-9]{1,8}$", code):
        errs.append("CODE 非法（须 ^[A-Z0-9]{1,8}$，默认 PCH）")
    script = kv.get("SCRIPT", "").strip()
    if script and not os.path.isabs(script):
        full = os.path.normpath(os.path.join(base, script))
        if not full.startswith(os.path.normpath(base)):
            errs.append("SCRIPT 越出模块目录: %s" % script)
    for field in ("MODULE_VER", "REQUIRES"):
        v = kv.get(field, "").strip()
        if v and not re.match(r"^\d+(\.\d+){0,2}$", v):
            errs.append("%s 非法（应为语义版本如 1.0.0）: %s" % (field, v))
    for field in ("ENABLE", "DISABLE", "SERVICES"):
        for item in kv.get(field, "").split(","):
            s = item.strip()
            if s and re.search(r"\s", s):
                errs.append("%s 含空格项: %s" % (field, s))
    return errs


def scan_patch_modules():
    """扫描内置 + 注册目录，返回全部合法补丁模块。
    坏 module.conf / 版本不兼容的模块被跳过并计入 PATCH_SCAN_WARNINGS（随 collect_status 暴露）。
    """
    global PATCH_SCAN_WARNINGS
    PATCH_SCAN_WARNINGS = []
    out = {}
    for m in BUILTIN_PATCHES:
        out[m["id"]] = dict(m)
    if os.path.isdir(PATCH_DIR):
        for d in sorted(os.listdir(PATCH_DIR)):
            base = os.path.join(PATCH_DIR, d)
            if not os.path.isdir(base):
                continue
            cf = os.path.join(base, "module.conf")
            if not os.path.isfile(cf):
                PATCH_SCAN_WARNINGS.append("%s: 缺少 module.conf" % d)
                continue
            kv = read_kv(cf)
            errs = validate_patch_module(d, kv, base)
            if errs:
                PATCH_SCAN_WARNINGS.append("%s: 校验失败 -> %s" % (d, "; ".join(errs)))
                continue
            req = kv.get("REQUIRES", "0").strip() or "0"
            if not _ver_satisfies(req, FRAMEWORK_VER):
                PATCH_SCAN_WARNINGS.append(
                    "%s: 需要框架 v%s，当前 v%s，已跳过" % (d, req, FRAMEWORK_VER))
                continue
            script = kv.get("SCRIPT", "").strip()
            if script and not os.path.isabs(script):
                script = os.path.join(base, script)
            conf = kv.get("CONF", "").strip()
            if conf and not os.path.isabs(conf):
                conf = os.path.join(base, conf)
            out[d] = {
                "id": d,
                "title": kv.get("TITLE", d),
                "code": kv.get("CODE", "PCH"),
                "desc": kv.get("DESC", ""),
                "script": script,
                "conf": conf,
                "services": [s.strip() for s in kv.get("SERVICES", "").split(",") if s.strip()],
                "enable": [s.strip() for s in kv.get("ENABLE", "").split(",") if s.strip()],
                "disable": [s.strip() for s in kv.get("DISABLE", "").split(",") if s.strip()],
                "module_ver": kv.get("MODULE_VER", ""),
                "requires": kv.get("REQUIRES", "0"),
            }
    return list(out.values())


def patch_view(m):
    """把一个补丁模块折叠成前端可渲染的字典"""
    svc = {}
    for s in m.get("services", []):
        svc[s] = service_active(s)
    # "已启用"的判据：配置文件存在，或它声明的服务确实在跑。
    # 有些模块的启用并不落配置文件——USB 兼容就是把现场 vid:pid 固化到
    # /etc/modprobe.d/s2-uas-static.conf，没插 U 盘时没有可固化的内容，文件
    # 自然不存在；只看 conf 会把它误判成"未启用/安装失败"。
    enabled = bool(m["conf"]) and os.path.exists(m["conf"])
    if not enabled and svc:
        enabled = any(v in ("active", "done") for v in svc.values())
    status = {"deployed": False, "text": ""}
    if m["script"] and os.path.exists(m["script"]):
        rc, out = sh("%s status 2>/dev/null" % m["script"], timeout=15)
        rc2, out2 = sh("%s status-static 2>/dev/null" % m["script"], timeout=15)
        status = {
            "deployed": True,
            "text": ((out or "").strip() + "\n" + (out2 or "").strip()).strip()[:300],
        }
    return {
        "id": m["id"],
        "title": m["title"],
        "code": m["code"],
        "desc": m["desc"],
        "enabled": enabled,
        "services": svc,
        "status": status,
    }


def op_patch(params):
    """补丁模块操作：启用/停用/查看状态。
    params: {id, action}  action ∈ apply(启用) | remove(停用) | status(查看)
    启用/停用按模块声明的 enable/disable 子命令序列逐条执行（如先动态回退、再静态固化）。
    """
    mid = params.get("id", "")
    action = params.get("action", "status")
    m = next((x for x in scan_patch_modules() if x["id"] == mid), None)
    if not m:
        return False, "未知补丁模块：%s" % mid
    if action == "remove_module":
        return _remove_module(mid, m)
    if not m["script"]:
        # 无脚本的纯声明型模块：仅能看状态
        if action == "status":
            return True, patch_view(m)
        return False, "该补丁模块未绑定可执行脚本"
    if action == "status":
        rc, out = sh("%s status 2>&1" % m["script"], timeout=15)
        return rc == 0, out.strip() or ("%s 状态读取完成" % m["title"])
    seq = m.get("enable") if action == "apply" else (m.get("disable") if action == "remove" else None)
    if seq is None:
        return False, "未知动作：%s" % action
    if not seq:
        return False, "该补丁模块未声明 %s 动作序列" % ("启用" if action == "apply" else "停用")
    msgs = []
    for a in seq:
        rc, out = sh("%s %s 2>&1" % (m["script"], a), timeout=30)
        msgs.append(out.strip() or ("%s %s 完成" % (m["title"], a)))
        if rc != 0:
            return False, "；".join(msgs) or "%s 失败（退出码 %s）" % (a, rc)
    return True, "；".join(msgs) or "完成"


def _remove_module(mid, m):
    """卸载一个补丁模块：把系统还原到安装前状态，模块本体整体移进待安装区。

    顺序：
      1) 执行 DISABLE 序列，还原补丁对系统的改动
         （如清 quirks、删 modprobe 静态固化、恢复 ALPM link_power_management_policy 等）
      2) 停 SERVICES、删除随模块安装到系统的 *.service / *.rules
      3) daemon-reload + udevadm reload，模块目录整体搬进待安装区
         （不 rmtree：和清单里删 .run 同一套口径，右键「装回」能原样回来，
          「丢弃」才真删。搬走以后模块目录已不在 patches.d，效果等同卸载，
          DISABLE 序列也已经把系统改动还原了。）
    """
    msgs = []
    mod_dir = os.path.join(PATCH_DIR, mid)
    script = m.get("script", "")
    # 1) 还原系统效果（DISABLE 序列幂等）
    for a in (m.get("disable") or []):
        if not script:
            break
        rc, out = sh("%s %s 2>&1" % (script, a), timeout=30)
        msgs.append(out.strip() or ("还原 %s 完成" % a))
        if rc != 0:
            return False, "还原失败，已中止：%s" % "；".join(msgs)
    # 2) 停服务、删随模块安装到系统的 service / rules
    for s in (m.get("services") or []):
        sh("systemctl disable --now %s 2>/dev/null" % s, timeout=20)
        msgs.append("服务已停用: %s" % s)
    import glob
    for pat, sys_dir in (("*.service", "/etc/systemd/system"),
                         ("*.rules", "/etc/udev/rules.d")):
        for f in glob.glob(os.path.join(mod_dir, pat)):
            tgt = os.path.join(sys_dir, os.path.basename(f))
            if os.path.exists(tgt):
                try:
                    os.remove(tgt)
                    msgs.append("已删除: %s" % tgt)
                except OSError as e:
                    msgs.append("删除失败: %s (%s)" % (tgt, e))
    sh("systemctl daemon-reload 2>/dev/null")
    sh("udevadm control --reload-rules 2>/dev/null")
    # 3) 模块目录整体移入待安装区（不删文件）
    if os.path.isdir(mod_dir):
        okp, pmsg = park_pending(mod_dir)
        msgs.append(pmsg if okp else ("移入待安装区失败：%s" % pmsg))
        if not okp:
            return False, "；".join(msgs)
    return True, "；".join(msgs) or "模块已卸载"


OPS = {
    "status": op_status,
    "set_led_override": op_set_led_override,
    "set_fan": op_set_fan,
    "set_beep": op_set_beep,
    "beep_test": op_beep_test,
    "set_power_schedule": op_set_power_schedule,
    "service": op_service,
    "logs": op_logs,
    "set_port": op_set_port,
    "patch": op_patch,
    "handback": op_handback,        # 停用 / 卸载前：把风扇、灯、蜂鸣器、标记全交还
    "set_glow_persist": op_set_glow_persist,  # 蜂鸣器卡片「固定声光特效」
    "recommend": op_recommend,      # 总览「一键推荐」
    "restore_all": op_restore_all,  # 总览「全部恢复系统」
}


def dispatch(op, params):
    fn = OPS.get(op)
    if not fn:
        return False, "未知操作：%s" % op
    try:
        ok, data = fn(params or {})
        return ok, data
    except Exception as e:  # noqa
        return False, "执行异常：%s" % e
