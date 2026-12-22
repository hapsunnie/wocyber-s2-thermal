#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S2 硬件控制台 —— HTTP 服务（仅用 Python 标准库）

路由
----
GET  /                     静态页面
GET  /api/state            综合状态
POST /api/hw               {op, params}  硬件操作（root 直控 / agent 代理）
POST /api/script/save      {name, content}
POST /api/script/analyze   {name}         未知脚本跑之前先看风险（自家 #S2PKG 包免扫）
POST /api/script/start     {name}          以 pty 方式启动脚本（支持交互）
GET  /api/script/poll?job= 拉取 pty 增量输出
POST /api/script/write     {job, data}     往脚本 stdin 注入输入
POST /api/script/kill      {job}           强制结束脚本
GET  /api/log?name=        日志尾部
POST /api/restart          {port} 改端口并自重启
"""

import fcntl
import glob
import hashlib
import hmac
import json
import os
import pty
import pwd as _pwd
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hwctl  # noqa: E402
import s2gate  # noqa: E402  脚本窗口准入/留痕层（脚本网关-1.0.0）
import s2update  # noqa: E402  在线更新（s2update-1.0.0）

HERE = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(HERE, "public")
PORT = int(os.environ.get("PORT", "18899"))
# [port-truth] 本进程就是按这个端口起的，把它导出给同进程的更新模块（s2update /
# s2update_apply）：重启后探活、fpk 升级写 install.env 都必须用这个真实端口，
# 而不是去 settings.conf 猜——猜错会「探不到自己」→ 误判失败并回滚，
# 或把 18899 写回去把用户自定义端口复位。
os.environ["S2_APP_PORT"] = str(PORT)
AGENT = os.environ.get("S2_AGENT_URL", "http://127.0.0.1:8899")
VAR_DIR = os.environ.get("S2_VAR_DIR", "/var/apps/s2hwctl/var")
ETC_DIR = os.environ.get("S2_ETC_DIR", "/var/apps/s2hwctl/etc")
SETTINGS_FILE = os.path.join(ETC_DIR, "settings.conf")
# 不再有"窗口口令"这种东西：脚本窗口的准入完全由「系统账号密码」换来的
# 窗口权限状态（none/user/root）决定，见下面 _priv_get / _auth_input。
SCRIPTS_DIR = os.path.join(VAR_DIR, "scripts")

# 内置脚本白名单：只有这几个是"随应用发的一键脚本"，不可删、显示为内置。
# 判定"是否内置"只能看名单，不能看目录 —— 因为上传落点一旦回退到 SCRIPTS_DIR，
# 目录判定会把所有外来脚本误判成内置，结果就是"能上传、删不掉"。
# 单一真源：名单只在 hwctl 里维护一份。这里原本抄了一份，
# 结果加了 20-开关机声光特效.sh 只改了 hwctl，server.py 这份还是旧的三项：
# 脚本列表显示"内置"，执行 / 网关 / 删除三处却按外来脚本处理，照样弹危险确认。
BUILTIN_SCRIPT_NAMES = hwctl.BUILTIN_SCRIPT_NAMES

# 用户脚本落点：直接复用 hwctl 的解析结果，不在这一层另写一份 ——
# 两处各写一份是上一版的坑：server.py 算对了、hwctl.list_scripts() 还是空，
# 于是文件被搬去外置区、列表里却一个都不显示。
SHARE_SCRIPTS = hwctl.share_scripts_dir()


def script_target_dir():
    return SHARE_SCRIPTS if SHARE_SCRIPTS else SCRIPTS_DIR


def _is_builtin_script(path):
    return os.path.basename(path) in BUILTIN_SCRIPT_NAMES



_S2PKG_VER_RE = re.compile(r"#S2PKG:.*ver=([0-9][0-9A-Za-z.]*)")


def s2pkg_ver(path):
    """读模块包声明头里的版本（前 5 行那行 #S2PKG:... ver=x.y.z）。

    与 cmd/install_callback 里的 s2mod_ver() 同口径：取不到返回空字符串。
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


def _move_file(src, dst):
    try:
        os.replace(src, dst)
        return True
    except Exception:
        try:
            shutil.copy2(src, dst)
            os.remove(src)
            return True
        except Exception:
            return False


def s2pkg_ver_bytes(raw):
    """从上传的原始字节里取声明头版本（还没落盘就要判版本，只能读内存）。"""
    try:
        head = raw[:4096].decode("utf-8", "replace")
    except Exception:
        return ""
    m = _S2PKG_VER_RE.search("\n".join(head.splitlines()[:5]))
    return m.group(1) if m else ""


def _mod_existing(name):
    """同名模块现在处在哪一态、版本多少。三态互斥，取版本最高的那份作对照。

    返回 {"where": 已装/清单/待安装, "ver": "x.y.z"} 或 None。
    """
    cands = ((hwctl.MOD_INSTALLED, "已装"),
             (hwctl.MOD_PENDING, "待安装"),
             (SHARE_SCRIPTS, "清单"),
             (SCRIPTS_DIR, "清单"))
    best = None
    for d, label in cands:
        if not d:
            continue
        p = os.path.join(d, name)
        if not os.path.exists(p):
            continue
        v = s2pkg_ver(p)
        if best is None or s2ver_cmp(v, best["ver"]) > 0:
            best = {"where": label, "ver": v, "path": p}
    return best


def _migrate_ext_scripts():
    """把误落在内置区的外来脚本搬回外置目录。幂等，失败不阻断启动。"""
    if not SHARE_SCRIPTS or os.path.abspath(SHARE_SCRIPTS) == os.path.abspath(SCRIPTS_DIR):
        return 0
    moved = 0
    # 目录不存在时由我们自己建：属主必须给降权用户，否则全局 700 + root 属主
    # 会让 s2hwctl 连目录都进不去，脚本执行直接 Permission denied(126)。
    # 已存在（fnOS 建的 s2hwctl:s2hwctl 700）就一律不动它 —— 那是它的 ACL 领地。
    need_own = not os.path.isdir(SHARE_SCRIPTS)
    try:
        os.makedirs(SHARE_SCRIPTS, mode=0o755, exist_ok=True)
    except Exception:
        return 0
    # 目录可能由安装器（root）先建好，也可能本就是 fnOS 给的 s2hwctl 700。
    # 判据只看属主：不是降权用户就移交 + 给 750；已经是它就原样不动，
    # 免得把 fnOS 的 ACL 领地改成全局可读。
    try:
        _ids = s2gate.drop_ids()
        if _ids and (need_own or os.stat(SHARE_SCRIPTS).st_uid != _ids[0]):
            os.chown(SHARE_SCRIPTS, _ids[0], _ids[1])
            os.chmod(SHARE_SCRIPTS, 0o750)
    except Exception:
        pass
    for pat in ("*.sh", "*.run"):
        for f in glob.glob(os.path.join(SCRIPTS_DIR, pat)):
            if _is_builtin_script(f):
                continue
            dst = os.path.join(SHARE_SCRIPTS, os.path.basename(f))
            # 同名已在共享区：先比声明头版本，绝不盲目覆盖 —— os.replace 本身会盖掉
            # 同名，那就是"拿私有区残留的老模块顶掉共享区的新版本"。
            if os.path.isfile(dst) and s2ver_cmp(s2pkg_ver(f), s2pkg_ver(dst)) <= 0:
                # 不比共享区新（同版 / 更旧 / 两边都读不到版本）：删掉这份残留。
                # 留着不管更糟 —— list_scripts 先扫 SCRIPTS_DIR，会让旧版本在清单里
                # 顶替共享区那个新版本，变成"看得见却永远升不上去"。
                try:
                    os.remove(f)
                    moved += 1
                except Exception:
                    pass
                continue
            if _move_file(f, dst):
                moved += 1
    return moved


try:
    _moved = _migrate_ext_scripts()
except Exception:
    _moved = 0


# ---------------- 外来卡片（由 .run 安装的卡片模块） ----------------
# 卡片只做"呈现 + 把策略递到执行层"，不碰硬件；执行层文件由驱动包负责。
CARDS_DIR = os.environ.get("S2_CARDS_DIR", "/usr/local/share/s2-cards")
CARDS_STATE = os.environ.get("S2_CARDS_STATE", "/var/lib/s2-cards/active.json")
CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,40}$")
CARD_FILE_OK = (".js", ".css", ".html", ".png", ".svg", ".json")

# 卡片待安装区：单一真源在 hwctl（脚本清单要和这里读同一份目录）。
# 「移除这张卡」把卡片目录整体搬过去，卡片位真空出来；清单里随即多出一条
# 「待安装」条目，点一下就原样装回来。搬不动时退回"只记账隐藏"，不假装成功。
CARDS_PENDING = hwctl.CARDS_PENDING

# 内置卡片登记表：只登记"子类归属"，用于同子类出现多张卡时装配容器。
# span >= 6 的大卡走标签切换，span < 6 的小卡走下拉选择（也可由 card.json 显式声明）。
# 风扇不再登记内置位：该子类完全由卡片模块构成（随包带一张 fan-curve，也可另装同类卡；
# 用户把卡片全删完时 /api/cards 里就没有 fan 组了，前端据此整块隐藏，风扇转由
# s2hw-daemon 按 /etc/s2hwctl/fan.conf 继续跑）。
BUILTIN_CARDS = [
    {"id": "power-led-builtin", "title": "电源灯", "subclass": "power-led", "span": 4, "builtin": True},
    {"id": "disk-led-builtin", "title": "硬盘灯", "subclass": "disk-led", "span": 4, "builtin": True},
    {"id": "beeper-builtin", "title": "蜂鸣器", "subclass": "beeper", "span": 4, "builtin": True},
    {"id": "schedule-builtin", "title": "定时开关机", "subclass": "schedule", "span": 4, "builtin": True},
]


def _pres_of(span, decl):
    """呈现形态：显式声明优先；否则大卡标签、小卡下拉。"""
    if decl in ("tabs", "select"):
        return decl
    try:
        return "tabs" if int(span) >= 6 else "select"
    except (TypeError, ValueError):
        return "tabs"


def _cards_scan():
    """扫描 CARDS_DIR/<id>/card.json。坏文件直接跳过，不抛错（一张坏卡不能拖垮整页）。"""
    out = []
    try:
        names = sorted(os.listdir(CARDS_DIR))
    except OSError:
        return out
    for name in names:
        if not CARD_ID_RE.match(name):
            continue
        p = os.path.join(CARDS_DIR, name, "card.json")
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                m = json.load(f)
        except Exception:  # noqa
            continue
        if not isinstance(m, dict):
            continue
        sub = str(m.get("subclass", "")).strip()
        if not sub:
            continue
        try:
            span = int(m.get("span", 4) or 4)
        except (TypeError, ValueError):
            span = 4
        out.append({
            "id": name,
            "title": str(m.get("title", name)),
            "subclass": sub,
            "span": span,
            "presentation": _pres_of(span, m.get("presentation")),
            "version": str(m.get("version", "")),
            "ops": list(m.get("ops") or []),
            # control=false：这张卡不实际控制硬件（如「在线更新」），标签条上不挂
            # 「生效中」徽标。只影响展示，不改变 active 语义（cards_guard 仍按 active 判权）
            "control": bool(m.get("control", True)),
            "builtin": False,
        })
    return out


def _cards_state_read():
    try:
        with open(CARDS_STATE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa
        return {}


def _cards_state_write(d):
    os.makedirs(os.path.dirname(CARDS_STATE), exist_ok=True)
    tmp = CARDS_STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CARDS_STATE)


READONLY_OPS = ("status", "list", "read", "get", "info")


def _sub_state(act, sub):
    """返回 (active_id, locked_id)。兼容旧的扁平格式 {sub: id} 与新的 {sub: {active, locked}}。"""
    v = act.get(sub)
    if isinstance(v, dict):
        return str(v.get("active") or ""), str(v.get("locked") or "")
    if isinstance(v, str):
        return v, ""
    return "", ""


def _sub_state_set(act, sub, active=None, locked=None):
    cur_id, cur_lk = _sub_state(act, sub)
    nid = cur_id if active is None else active
    nlk = cur_lk if locked is None else locked
    act[sub] = {"active": nid, "locked": nlk}
    return nid, nlk


def _cards_disabled(act):
    v = act.get("__disabled__")
    return [str(x) for x in v] if isinstance(v, list) else []


def _cards_disabled_set(act, ids):
    act["__disabled__"] = sorted(set(str(x) for x in ids))


# ---- 卡片位 ↔ 待安装区 ------------------------------------------------------
def _card_dir(cid):
    return os.path.join(CARDS_DIR, cid)


def _card_move_to_pending(cid):
    """把已装卡片整体搬到待安装区。返回 (ok, 说明文案)，失败不抛错。

    搬走而不是删掉：卡片只是"从卡片位退下"，本体留着，随时能从清单装回来。
    """
    src = _card_dir(cid)
    dst = os.path.join(CARDS_PENDING, cid)
    if not os.path.isdir(src):
        return False, "卡片目录已不在磁盘上（此前可能已被搬走）"
    try:
        os.makedirs(CARDS_PENDING, exist_ok=True)
        if os.path.isdir(dst):                       # 旧待安装副本一律作废，避免叠壳
            shutil.rmtree(dst, ignore_errors=True)
        shutil.move(src, dst)
        return True, "已移到待安装区，脚本窗口的清单里会多出一条「待安装」，点它即可装回来"
    except Exception as e:  # noqa
        return False, "移到待安装区失败（%s）；卡片文件仍留在卡片位，只是界面上被隐藏" % e


def _card_install_from_pending(cid):
    """把待安装区里的卡片装回卡片位并切到它。返回 (ok, 文案)。"""
    if not CARD_ID_RE.match(cid or ""):
        return False, "卡片 id 不合法"
    src = os.path.join(CARDS_PENDING, cid)
    dst = _card_dir(cid)
    if not os.path.isfile(os.path.join(src, "card.json")):
        return False, "待安装区里没有这张卡"
    if os.path.isdir(dst):
        return False, "这张卡已经在卡片位上了"
    meta = {}
    try:
        with open(os.path.join(src, "card.json"), "r", encoding="utf-8") as f:
            meta = json.load(f) or {}
    except Exception:  # noqa
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    try:
        os.makedirs(CARDS_DIR, exist_ok=True)
        shutil.move(src, dst)
    except Exception as e:  # noqa
        return False, "安装失败：%s" % e
    st = _cards_state_read()
    _cards_disabled_set(st, [x for x in _cards_disabled(st) if x != cid])
    sub = str(meta.get("subclass") or "").strip()
    if sub:
        _sub_state_set(st, sub, active=cid, locked="")
    _cards_state_write(st)
    return True, "已安装「%s」并切换到它" % str(meta.get("title") or cid)


def cards_payload():
    """所有子类的成员清单 + 当前生效卡片 + 锁定状态。

    前端只要该子类出现外来卡就装配容器（单卡也出标签条）。
    BUILTIN_CARDS 只登记"确有内置控件的子类"；风扇这类纯卡片子类不登记，
    卡片全被移除时这里就没有该子类的组，前端据此把整块卡片位隐藏。
    """
    act = _cards_state_read()
    off = set(_cards_disabled(act))
    groups = {}
    for c in BUILTIN_CARDS:
        groups.setdefault(c["subclass"], []).append(
            dict(c, presentation=_pres_of(c["span"], None), ops=[]))
    for c in _cards_scan():
        if c["id"] in off:
            continue
        groups.setdefault(c["subclass"], []).append(c)
    out = []
    for sub, members in groups.items():
        pres = "tabs" if any(m["presentation"] == "tabs" for m in members) else "select"
        ids = [m["id"] for m in members]
        ext = [m["id"] for m in members if not m.get("builtin")]
        cur, lock = _sub_state(act, sub)
        if cur in ids and (cur in ext or not ext):
            active = cur
        else:
            # 有外来卡时内置位只当挂载锚点，不占「生效」名额：哪怕旧状态里存的是 builtin，
            # 也落到外来卡上，否则 cards_guard 会把这张卡自己的写操作判成待机
            active = ext[0] if ext else ids[0]
        out.append({"subclass": sub, "presentation": pres, "active": active,
                    "locked": lock if lock in ids else "",
                    "members": members, "disabled": sorted(off)})
    return {"ok": True, "data": {"dir": CARDS_DIR, "groups": out}}


# ---- 风扇子类的兜底：卡片全移除后回到应用自带默认曲线 --------------------------
# 卡片只是曲线锚点的上层界面，风扇怎么转由 s2hw-daemon 按 fan.conf 算。用户把风扇卡片
# 全删掉时，把 fan.conf 复位成首装默认（quiet 曲线）；否则上一张卡留下的自定义锚点
# 会在没有界面的情况下一直生效。
FAN_PARAMS_CONF = os.environ.get("S2_FAN_CONF", "/etc/s2hwctl/fan.conf")
FAN_PARAMS_DEFAULTS = [
    ("POLICY", "curve"), ("MODE", "auto"), ("TEMP_PROFILE", "quiet"), ("FAN_UI_MODE", "quiet"),
    ("HDD_T1", "42"), ("HDD_T2", "48"), ("HDD_T3", "52"), ("HDD_T4", "55"),
    ("HDD_D2", "30"), ("HDD_D3", "70"),
    ("CPU_T1", "60"), ("CPU_T2", "65"), ("CPU_T3", "72"), ("CPU_T4", "80"),
    ("CPU_D2", "30"), ("CPU_D3", "70"),
]


def _fan_restore_defaults():
    """把 fan.conf 复位成首装默认曲线，白名单外的键原样保留。返回是否真的写了盘。"""
    if not os.path.isdir(os.path.dirname(FAN_PARAMS_CONF)):
        return False                        # 控制台自己的配置目录还没建，不动任何文件
    keys = set(k for k, _ in FAN_PARAMS_DEFAULTS)
    keep = []
    try:
        with open(FAN_PARAMS_CONF, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.split("=", 1)[0].strip() in keys:
                    continue
                keep.append(s)
    except OSError:
        keep = []
    body = ["# 控制台卡片框架复位：风扇卡片已全部移除，回到应用自带默认曲线"]
    body += ["%s=%s" % (k, v) for k, v in FAN_PARAMS_DEFAULTS]
    body += keep
    tmp = FAN_PARAMS_CONF + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(body) + "\n")
        os.replace(tmp, FAN_PARAMS_CONF)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    return True


def _after_card_removed(subclass):
    """卡片被移除后的收尾。风扇子类一张不剩就复位策略参数，返回要拼进提示的短句。"""
    if subclass != "fan":
        return ""
    for g in cards_payload()["data"]["groups"]:
        if g["subclass"] == "fan":
            return ""                       # 还有别的风扇卡在，交给它继续管
    if _fan_restore_defaults():
        return "；风扇卡片已全部移除，曲线已复位为应用自带默认（安静曲线）"
    return ""


def cards_find(cid):
    """(group, member) 或 None"""
    for g in cards_payload()["data"]["groups"]:
        for m in g["members"]:
            if m["id"] == cid:
                return g, m
    return None


def cards_guard(cid, op):
    """互锁：同一子类里只有当前生效的卡片允许写操作，待机卡只读。
    返回 (ok, msg)。"""
    hit = cards_find(cid)
    if not hit:
        return False, "卡片不存在：%s" % cid
    g, m = hit
    if m.get("builtin") or op in READONLY_OPS:
        return True, ""
    if g["active"] != cid:
        name = g["active"]
        for x in g["members"]:
            if x["id"] == name:
                name = x.get("title") or name
                break
        return False, "「%s」当前处于待机（生效的是「%s」）。互锁：同一子类同时只有一张卡能写，先切到它再操作。" % (
            m.get("title") or cid, name)
    return True, ""



def card_dir(cid):
    if not CARD_ID_RE.match(cid or ""):
        return None
    d = os.path.join(CARDS_DIR, cid)
    return d if os.path.isdir(d) else None


def card_run(cid, op, params, timeout=20):
    """执行卡片自带的 run.sh —— 卡片唯一的写面，argv: op + JSON。"""
    okg, msgg = cards_guard(cid, op)
    if not okg:
        return {"ok": False, "code": "standby", "msg": msgg}
    d = card_dir(cid)
    if not d:
        return {"ok": False, "msg": "卡片不存在：%s" % cid}
    try:
        with open(os.path.join(d, "card.json"), "r", encoding="utf-8") as f:
            ops = list(json.load(f).get("ops") or [])
    except Exception:  # noqa
        return {"ok": False, "msg": "card.json 读取失败"}
    if op not in ops:
        return {"ok": False, "msg": "不支持的 op：%s" % op}
    sh = os.path.join(d, "run.sh")
    if not os.path.isfile(sh):
        return {"ok": False, "msg": "卡片缺少 run.sh"}
    try:
        r = subprocess.run(["/bin/bash", sh, str(op), json.dumps(params or {}, ensure_ascii=False)],
                           cwd=d, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "msg": "执行超时"}
    out = (r.stdout or b"").decode("utf-8", errors="replace").strip()
    if r.returncode != 0 and not out:
        return {"ok": False, "msg": (r.stderr or b"").decode("utf-8", errors="replace").strip()[:400] or "执行失败"}
    try:
        return json.loads(out.splitlines()[-1])
    except Exception:  # noqa
        return {"ok": r.returncode == 0, "msg": out[:400]}

JOBS = {}
JOB_LOCK = threading.Lock()
AGENT_OK = None


# ---------------- pid ----------------
def write_pid():
    p = os.environ.get("S2_PID_FILE")
    if p:
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(str(os.getpid()))
        except Exception:
            pass


# ---------------- 硬件操作分发 ----------------
def agent_call(op, params):
    try:
        req = urllib.request.Request(
            AGENT + "/hw",
            data=json.dumps({"op": op, "params": params}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, timeout=15)
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa
        return {"ok": False, "msg": "硬件代理不可用：%s" % e}


def hw_call(op, params):
    global AGENT_OK
    if hwctl.is_root():
        ok, data = hwctl.dispatch(op, params)
        return {"ok": ok, "msg": data if isinstance(data, str) else "",
                "data": data if not isinstance(data, str) else None}
    if AGENT_OK is None:
        try:
            with urllib.request.urlopen(AGENT + "/ping", timeout=2) as r:
                AGENT_OK = (r.status == 200)
        except Exception:
            AGENT_OK = False
    if AGENT_OK:
        return agent_call(op, params)
    if op == "status":
        return {"ok": True, "msg": "readonly", "data": hwctl.collect_status()}
    return {"ok": False, "msg": "当前为应用用户且未部署硬件代理，无法写入硬件；"
                               "请以 root 部署 s2hw-agent，或在应用中心改用 root 安装。"}


# ---------------- 脚本任务（pty 交互会话） ----------------
# 用 pty.fork() 跑脚本而不是管道采集，这样脚本里的 read / select / y-n
# 都能通过网页输入框实时应答；同时也能拿到真正的退出码和 ANSI 颜色。
_ELEV_TARGET = [None]


def elev_target():
    """提权与验密码的目标账户。

    fnOS 上 root 在 /etc/shadow 里的密码字段是 `!`（锁死），`su root` 永远失败；
    唯一有真密码的是 admin（uid 1000、属 Administrators，sudoers 有
    `%Administrators ALL=(ALL:ALL) ALL`）。
    自适应：root 有真密码 → 用 root；否则用 admin；admin 也不存在 → 退回 root。
    """
    if _ELEV_TARGET[0]:
        return _ELEV_TARGET[0]
    tgt = "root"
    try:
        with open("/etc/shadow", "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                if ln.startswith("root:"):
                    parts = ln.split(":")
                    h = parts[1] if len(parts) > 1 else ""
                    if (not h) or h.startswith("!") or h.startswith("*"):
                        tgt = "admin"
                    break
    except Exception:
        tgt = "admin"
    if tgt == "admin":
        try:
            import pwd as _pwd
            _pwd.getpwnam("admin")
        except Exception:
            tgt = "root"
    _ELEV_TARGET[0] = tgt
    return tgt


def _sudo_allowed(user):
    """以 root 跑 `sudo -l -U <user>`（不需要密码），判断该账号是否真有 ALL 权限。

    fnOS 用 `%Administrators ALL=(ALL:ALL) ALL` 授权，sudo 会把组规则展开到具体
    用户，所以输出里有 ALL 就代表他能提 root。管理员可能不止一个，所以账号必须
    可填 —— 但必须真的在授权范围内，否则「知道任何普通用户密码就能换 root」。
    """
    if not user:
        return False
    try:
        p = subprocess.run(["sudo", "-n", "-l", "-U", user],
                           capture_output=True, text=True, timeout=8)
    except Exception:
        return False
    out = (p.stdout or "") + "\n" + (p.stderr or "")
    if p.returncode != 0:
        return False
    if "not allowed" in out.lower():
        return False
    return "ALL" in out


def _can_password_login(user):
    """该账号有没有真密码（能被 su 问到密码）。

    /etc/shadow 第二字段为空、`!`、`*` 都表示"没有可用密码"，su 到它只会失败。
    fnOS 的 root 就是这种状态（密码锁死成 `!`），所以它永远不该出现在提权清单里。
    """
    try:
        with open("/etc/shadow", "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                if ln.startswith(user + ":"):
                    parts = ln.split(":")
                    h = parts[1] if len(parts) > 1 else ""
                    return bool(h) and not h.startswith("!") and not h.startswith("*")
    except Exception:
        return True
    return False


def list_admins():
    """枚举真能提 root 的账号（可能不止一个）。

    两个来源取并集：/etc/group 的 Administrators 组成员，和 sudoers 里带 ALL 的
    具体用户名；再逐个用 `sudo -n -l -U` 复核。复核不过的不进清单 ——
    只是名字像管理员、实际提不了 root 的账号，给出去只会让人白输密码。
    """
    cand = []
    try:
        import grp as _grp
        try:
            g = _grp.getgrnam("Administrators")
            cand.extend([m for m in (g.gr_mem or []) if m])
        except KeyError:
            pass
    except Exception:
        pass
    try:
        for fn in ("/etc/sudoers",):
            with open(fn, "r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    t = ln.strip()
                    if t.startswith("#") or not t:
                        continue
                    head = t.split("=")[0].strip().split()
                    for w in head:
                        if w and not w.startswith("%") and not w.startswith("#") and w != "ALL":
                            cand.append(w)
    except Exception:
        pass
    out = []
    for u in cand:
        if u in out:
            continue
        try:
            import pwd as _pwd
            _pwd.getpwnam(u)
        except Exception:
            continue
        if not _can_password_login(u):
            continue
        if _sudo_allowed(u):
            out.append(u)
    if not out:
        t = elev_target()
        out = [t] if _sudo_allowed(t) else []
    return out


_ELEV_USER = [""]


def elev_user():
    """当前选定的提权账号：settings.conf 的 ELEV_USER，缺省用自动探测的 elev_target()。

    ELEV_USER 只在「凭密码签发口令」成功时写入，因此它一定是个真的管理员账号。
    """
    if _ELEV_USER[0]:
        return _ELEV_USER[0]
    u = ""
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("ELEV_USER="):
                    u = ln.split("=", 1)[1].strip()
                    break
    except Exception:
        u = ""
    if not u or not _sudo_allowed(u):
        u = elev_target()
    _ELEV_USER[0] = u
    return u


def _pty_run(job, argv, drop, mode, ids, run_ids, cwd, phase=2):
    """在 pty 里跑 argv，输出流进 JOBS[job]，返回退出码。

    start_job 里那个 _pty 闭包就是这一段：argv、要不要降权、工作目录由调用方给。
    pty 窗口尺寸、64KB 环形缓冲、被 kill 的处理必须只有一份实现 ——
    否则"终止"按钮和输出截断会出现两套行为。
    """
    ident = (run_ids if (drop and mode == "user") else ids)
    pid, fd = pty.fork()
    if pid == 0:
        try:
            os.environ["TERM"] = "xterm-256color"
            os.environ["HOME"] = (ident[2] if (drop and ident) else "/root")
            os.environ.setdefault(
                "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
            os.chdir(cwd or "/")
        except Exception:
            pass
        if drop:
            try:
                os.setgroups([])
                os.setgid(ident[1])
                os.setuid(ident[0])
            except Exception:
                os._exit(126)          # 降权失败 → 不跑，绝不退回 root
        try:
            os.execv(argv[0], argv)
        except Exception:
            os._exit(127)
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
    except Exception:
        pass
    with JOB_LOCK:
        JOBS[job]["fd"] = fd
        JOBS[job]["pid"] = pid
        JOBS[job]["phase"] = phase
    while True:
        try:
            r, _, _ = select.select([fd], [], [], 0.2)
        except OSError:
            break
        if not r:
            if JOBS.get(job, {}).get("killed"):
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            continue
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        with JOB_LOCK:
            JOBS[job]["buf"].extend(data)
            if len(JOBS[job]["buf"]) > 65536:
                del JOBS[job]["buf"][:8192]
    try:
        _, status = os.waitpid(pid, 0)
        rc = (os.waitstatus_to_exitcode(status)
              if hasattr(os, "waitstatus_to_exitcode") else (status >> 8))
    except Exception:
        rc = None
    try:
        os.close(fd)
    except Exception:
        pass
    with JOB_LOCK:
        JOBS[job]["fd"] = None
    return rc


def start_job(path, mode="user", admin_user="", run_as="", builtin=False):
    """在 pty 里跑脚本（脚本网关-1.1.0）。

    mode=privroot → 窗口已是 #>（管理员密码当场验过），脚本直接以 root 跑
    mode=user    → 窗口是 $>，脚本 setuid 到"输密码的那个账号"再跑；
                   拿不到身份就拒跑，绝不退回 root
    mode=elevate → 两段式（历史路径，保留兼容）：
                   ① pty 里跑 `su <管理员> -c true`，当场要管理员密码；输错/超时就不跑
                   ② 密码过了，父进程（服务本身是 root）直接以 root 执行脚本
    密码在 ① 的 pty 里被 su 自己消费掉，不进 HTTP、不落盘、不进内存。

    builtin=True 的是随包发的内置脚本：不走窗口，直接以最高权限跑，因此
    结束它也不该再要求先开窗（见 /api/script/kill 判据）。
    """
    job = "j%d" % int(time.time() * 1000)
    with JOB_LOCK:
        JOBS[job] = {"buf": bytearray(), "fd": None, "pid": None,
                     "killed": False, "done": False, "rc": None,
                     "t": time.time(), "phase": 0,
                     "builtin": bool(builtin) or _is_builtin_script(path)}
    ids = s2gate.drop_ids()
    # $> 模式：脚本以"输密码那个账号"的身份跑；拿不到就拒跑（fail closed）。
    # 其它模式仍从 s2gate 的应用账号取 HOME 兜底。
    run_ids = _acct_ids(run_as) if (mode == "user" and run_as) else ids

    def _pty(argv, drop, phase):
        """起一个 pty 跑 argv，输出接进 JOBS[job]。返回退出码。"""
        return _pty_run(job, argv, drop, mode, ids, run_ids,
                        os.path.dirname(path), phase)

    def run():
        try:
            # .run 安装包：跑之前先记下"在位模块"，跑完后拿它判断到底装没装成。
            is_run = str(path).endswith(".run")
            before = set()
            if is_run:
                try:
                    before = hwctl.mod_state_snapshot()
                except Exception:  # noqa
                    before = set()
            if mode in ("builtin", "privroot"):
                if mode == "privroot":
                    with JOB_LOCK:
                        JOBS[job]["buf"].extend(
                            (u"\n[提权] 本窗口已是 root 权限（管理员密码已当场验证），"
                             u"脚本直接以 root 执行\n\n").encode("utf-8"))
                rc = _pty(["/bin/bash", path], False, 2)
            elif mode == "elevate":
                su = shutil.which("su") or "/usr/bin/su"
                eu = (admin_user or "").strip() or elev_user()
                # 先把"这行 Password: 要的是什么"写进终端流 —— su 自己只会打一行
                # 光秃秃的 Password:，人分不清是窗口口令还是系统密码，很容易输错。
                with JOB_LOCK:
                    JOBS[job]["buf"].extend(
                        (u"\n[提权] 这个脚本声明了 root=1，会以 root 执行。\n"
                         u"[提权] 下一行 Password: 要的是【管理员 %s 的系统登录密码】——\n"
                         u"[提权] 这是设备的账号密码，与上面那个窗口口令是两回事，不要输口令。\n"
                         u"[提权] 密码由 su 在终端里直接消费，不进网页、不落盘、不留内存。\n\n"
                         % eu).encode("utf-8"))
                rc = _pty([su, eu, "-c", "true"], True, 1)
                if rc != 0:
                    with JOB_LOCK:
                        JOBS[job]["buf"].extend(
                            u"\n[已拒绝] 管理员密码不正确或超时，脚本没有执行\n".encode("utf-8"))
                    rc = rc if rc else 1
                else:
                    with JOB_LOCK:
                        JOBS[job]["buf"].extend(
                            u"\n[已通过] 密码正确，以 root 执行\n".encode("utf-8"))
                    rc = _pty(["/bin/bash", path], False, 2)
            else:
                if not run_ids:
                    with JOB_LOCK:
                        JOBS[job]["buf"].extend(
                            (u"[已拒绝] 拿不到账号 %s 的身份，不执行\n"
                             % (run_as or "-")).encode("utf-8"))
                    rc = 126
                else:
                    with JOB_LOCK:
                        JOBS[job]["buf"].extend(
                            (u"[普通权限] 以账号 %s 的身份执行（uid=%d）\n\n"
                             % (run_as or "-", run_ids[0])).encode("utf-8"))
                    rc = _pty(["/bin/bash", path], True, 2)
            # 装成功了就把安装包收进「已装」区：清单里不再留一个已经装完的安装包，
            # 否则待安装条目一出现就有两个同名（一个安装包 + 一个待安装）。
            # 判据①退出码 0；判据②退出码非 0、但模块确实落位了（有的安装器收尾语句
            # 的返回码不是 0，只看 rc 会把装好的包又赖在清单里）。
            parked = ("", False)
            if is_run:
                ok_run = (rc == 0)
                if not ok_run:
                    try:
                        landed = hwctl.mod_state_snapshot() - before
                    except Exception:      # noqa
                        landed = set()
                    if landed:
                        ok_run = True
                        names = u"、".join(sorted(x.split(":", 1)[1] for x in landed))
                        with JOB_LOCK:
                            JOBS[job]["buf"].extend(
                                (u"\n[三态] 返回码 %s，但模块已落位（%s），按装成处理\n"
                                 % (rc, names)).encode("utf-8"))
                if ok_run:
                    try:
                        parked = hwctl.park_installed(path)
                    except Exception:          # noqa
                        parked = (False, "搬到已装区失败（异常）")
            with JOB_LOCK:
                if parked[1]:
                    JOBS[job]["buf"].extend((u"\n[三态] %s\n" % parked[1]).encode("utf-8"))
                JOBS[job]["rc"] = rc
                JOBS[job]["done"] = True
            s2gate.log_rc(os.path.dirname(path), os.path.basename(path), job, rc)
        except Exception as e:  # noqa
            with JOB_LOCK:
                JOBS[job]["buf"].extend(("执行异常：%s\n" % e).encode("utf-8"))
                JOBS[job]["done"] = True
                JOBS[job]["rc"] = 1

    threading.Thread(target=run, daemon=True).start()
    return job


def script_info(name, scratch=False):
    """按名字取脚本的完整信息（含 builtin 标记）。"""
    for s in hwctl.list_scripts():
        if s["name"] == name:
            return s
    if scratch:                      # 隔离区里的脚本可试跑，但不进列表
        p = os.path.join(script_target_dir(), s2gate.SCRATCH, name)
        if os.path.isfile(p):
            return {"name": name, "path": p, "builtin": False, "scratch": True}
    return None


def script_by_name(name, scratch=False):
    s = script_info(name, scratch)
    return s["path"] if s else None


# ---------------- 脚本窗口的准入（没有"口令"，只有系统账号密码） ----------------
# 窗口默认是关的：-> 不可用，连内置脚本也不跑。要开窗口，就在输入栏输一个
# 系统账号的密码；服务端拿这个密码去试机器上的账号：
#   · 试中 root 或"能 sudo ALL"的管理员账号 → $# root 权限（#>），脚本以 root 跑
#   · 试中普通账号                            → 普通权限（$>），脚本以那个账号跑
# 密码由 su 在 pty 里消费，不进 HTTP、不落盘、不进内存。
_PWD_LOCK = threading.Lock()
_PWD_FAILS = [0]
# 控制台只许局域网来。要公网访问必须显式设 S2_ALLOW_ANY_IP=1。
LAN_ONLY = os.environ.get("S2_ALLOW_ANY_IP", "") != "1"



def _is_lan_ip(ip):
    """来源是否本机/局域网。IPv4 私网段 + 回环 + link-local，IPv6 fc00::/7 与 fe80::/10。"""
    ip = (ip or "").strip()
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    if ip in ("", "127.0.0.1", "::1"):
        return True
    parts = ip.split(".")
    if len(parts) == 4:
        try:
            a, b = int(parts[0]), int(parts[1])
        except Exception:
            return False
        if a in (10, 127):
            return True
        if a == 192 and b == 168:
            return True
        if a == 172 and 16 <= b <= 31:
            return True
        if a == 169 and b == 254:
            return True
        return False
    low = ip.lower()
    return low.startswith(("fc", "fd", "fe8", "fe9", "fea", "feb"))


def _acct_is_admin(user):
    """这个账号算不算管理员：uid 0，或 sudoers 里给了 ALL。"""
    user = (user or "").strip()
    if not user:
        return False
    try:
        e = _pwd.getpwnam(user)
    except Exception:
        return False
    return e.pw_uid == 0 or _sudo_allowed(user)


def _acct_ids(user):
    """(uid, gid, home)；账号不存在就 None。"""
    try:
        e = _pwd.getpwnam((user or "").strip())
        return e.pw_uid, e.pw_gid, (e.pw_dir or "/tmp")
    except Exception:
        return None


def _cand_accounts():
    """能用来开窗口的账号候选：管理员优先，再补普通登录账号，最多 6 个。

    机器上通常只有 1~3 个人类账号，所以"同一个密码挨个账号试一遍"开销可控；
    密码对不对只看 su 的退出码，不需要事先知道是哪个人在输。
    """
    cands = []
    for a in list_admins():
        if a and a not in cands:
            cands.append(a)
    if "root" not in cands:
        cands.append("root")            # root 密码若没锁，也算管理员
    try:
        for e in _pwd.getpwall():
            if e.pw_uid < 1000:
                continue
            if (e.pw_shell or "").endswith(("nologin", "/false")):
                continue
            if e.pw_name in cands:
                continue
            cands.append(e.pw_name)
            if len(cands) >= 6:
                break
    except Exception:
        pass
    return cands[:6]


# ---------------- 窗口权限（脚本窗口最下面那个输入框决定） ----------------
# 三种，全部只活在服务端内存里，重启即归零：
#   none 「->」窗口服务关闭：默认态，连内置脚本也不跑（要开就输一个系统账号密码）
#   user 「$>」普通权限：输的是普通账号的密码，脚本以那个账号的身份跑
#   root 「#>」root 权限：输的是管理员密码（uid 0 或 sudo ALL），脚本以 root 跑
# root 有时限：默认 10 分钟总时长 + 5 分钟没动静就收回；普通权限宽松些（60/30 分钟）。
PROMPTS = {"none": "->", "user": "$>", "root": "#>"}
PRIV_LOCK = threading.RLock()
_PRIV = {"mode": "none", "at": 0.0, "seen": 0.0, "user": "", "base": ""}
_PRIV_TTL = float(os.environ.get("S2_PRIV_TTL", "600") or 600)
_PRIV_IDLE = float(os.environ.get("S2_PRIV_IDLE", "300") or 300)
_USER_TTL = float(os.environ.get("S2_USER_TTL", "3600") or 3600)
_USER_IDLE = float(os.environ.get("S2_USER_IDLE", "1800") or 1800)


def _priv_window(mode):
    if mode == "root":
        return _PRIV_TTL, _PRIV_IDLE
    return _USER_TTL, _USER_IDLE


def _priv_get():
    """当前窗口权限。到期/空闲自动收回；root 是从 $ 提上来的就退回 $。"""
    with PRIV_LOCK:
        now = time.time()
        m = _PRIV["mode"]
        if m not in ("user", "root"):
            return {"mode": "none", "prompt": PROMPTS["none"], "left": 0,
                    "ttl": 0, "user": "", "why": ""}
        ttl, idle = _priv_window(m)
        gone = (now - _PRIV["at"] > ttl) or (
            _PRIV["seen"] and now - _PRIV["seen"] > idle)
        if gone:
            base = _PRIV.get("base") or ""
            if m == "root" and base and not _acct_is_admin(base):
                _PRIV.update(mode="user", at=now, seen=now, user=base, base="")
                return {"mode": "user", "prompt": PROMPTS["user"], "left": 0,
                        "ttl": 0, "user": base, "why": "root 权限已到期，退回普通权限"}
            _PRIV.update(mode="none", at=0.0, seen=0.0, user="", base="")
            return {"mode": "none", "prompt": PROMPTS["none"], "left": 0, "ttl": 0,
                    "user": "", "why": "窗口权限已到期收回"}
        return {"mode": m, "prompt": PROMPTS[m],
                "left": int(max(0, ttl - (now - _PRIV["at"]))),
                "ttl": int(ttl), "user": _PRIV["user"], "why": ""}


def _priv_touch():
    """窗口开着的状态下每次真干活都记一笔，空闲计时才不会误收。"""
    with PRIV_LOCK:
        if _PRIV["mode"] in ("user", "root"):
            _PRIV["seen"] = time.time()


def _priv_user(acct):
    with PRIV_LOCK:
        _PRIV.update(mode="user", at=time.time(), seen=time.time(),
                     user=acct or "", base="")
    s2gate.log_note(SCRIPTS_DIR, "open",
                    "普通账号密码验证通过 → 窗口普通权限（%s，%d 分钟）user=%s"
                    % (PROMPTS["user"], int(_USER_TTL // 60), acct or "-"))


def _priv_root(user, base=""):
    with PRIV_LOCK:
        _PRIV.update(mode="root", at=time.time(), seen=time.time(),
                     user=user or "", base=base or "")
    s2gate.log_note(SCRIPTS_DIR, "elevate",
                    "管理员密码验证通过 → 窗口 root 态（%d 分钟，空闲 %d 分钟收回）user=%s"
                    % (int(_PRIV_TTL // 60), int(_PRIV_IDLE // 60), user or "-"))


def _priv_drop(why="manual"):
    with PRIV_LOCK:
        was = _PRIV["mode"]
        _PRIV.update(mode="none", at=0.0, seen=0.0, user="", base="")
    if was != "none":
        s2gate.log_note(SCRIPTS_DIR, "revoke", "窗口权限收回（%s）" % why)


def verify_password_any(pwd, users, timeout=8.0):
    """拿同一个密码并发去试这些账号：su <账号> -c true，rc=0 即试中。

    先 setuid 到 s2hwctl（euid≠0，PAM 的 pam_rootok 失效，必须真验密码），
    再 exec su；密码由 su 在 pty 里自己消费，不进 HTTP、不落盘、不进内存。
    并发是为了不让人等 N 次 PAM 串行开销；失败次数递进延时压在线爆破。
    """
    pwd = (pwd or "").strip()
    users = [u for u in (users or []) if u][:6]
    if not pwd or not users:
        return []
    ids = s2gate.drop_ids()
    if not ids:
        return []
    if not _PWD_LOCK.acquire(timeout=2):
        return []                        # 有验证在跑，并发一律拒
    hit = []
    procs = {}
    try:
        su = shutil.which("su") or "/usr/bin/su"
        for u in users:
            pid, fd = pty.fork()
            if pid == 0:
                try:
                    os.setgroups([])
                    os.setgid(ids[1])
                    os.setuid(ids[0])
                    os.environ["HOME"] = ids[2]
                    os.environ["TERM"] = "dumb"
                    os.execv(su, ["su", u, "-c", "true"])
                except Exception:
                    os._exit(126)
            procs[u] = {"pid": pid, "fd": fd, "sent": False, "buf": b""}
        deadline = time.time() + timeout
        while procs and time.time() < deadline:
            fds = [p["fd"] for p in procs.values()]
            try:
                r, _, _ = select.select(fds, [], [], 0.2)
            except OSError:
                break
            for fd in r:
                for u, p in list(procs.items()):
                    if p["fd"] != fd:
                        continue
                    try:
                        chunk = os.read(fd, 2048)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        # 子进程已经退出（su 输错立刻退，对了跑 true 也立刻退）
                        rc = -1
                        try:
                            _, st = os.waitpid(p["pid"], 0)
                            rc = (os.waitstatus_to_exitcode(st)
                                  if hasattr(os, "waitstatus_to_exitcode")
                                  else (st >> 8))
                        except Exception:
                            pass
                        procs.pop(u, None)
                        try:
                            os.close(fd)
                        except Exception:
                            pass
                        if rc == 0:
                            hit.append(u)
                        break
                    p["buf"] += chunk
                    if not p["sent"] and (b"assword" in p["buf"]
                                          or "密码".encode() in p["buf"]):
                        try:
                            os.write(fd, (pwd + "\n").encode())
                            p["sent"] = True
                        except OSError:
                            pass
        # 收尾：超时还在等密码的，杀掉，绝不无限挂住（会占死 _PWD_LOCK）
        for u, p in procs.items():
            try:
                os.kill(p["pid"], signal.SIGKILL)
                os.waitpid(p["pid"], 0)
            except Exception:
                pass
            try:
                os.close(p["fd"])
            except Exception:
                pass
    finally:
        _PWD_LOCK.release()
    if hit:
        _PWD_FAILS[0] = 0
    else:
        _PWD_FAILS[0] += 1
        time.sleep(min(1.0 + 0.4 * _PWD_FAILS[0], 6.0))
    return hit


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "S2HW/1.0"

    def log_message(self, fmt, *args):  # 精简访问日志
        sys.stderr.write("[%s] %s\n" % (time.strftime("%F %T"), fmt % args))

    # ---- helpers ----
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # 页面与只读接口默认放行；只有读脚本源码算脚本窗口操作，窗口关着就不给
    # —— 内置恢复脚本例外（它们不靠窗口，见下面 _auth_level）。
    GET_NEEDS_WINDOW = ("/api/script/get",)

    def _auth_ok(self):
        """窗口是否已开启（$> 或 #>）。没有口令这层东西了。"""
        return _priv_get()["mode"] != "none"

    def _auth_level(self, path, method):
        """两级：ok=放行 / deny=拒绝。

        没有"窗口口令"了。闸门只管脚本窗口自己：窗口关着（->）时，执行脚本、
        读脚本源码、往 pty 注字都要先输密码开窗口。改硬件、卡片保存、上传/删除
        脚本这些都不受窗口状态影响 —— 它们是控制台与模块自己的操作，不是
        "拿设备跑任意代码"。上传放进来也跑不了，要跑还得过 start 那道闸。
        """
        if path in self.GET_NEEDS_WINDOW:
            if _priv_get()["mode"] != "none":
                return "ok"
            # 内置恢复脚本的源码：窗口关着也给看（它们本来就不受窗口管）。
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                nm = os.path.basename(str((qs.get("name") or [""])[0]))
            except Exception:
                nm = ""
            return "ok" if _is_builtin_script(nm) else "deny"
        if method == "GET":
            return "ok"
        if path.startswith("/api/cards"):
            return "ok"
        if path in ("/api/auth/input", "/api/auth/state", "/api/auth/drop"):
            return "ok"
        if path in ("/api/script/upload", "/api/script/delete",
                    "/api/script/save", "/api/script/publish"):
            return "ok"
        # write 放行：空闲时它就是"凭证入口"（输密码开窗口）。
        # 真正往 pty 注入按键那一段在 handler 里另外验窗口状态。
        if path == "/api/script/write":
            return "ok"
        # 执行脚本：闸门判在 handler 里 —— 内置恢复脚本无条件放行，
        # 外来脚本仍是"窗口没开一律不跑"（见 /api/script/start）。
        if path in ("/api/script/start", "/api/script/kill"):
            return "ok"
        # 改硬件 / 重启控制台 / 其它自己的接口：跟窗口状态无关，放行。
        return "ok"

    def _auth_input(self, data, admin_user=""):
        """窗口输入框的唯一入口：输系统账号密码，按账号权限开窗口。

        · 输中管理员账号（uid 0 或 sudo ALL）→ #> root，脚本以 root 跑，回安全警告
        · 输中普通账号                      → $> 普通权限，脚本以该账号身份跑
        密码由 su 在 pty 里消费，不进 HTTP、不落盘、不进内存（verify_password_any）。
        """
        data = str(data or "").strip()
        if not data:
            return {"ok": False, "code": "empty", "msg": "输入为空"}, 200
        if len(data) > 256:
            return {"ok": False, "code": "too_long",
                    "msg": "输入过长（系统账号密码不该超过 256 字符）"}, 200
        cands = _cand_accounts()
        hit = verify_password_any(data, cands)
        if not hit:
            return {"ok": False, "code": "bad_input",
                    "msg": "密码不对：这里要的是这台设备的系统账号密码，"
                           "不是装 fpk 时设过的任何字串（那个已经取消了）"}, 401
        admins = [u for u in hit if _acct_is_admin(u)]
        if admins:
            u = admins[0]
            base = (_priv_get().get("user") or "") if _priv_get()["mode"] == "user" else ""
            _priv_root(u, base=base)
            _ELEV_USER[0] = u
            return {"ok": True, "kind": "password", "mode": "root", "prompt": "#>",
                    "user": u, "left": int(_PRIV_TTL), "ttl": int(_PRIV_TTL),
                    "warn": "已用 %s 的密码开窗，现在是管理员权限："
                            "接下来跑的脚本会改动系统设置，做完无法撤销。"
                            "%d 分钟后或空闲 %d 分钟自动收回，点「退出权限」可以马上收回。"
                            % (u, int(_PRIV_TTL // 60), int(_PRIV_IDLE // 60))}, 200
        u = hit[0]
        _priv_user(u)
        return {"ok": True, "kind": "password", "mode": "user", "prompt": "$>",
                "user": u, "left": int(_USER_TTL), "ttl": int(_USER_TTL),
                "msg": "已用 %s 的密码开窗，现在是普通权限；"
                       "遇到要管理员权限的脚本时，会再要一次管理员密码。"
                       % u}, 200

    def _lan_denied(self):
        """控制台只许局域网/本机来。默认开启；S2_ALLOW_ANY_IP=1 才放开。"""
        if not LAN_ONLY:
            return False
        ip = self.client_address[0] if self.client_address else ""
        if _is_lan_ip(ip):
            return False
        self._json({"ok": False, "code": "lan_only",
                    "msg": "控制台只允许局域网访问（本次来源 %s）。"
                           "确实需要公网访问：设置环境变量 S2_ALLOW_ANY_IP=1 后重启应用。" % ip}, 403)
        return True

    def _deny(self, drain=True):
        """拒绝请求：脚本窗口没开（->）。401 让前端把焦点放到输入栏。

        drain=True 时才去读请求体：调用点若已经读过 body（例如 start 分支），
        再读会阻塞到客户端超时。
        """
        if drain:
            try:
                n = int(self.headers.get("Content-Length", "0") or 0)
                if n > 0:
                    self.rfile.read(min(n, 1 << 20))
            except Exception:
                pass
        self._json({"ok": False, "code": "window_closed", "window_closed": True,
                    "msg": "脚本窗口还没开：先在下方输入框输入这台设备的系统密码。"
                           "用管理员账号的密码进来是最高权限，普通账号的密码是普通权限。"}, 401)

    def _static(self, path):
        if path == "/" or path == "":
            path = "/index.html"
        rel = path.lstrip("/").split("?")[0]
        if ".." in rel:
            self.send_error(403)
            return
        if rel.startswith("cards/"):
            self._card_static(rel[len("cards/"):])
            return
        full = os.path.join(PUBLIC, rel)
        if not os.path.isfile(full):
            full = os.path.join(PUBLIC, "index.html")
        ctype = "text/html; charset=utf-8"
        if full.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".png"):
            ctype = "image/png"
        elif full.endswith(".svg"):
            ctype = "image/svg+xml"
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _card_static(self, rel):
        """/cards/<id>/<file> —— 只服务已安装卡片目录内的静态资源。"""
        parts = rel.split("/")
        if len(parts) < 2 or not CARD_ID_RE.match(parts[0]):
            self.send_error(404)
            return
        d = card_dir(parts[0])
        fn = "/".join(parts[1:])
        if not d or ".." in fn or not fn.endswith(CARD_FILE_OK):
            self.send_error(404)
            return
        full = os.path.join(d, fn)
        if not os.path.isfile(full):
            self.send_error(404)
            return
        if full.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif full.endswith(".json"):
            ctype = "application/json; charset=utf-8"
        elif full.endswith(".png"):
            ctype = "image/png"
        else:
            ctype = "image/svg+xml"
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ---- GET ----
    def do_GET(self):
        if self._lan_denied():
            return
        path = self.path.split("?")[0]
        if not path.startswith("/api/"):
            self._static(path)
            return
        if self._auth_level(path, "GET") != "ok":
            self._deny()
            return
        if path.startswith("/api/update/"):
            self._json(s2update.handle_get(self, path))
            return
        if path == "/api/state":
            self._json(hw_call("status", {}))
        elif path == "/api/sensor":
            self._json({"ok": True, "data": hwctl.collect_sensor()})
        elif path == "/api/log":
            name = self.path.split("name=")[-1].split("&")[0] if "name=" in self.path else "app"
            self._json(hw_call("logs", {"name": name}))
        elif path == "/api/script/poll":
            job = self.path.split("job=")[-1].split("&")[0] if "job=" in self.path else ""
            with JOB_LOCK:
                info = JOBS.get(job)
                if not info:
                    self._json({"ok": True, "data": "", "done": True, "rc": None})
                    return
                data = bytes(info["buf"])
                info["buf"].clear()
            self._json({"ok": True, "data": data.decode("utf-8", errors="replace"),
                        "done": info["done"], "rc": info["rc"]})
        elif path == "/api/script/get":
            name = os.path.basename(urllib.parse.unquote(
                self.path.split("name=")[-1].split("&")[0])).replace("..", "")
            p = script_by_name(name)
            if not p:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except Exception as e:  # noqa
                self._json({"ok": False, "msg": "读取失败：%s" % e})
                return
            self._json({"ok": True, "name": name, "content": content,
                        "size": os.path.getsize(p),
                        "builtin": _is_builtin_script(p)})
        elif path == "/api/cards":
            self._json(cards_payload())
        elif path == "/api/script/gate":
            # 脚本网关状态：开关、领证表、日志尾巴（脚本网关-1.0.0）
            base = script_target_dir()
            table = s2gate.load_allow(base)
            lp = s2gate.EXEC_LOG if os.path.isfile(s2gate.EXEC_LOG) else s2gate.log_file(base)
            tail = []
            try:
                with open(lp, "r", encoding="utf-8", errors="replace") as f:
                    tail = f.read().splitlines()[-20:]
            except Exception:
                pass
            self._json({"ok": True, "data": {
                "enabled": s2gate.enabled(),
                "user": s2gate.GATE_USER,
                "allow_count": len(table),
                "allow": {k: {"sudo": v.get("sudo", 1), "flags": v["flags"],
                              "sha": v["sha"][:16]} for k, v in table.items()},
                "log_path": lp,
                "log_tail": tail,
            }})
        elif path == "/api/admin/list":
            # 只是"有哪些能提 root 的账号"，不是秘密；前端据此决定要不要问账号。
            adm = list_admins()
            self._json({"ok": True, "admins": adm, "count": len(adm),
                        "default": adm[0] if adm else elev_user()})
        elif path == "/api/auth/state":
            # 输入栏提示符的数据源：-> 窗口服务关闭 / $> 普通权限 / #> root 权限
            p = _priv_get()
            p["gate_user"] = s2gate.GATE_USER
            p["lan_only"] = LAN_ONLY
            self._json({"ok": True, "priv": p})
        else:
            self._json({"ok": False, "msg": "未知接口"}, 404)

    # ---- POST ----
    def do_POST(self):
        if self._lan_denied():
            return
        path = self.path.split("?")[0]
        lvl = self._auth_level(path, "POST")
        if lvl == "deny":
            self._deny()
            return

        if path.startswith("/api/update/"):
            self._json(s2update.handle_post(self, path, self._body()))
            return

        if path == "/api/script/upload":
            # 原始字节上传（.run 自解压安装包含二进制负载，必须最先读请求体。
            # 不能用 _body()：它会把 body 读空并做 JSON 解析，破坏二进制内容。）
            # 1.0.0 起过脚本网关：协议声明 + 语法闸 + 大小上限 + ?scratch=1 隔离区。
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            name = os.path.basename(urllib.parse.unquote(qs.get("name", [""])[0])).replace("..", "")
            if not name:
                self._json({"ok": False, "code": "no_name", "msg": "缺少 name"})
                return
            if not (name.endswith(".sh") or name.endswith(".run")):
                name += ".sh"
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n <= 0:
                self._json({"ok": False, "code": "empty", "msg": "空文件"})
                return
            if n > s2gate.MAX_UPLOAD:
                self._json({"ok": False, "code": "too_big",
                            "msg": "超过 %d KB 上限" % (s2gate.MAX_UPLOAD // 1024)})
                return
            raw = self.rfile.read(n)
            base = script_target_dir()
            scratch = str(qs.get("scratch", ["0"])[0]).lower() in ("1", "true", "yes", "on")
            forced = False
            if lvl == "scratch_only" and not scratch:
                scratch, forced = True, True   # 无口令：只准进隔离区
            # 拖入即比对版本：同名模块已在这台机器上（已装 / 清单里 / 待安装区）时，
            # 不比就盖等于"拿旧的把新的顶掉"。不更新就把判断权交回用户 ——
            # 前端弹一句确认，用户认了才带 force=1 重传。
            force = str(qs.get("force", ["0"])[0]).lower() in ("1", "true", "yes", "on")
            incoming = s2pkg_ver_bytes(raw)
            ex = _mod_existing(name) if not scratch else None
            up_from = ""
            if not scratch and incoming and ex and ex["ver"]:
                c = s2ver_cmp(incoming, ex["ver"])
                if c == 0:
                    # 同版本且逐字节一致，而且它本来就在清单里：这份已经在这儿了，
                    # 不用再问一遍也不用重放。已装/待安装区里那份不适用 —— 那正是
                    # 用户想重新放回清单的情况，得让他自己确认覆盖。
                    try:
                        same = (ex["where"] == "清单"
                                and s2gate.sha256_file(ex["path"]) == s2gate.sha256_bytes(raw))
                    except Exception:
                        same = False
                    if same:
                        self._json({"ok": True,
                                    "msg": "「%s」已在%s（v%s），内容完全一致，不需要再放一遍"
                                           % (name, ex["where"], ex["ver"]),
                                    "scripts": hwctl.list_scripts()})
                        return
                if c > 0:
                    up_from = ex["ver"]
                elif not force:
                    self._json({"ok": False, "code": "ver_not_newer", "need_confirm": True,
                                "cmp": {"name": name, "new_ver": incoming,
                                        "old_ver": ex["ver"], "where": ex["where"]},
                                "msg": "「%s」已有%s的 v%s，这次拖入的是 v%s，不是更新的版本。"
                                       "要用这份覆盖 v%s 吗？" % (
                                           name, ex["where"], ex["ver"], incoming, ex["ver"])})
                    return
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, dst = s2gate.stage(base, name, raw, scratch=scratch)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "脚本网关拦截：%s" % detail,
                            "hint": "头 5 行内加 #S2PKG:type=patch ver=1.0.0 root=1；.sh 要能过 bash -n"})
                return
            if forced:
                msg = ("已存入隔离区 %s（%s）。未设访问口令，只能放进来、"
                       "不进列表也不能执行；签发口令后再「发布」才进列表。" % (
                           os.path.basename(dst), detail))
            elif up_from:
                msg = "已升级 %s：v%s → v%s（%s）" % (
                    os.path.basename(dst), up_from, incoming, detail)
            elif ex and incoming and s2ver_cmp(incoming, ex["ver"]) == 0:
                msg = "已用 v%s 覆盖%s那份（%s）" % (incoming, ex["where"], detail)
            else:
                msg = "已保存 %s（%s）" % (os.path.basename(dst), detail)
            self._json({"ok": True, "msg": msg,
                        "gate": {"code": code, "detail": detail,
                                 "scratch": scratch, "forced": forced},
                        "scripts": hwctl.list_scripts()})
            return

        body = self._body()

        if path == "/api/cards/activate":
            cid = str(body.get("id", ""))
            hit = cards_find(cid)
            if not hit:
                self._json({"ok": False, "msg": "卡片不存在"})
                return
            g, m = hit
            lock = body.get("lock")          # None=不变 / True=锁定 / False=解锁
            st = _cards_state_read()
            cur_id, cur_lk = _sub_state(st, g["subclass"])
            # locked 只当展示字段，不再拦切换：当前前端没有任何加锁/解锁手势
            # （1.0.2 的"双击锁卡"没随包移植），拿它拦住切换只会让旧版本留下的
            # locked 把整个子类钉死在一张卡上，用户既切不走也删不掉。
            # 带 lock 指令的请求照写照存（协议保留），只是不再据此拒绝请求。
            if lock is True:
                _sub_state_set(st, g["subclass"], active=cid, locked=cid)
            elif lock is False:
                _sub_state_set(st, g["subclass"], active=cid, locked="")
            else:
                _sub_state_set(st, g["subclass"], active=cid,
                               locked=(cid if cur_lk == cid else ""))
            _cards_state_write(st)
            msg = "已切到「%s」" % m["title"]
            if lock is True:
                msg = "已锁定「%s」" % m["title"]
            elif lock is False:
                msg = "已解锁「%s」" % m["title"]
            if not m.get("builtin"):
                sh = os.path.join(card_dir(cid) or "", "activate.sh")
                if os.path.isfile(sh) and lock is None:
                    try:
                        r = subprocess.run(["/bin/bash", sh, g["subclass"]],
                                           capture_output=True, timeout=20)
                        if r.returncode != 0:
                            msg += "（激活脚本返回 %d）" % r.returncode
                    except subprocess.TimeoutExpired:
                        msg += "（激活脚本超时）"
            self._json({"ok": True, "msg": msg, "data": cards_payload()["data"]})
            return

        elif path == "/api/cards/remove":
            cid = str(body.get("id", ""))
            hit = cards_find(cid)
            if not hit:
                self._json({"ok": False, "msg": "卡片不存在"})
                return
            g, m = hit
            if m.get("builtin"):
                self._json({"ok": False, "code": "builtin",
                            "msg": "内置卡片是底卡，不能移除（移除后这个子类就没有任何实现了）"})
                return
            st = _cards_state_read()
            cur_id, cur_lk = _sub_state(st, g["subclass"])
            # 不再因为"这张卡被锁"拒绝移除：界面没有解锁手势，锁只会让卡片永远删不掉，
            # 于是"把卡片全部删掉、整块卡片位隐藏"这条口径根本无法达成。locked 照旧
            # 在移除后顺手清掉（见下面 _sub_state_set 的 locked 参数）。
            # 先把卡片本体搬到待安装区（真退位），搬不动才退回"只记账隐藏"。
            moved, note = _card_move_to_pending(cid)
            off = _cards_disabled(st)
            if cid not in off:
                off.append(cid)
            _cards_disabled_set(st, off)
            if cur_id == cid:
                rest = [x["id"] for x in g["members"] if x["id"] != cid]
                _sub_state_set(st, g["subclass"], active=(rest[0] if rest else ""),
                               locked=(cur_lk if cur_lk in rest else ""))
            _cards_state_write(st)
            extra = _after_card_removed(g["subclass"])
            self._json({"ok": True,
                        "msg": "已从「%s」的卡片位移除：%s%s" % (g["subclass"], note, extra),
                        "pending": bool(moved),
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})
            return

        elif path == "/api/cards/install":
            # 待安装区 → 卡片位（脚本清单里点「待安装」条目走这里）
            cid = str(body.get("id", ""))
            ok, msg = _card_install_from_pending(cid)
            self._json({"ok": ok, "msg": msg,
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})
            return

        elif path == "/api/cards/discard":
            # 待安装区的条目被右键「丢弃」：真的删掉本体，这一步不可恢复
            cid = str(body.get("id", ""))
            if not CARD_ID_RE.match(cid or ""):
                self._json({"ok": False, "msg": "卡片 id 不合法"})
                return
            d = os.path.join(CARDS_PENDING, cid)
            if not os.path.isdir(d):
                self._json({"ok": False, "msg": "待安装区里没有这张卡"})
                return
            try:
                shutil.rmtree(d)
            except Exception as e:  # noqa
                self._json({"ok": False, "msg": "丢弃失败：%s" % e})
                return
            self._json({"ok": True, "msg": "已丢弃待安装的卡片「%s」（本体已删除）" % cid,
                        "scripts": hwctl.list_scripts()})
            return

        elif path == "/api/cards/restore":
            # 兼容旧调用：待安装区里有本体就装回来，没有就只清移除记忆。
            cid = str(body.get("id", ""))
            if os.path.isdir(os.path.join(CARDS_PENDING, cid)):
                ok, msg = _card_install_from_pending(cid)
                self._json({"ok": ok, "msg": msg, "data": cards_payload()["data"],
                            "scripts": hwctl.list_scripts()})
                return
            st = _cards_state_read()
            off = [x for x in _cards_disabled(st) if x != cid]
            _cards_disabled_set(st, off)
            _cards_state_write(st)
            self._json({"ok": True, "msg": "已恢复「%s」" % cid,
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})
            return


        elif path == "/api/cards/run":
            self._json(card_run(str(body.get("id", "")), str(body.get("op", "")),
                                body.get("params") or {}))
            return
            # 必须 return：下面还有一条独立的 if 链（/api/hw、/api/script/*），
            # 不返回就会一路走到末尾的"未知接口" 404，头已发过 → 日志里每条
            # /api/cards/run 后面都跟着一条莫名其妙的 404。

        if path == "/api/hw":
            self._json(hw_call(body.get("op", ""), body.get("params", {})))

        elif path == "/api/script/save":
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            content = body.get("content", "")
            if not (name.endswith(".sh") or name.endswith(".run")):
                name += ".sh"
            # 同一道闸：文本保存也走协议声明 + 语法校验（.run 二进制负载不走这里）
            raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            base = script_target_dir()
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, dst = s2gate.stage(base, name, raw, scratch=False)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "脚本网关拦截：%s" % detail,
                            "hint": "头 5 行内加 #S2PKG:type=patch ver=1.0.0 root=1；.sh 要能过 bash -n"})
                return
            self._json({"ok": True,
                        "msg": "已保存 %s（%s）" % (os.path.basename(dst), detail),
                        "gate": {"code": code, "detail": detail},
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/script/analyze":
            # 未知脚本跑之前先看它会动什么。自家 #S2PKG 安装包直接给 level 0。
            nm = os.path.basename(str(body.get("name", "")))
            info = script_info(nm, scratch=bool(body.get("scratch")))
            if not info:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            if info.get("kind") in ("card", "patchmod", "module"):
                self._json({"ok": False, "msg": "待安装区里的条目不是可执行脚本"})
                return
            lv, lb, items = s2gate.risk(info["path"], builtin=bool(info.get("builtin")))
            self._json({"ok": True, "name": nm, "level": lv, "label": lb,
                        "items": items, "need_yes": lv >= 1})

        elif path == "/api/script/start":
            nm = os.path.basename(str(body.get("name", "")))
            info = script_info(nm, scratch=bool(body.get("scratch")))
            if not info:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            # 待安装区里的条目不是"可执行脚本"：卡片/模块目录不是脚本，安装包也得先装回
            # 清单再跑 —— 直接从待安装区执行，它就装成功了却还留在待安装区，又变成两条同名。
            if info.get("kind") in ("card", "patchmod", "module"):
                self._json({"ok": False,
                            "msg": "「%s」在待安装区：先右键「装回」回到清单/模块区，再来运行" % nm})
                return
            p = info["path"]
            base = os.path.dirname(p)
            # 只认名单（hwctl.list_scripts() 已按 BUILTIN_SCRIPT_NAMES 标好）。
            # 这里原先还有一条 `or (base == SCRIPTS_DIR)` 的按目录兜底 —— 那是同一个坑的
            # 第三处残留：外来脚本一旦搬迁失败留在内置区，列表里标"外置可删"，
            # 执行时却被判成 builtin 用 root 直跑，两份判定又打架。
            builtin = bool(info.get("builtin"))
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, sudo = s2gate.check_file(p, base, builtin=builtin)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "这个文件不能直接跑：%s" % detail,
                            "hint": "脚本得是完整的 Shell 脚本；安装包要是应用自己打包的那种"})
                return
            # 要不要 root 不看声明头，改成窗口侧按内容判（s2gate.need_root）：
            #   头里 root=0/1 仍算显式覆盖；没声明就看签名（写 /etc、systemctl、chattr…）。
            # 内置脚本（随包发的硬件自检 / 收集诊断）是特例：不靠窗口、不要密码，
            # 直接以最高权限跑 —— 它们的内容由应用自己出、随 fpk 校验，用户不该为
            # "看一眼自己的机器"再输一次系统密码。
            priv = _priv_get()
            adm = list_admins()
            need, src, reasons = s2gate.need_root(p, builtin=builtin)
            if builtin:
                mode = "privroot"
            elif priv["mode"] == "none":
                self._deny(drain=False)     # 窗口关着：外来脚本一律不跑
                return
            elif priv["mode"] == "root":
                _priv_touch()
                mode = "privroot"
            elif need:
                # $ 遇到 root 脚本：不降权硬跑，也不静默跳过，先要管理员密码。
                self._json({"ok": False, "code": "need_root", "needs_root": True,
                            "source": src, "reasons": reasons, "admins": adm,
                            "admin_default": adm[0] if adm else elev_user(),
                            "msg": "「%s」需要管理员权限（%s）：请在下方输入栏输入管理员密码，"
                                    "验证通过后直接以最高权限运行"
                                   % (nm, "、".join(reasons[:3])),
                            "hint": "现在是普通权限（账号 %s）：没有管理员权限会写不进系统目录"
                                    % (priv.get("user") or "-")})
                return
            else:
                mode = "user"
            # 未知脚本动手前确认：自家 #S2PKG 安装包和只读脚本不问；
            # 会改系统 / 夹带二进制的，要前端带着用户亲手敲的 yes（confirm=yes）才放行。
            lv, lb, items = s2gate.risk(p, builtin=builtin)
            if lv >= 1 and str(body.get("confirm", "")) != "yes":
                self._json({"ok": False, "code": "need_confirm",
                            "risk": {"level": lv, "label": lb, "items": items},
                            "msg": "「%s」不是应用自带的安装包，跑起来会改动系统：%s"
                                   % (nm, "、".join(items[:3]) or lb)})
                return
            run_as = (priv.get("user") or "") if mode == "user" else ""
            if mode == "user" and not _acct_ids(run_as):
                self._json({"ok": False, "code": "no_user",
                            "msg": "拿不到账号 %s 的身份，拒绝执行" % (run_as or "-")})
                return
            job = start_job(p, mode=mode, admin_user="", run_as=run_as, builtin=builtin)
            s2gate.log_exec(base, os.path.basename(p), job, p,
                            sudo=(0 if mode == "user" else 1), mode=mode)
            self._json({"ok": True, "job": job, "name": os.path.basename(p),
                        "gate": {"code": code, "detail": detail,
                                 "mode": ("builtin" if builtin else mode),
                                 "builtin": builtin, "needs_root": need,
                                 "source": src, "reasons": reasons,
                                 "need_password": False, "admin_user": "",
                                 "run_as": run_as, "admins": adm},
                        "priv": _priv_get()})

        elif path == "/api/script/write":
            # 把网页输入注入到脚本 pty 的 stdin（应答脚本里的 read / y-n）
            job = str(body.get("job", ""))
            data = str(body.get("data", ""))
            with JOB_LOCK:
                info = JOBS.get(job)
                fd = info["fd"] if info else None
            if fd is None:
                # 没有脚本在跑 → 这个框就是"开窗口的入口"：输系统账号密码，
                # 管理员账号 → #> root（前端亮安全警告），普通账号 → $>。
                _priv_touch()
                payload, code2 = self._auth_input(data,
                                                  str(body.get("admin_user") or ""))
                self._json(payload, code2)
                return
            # 往正在跑的脚本里注入键盘 —— 这是执行面，必须窗口已开。
            # 准入闸故意对 write 放行（否则空闲时没法用同一个框输密码），
            # 所以在这一层把守住，不让没凭证的请求往 root 脚本里塞按键。
            if not self._auth_ok():
                self._json({"ok": False, "code": "need_auth",
                            "msg": "先在下方的输入框输入这台设备的系统账号密码，开启窗口服务后再应答脚本",
                            "window_closed": True}, 401)
                return
            try:
                os.write(fd, data.encode("utf-8"))
            except OSError as e:
                self._json({"ok": False, "msg": "写入失败：%s" % e})
                return
            self._json({"ok": True})

        elif path == "/api/script/kill":
            # 强制结束当前脚本（前端"终止"按钮用）。内置脚本本来就是免窗口直接跑的，
            # 它的会话也就能免窗口终止；外来脚本仍要求窗口开着（_auth_ok）。
            job = str(body.get("job", ""))
            with JOB_LOCK:
                info = JOBS.get(job)
                pid = info["pid"] if info else None
                if info:
                    info["killed"] = True
                is_builtin = bool(info.get("builtin")) if info else False
            if pid is None:
                self._json({"ok": False, "msg": "会话不存在"})
                return
            if not is_builtin and not _auth_ok():
                self._deny(drain=False)
                return
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            self._json({"ok": True, "msg": "已发送终止信号"})

        elif path == "/api/script/publish":
            # 把隔离区（scratch/）里的脚本"发布"到顶层，发布后才进列表
            nm = os.path.basename(str(body.get("name", ""))).replace("..", "")
            base = script_target_dir()
            src = os.path.join(base, s2gate.SCRATCH, nm)
            if not os.path.isfile(src):
                self._json({"ok": False, "msg": "隔离区里没有 %s" % nm})
                return
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, _sudo = s2gate.check_file(src, base)
                if not ok:
                    self._json({"ok": False, "code": code,
                                "msg": "脚本网关拦截：%s" % detail})
                    return
                os.replace(src, os.path.join(base, nm))
            self._json({"ok": True, "msg": "已发布 %s（%s）" % (nm, detail),
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/script/delete":
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            p = script_by_name(name)
            if not p:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            # 只看名单：随应用发的 7 个一键脚本不可删，其余（包括历史遗留在内置区的）
            # 一律可删。按目录判会把这些外来脚本误锁死。
            if _is_builtin_script(p):
                self._json({"ok": False, "code": "builtin",
                            "msg": "内置脚本不可删除（只允许删外置脚本）"}, 403)
                return
            # 已经在待安装区里的条目不能再"删"一遍 —— 那等于把文件自己搬给自己；
            # 真删只有右键「丢弃」那一条路。
            if os.path.dirname(os.path.abspath(p)) == os.path.abspath(hwctl.MOD_PENDING):
                self._json({"ok": False,
                            "msg": "它已经在待安装区：右键用「丢弃」才真删"})
                return
            if name.endswith(".run"):
                # 清单右键就是"真删"：这份安装包从外置脚本区彻底删掉。已装的模块本体在
                # patches.d / 卡片位，删安装包动不到它；已装区里那份同版备份也不动（那是
                # "装过"的记录）。想装回去，把原包重新拖进来即可。
                try:
                    os.remove(p)
                except Exception as e:  # noqa
                    self._json({"ok": False, "msg": "删除失败：%s" % e})
                    return
                self._json({"ok": True,
                            "msg": "已删除安装包 %s（已装模块不受影响）" % name,
                            "scripts": hwctl.list_scripts()})
                return
            try:
                os.remove(p)
            except Exception as e:  # noqa
                self._json({"ok": False, "msg": "删除失败：%s" % e})
                return
            self._json({"ok": True, "msg": "已删除 %s" % name, "scripts": hwctl.list_scripts()})

        elif path in ("/api/modules/restore", "/api/modules/discard"):
            # 待安装区（.run 安装包 / 补丁模块整体）的两个手势：装回、丢弃。
            # 丢弃是唯一真删的入口，由用户明确点。
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            kind = str(body.get("kind", "module") or "module")
            if not name:
                self._json({"ok": False, "msg": "缺少 name"})
                return
            if path.endswith("restore"):
                ok, msg = hwctl.restore_pending(name, kind)
            else:
                ok, msg = hwctl.discard_pending(name)
            self._json({"ok": ok, "msg": msg, "scripts": hwctl.list_scripts()})

        elif path in ("/api/installed/list", "/api/installed/restore",
                      "/api/installed/discard", "/api/installed/restore_all",
                      "/api/installed/discard_all"):
            # 回收站（已装区）：装完自动从清单收走的安装包/模块整体都放这儿。
            # 四个手势：单项还原、单项删除、全部还原、全部清空。删是真删，只由用户点。
            if path.endswith("/list"):
                self._json({"ok": True, "items": hwctl.installed_items()})
                return
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            if path.endswith("restore_all"):
                ok, msg = hwctl.restore_all_installed()
            elif path.endswith("discard_all"):
                ok, msg = hwctl.discard_all_installed()
            elif path.endswith("restore"):
                if not name:
                    self._json({"ok": False, "msg": "缺少 name"})
                    return
                ok, msg = hwctl.restore_installed(name)
            else:
                if not name:
                    self._json({"ok": False, "msg": "缺少 name"})
                    return
                ok, msg = hwctl.discard_installed(name)
            self._json({"ok": ok, "msg": msg, "items": hwctl.installed_items(),
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/restart":
            port = body.get("port")
            msg = ""
            if port:
                r = hw_call("set_port", {"port": int(port)})
                msg = r.get("msg", "")
                if not r.get("ok"):
                    self._json(r)
                    return
            cmd = os.environ.get("S2_APP_CMD", "/var/apps/s2hwctl/cmd/main")
            subprocess.Popen(
                ["bash", "-c", "sleep 1; %s stop >/dev/null 2>&1; sleep 2; %s start >/dev/null 2>&1" % (cmd, cmd)],
                start_new_session=True)
            self._json({"ok": True, "msg": msg or "应用正在重启"})

        elif path == "/api/auth/input":
            # 脚本窗口最下面那个输入框：同一个框既收窗口口令，也收管理员密码
            payload, code2 = self._auth_input(body.get("data"),
                                              str(body.get("admin_user") or ""))
            self._json(payload, code2)

        elif path == "/api/auth/drop":
            # 主动收回 root 态（页面关掉/人走开/点"退出 root"）
            _priv_drop(str(body.get("why") or "manual"))
            p = _priv_get()
            self._json({"ok": True, "priv": p,
                        "msg": "权限已收回" + ("，现在是普通权限" if p["mode"] == "user"
                                             else "，窗口已关闭")})

        else:
            self._json({"ok": False, "msg": "未知接口"}, 404)


def sync_bundled_cards():
    """把随包卡片（card.json 里写了 auto_update: true 的）对齐到卡片目录。

    卡片代码目录是 /usr/local/share/s2-cards，不在应用目录里，升级应用层时它不会
    跟着换，所以每次启动做一次幂等对齐：只动声明了 auto_update 的卡，内容相同不写盘，
    用户自己写的卡一律不碰。
    """
    src_root = os.path.join(os.path.dirname(HERE), "cards")
    if not os.path.isdir(src_root):
        return []
    done = []
    for cid in sorted(os.listdir(src_root)):
        src = os.path.join(src_root, cid)
        cj = os.path.join(src, "card.json")
        if not os.path.isfile(cj):
            continue
        try:
            with open(cj, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            continue
        if not meta.get("auto_update"):
            continue
        dst = os.path.join(CARDS_DIR, cid)
        changed = 0
        for name in sorted(os.listdir(src)):
            sp = os.path.join(src, name)
            if not os.path.isfile(sp):
                continue
            dp = os.path.join(dst, name)
            try:
                if os.path.isfile(dp) and open(sp, "rb").read() == open(dp, "rb").read():
                    continue
            except Exception:
                pass
            os.makedirs(dst, exist_ok=True)
            shutil.copy2(sp, dp)
            if name.endswith(".sh"):
                os.chmod(dp, 0o755)
            changed += 1
        if changed:
            done.append("%s(%d)" % (cid, changed))
    return done


def main():
    write_pid()
    # 把实际监听端口写回环境变量，供 hwctl.collect_sensor() / collect_status() 读取
    # （否则启动脚本没显式 export PORT 时，hwctl 读到空字符串，前端显示"端口 —"）
    os.environ["PORT"] = str(PORT)
    # 首次启用 / 新装：只补「还不存在」的配置为系统原生默认；升级或已有配置一个字节不动。
    # 放在起监听之前，保证首屏读到的就是原生默认。
    try:
        created = hwctl.ensure_native_defaults()
        if created:
            sys.stderr.write("已写入原生默认配置：%s\n" % " ".join(created))
            sys.stderr.flush()
    except Exception as e:
        sys.stderr.write("原生默认初始化跳过：%r\n" % (e,))
        sys.stderr.flush()
    # 随包卡片（auto_update）幂等对齐：升级应用层后卡片代码也不会漏更新
    try:
        done = sync_bundled_cards()
        if done:
            sys.stderr.write("随包卡片已对齐：%s\n" % " ".join(done))
            sys.stderr.flush()
    except Exception as e:
        sys.stderr.write("随包卡片对齐跳过：%r\n" % (e,))
        sys.stderr.flush()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write("S2 硬件控制台 监听 0.0.0.0:%d (root=%s) 脚本窗口=%s\n"
                     % (PORT, hwctl.is_root(), PROMPTS[_priv_get()["mode"]]))
    sys.stderr.flush()
    srv.serve_forever()


if __name__ == "__main__":
    main()
