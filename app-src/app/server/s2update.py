#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S2 硬件管家 —— 在线更新模块（s2update-1.1.2）

设计口径
--------
· 只做「检查 / 提示 / 应用」三件事，全部走 HTTPS + sha256 + 清单签名校验；
· 远端放 latest.json（版本清单，带 ed25519 签名）与各载荷文件（应用包 / 基础包 / 自愈包）；
· 应用更新只覆盖代码目录（server/agent/scripts/power/cards/modules/ui），
  永不触碰 etc（settings/update.conf）与 var（用户脚本、日志、作业）；
· 系统载荷（基础包 s2-base-pkg / 自愈包 s2-heal）必须来自签名清单，且 type 在白名单内；
  没有内置公钥或签名不通过时，只允许应用层更新，系统载荷一律拒绝；
· 更新过程写 var/update/status.json，前端轮询这个文件展示进度；
· 失败自动回滚到备份包，并重启应用；
· 不依赖第三方库，Python 3.8+ 标准库即可。

可调项（/var/apps/s2hwctl/etc/update.conf，不存在时用内置默认）
----------------------------------------------------------------
    UPDATE_URLS=https://a/latest.json,https://b/latest.json
    UPDATE_TIMEOUT=4
    AUTO_CHECK=1
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from . import ed25519            # 作为包被导入时
except Exception:
    import ed25519                   # 直接跑脚本时

HERE = os.path.dirname(os.path.abspath(__file__))
APP_ROOT = os.path.dirname(HERE)                      # /vol1/@appcenter/s2hwctl
VAR_DIR = os.environ.get("S2_VAR_DIR", "/var/apps/s2hwctl/var")
ETC_DIR = os.environ.get("S2_ETC_DIR", "/var/apps/s2hwctl/etc")
REF_DIR = os.environ.get("S2_REF_DIR", "/var/lib/s2-ref")   # 基础包参考库（版本探测用）
HEAL_ENGINE = os.environ.get("S2_HEAL_ENGINE", "/usr/local/sbin/s2-heal.sh")  # 自愈引擎（版本探测用）
UPD_DIR = os.path.join(VAR_DIR, "update")
STATUS_FILE = os.path.join(UPD_DIR, "status.json")
CACHE_FILE = os.path.join(UPD_DIR, "check.json")
JOBS_FILE = os.path.join(UPD_DIR, "job.json")
LOCK_DIR = os.path.join(UPD_DIR, "lock")
LOG_FILE = os.path.join(UPD_DIR, "apply.log")
CONF_FILE = os.path.join(ETC_DIR, "update.conf")
APPLY_PY = os.path.join(HERE, "s2update_apply.py")
VERSION_FILE = os.path.join(HERE, "VERSION")
APP_MANIFEST = "/var/apps/s2hwctl/manifest"
PUBKEY_FILE = os.environ.get("S2_UPDATE_PUBKEY", os.path.join(HERE, "s2update_pubkey.txt"))
SIG_ALG = "ed25519"
ALLOWED_TYPES = ("s2-base-pkg", "s2-heal")   # 系统载荷白名单：清单不能凭任意命令让设备执行

# 基线源地址（目录段 update/）。本版升级器读取后由 _v2_url 追加 -v2，
# 派生到新线目录 update-v2/；清单文件名均为 latest.json，新旧线文件名不变。
DEFAULT_URLS = [
    # 主源：Gitee 镜像仓库（国内直连快，GitHub→Gitee 自动 Pull 同步）
    "https://gitee.com/hapsunnie/wocyber-s2-thermal/raw/main/update/latest.json",
    # 备源：GitHub Release（跟随 latest 标签，附件名带目录前缀）
    "https://github.com/hapsunnie/wocyber-s2-thermal/releases/latest/download/latest.json",
]
# 版本线目录后缀：旧线 update/，本版升级器走新线 update-v2/
LINE_SUFFIX = "-v2"
CACHE_TTL = 6 * 3600
UA = "s2hwctl-updater/1.0 (+https://github.com/hapsunnie/wocyber-s2-thermal)"
MAX_MANIFEST = 256 * 1024
PROGRESS_STATES = ("downloading", "verifying", "extracting", "backing_up",
                   "applying", "restarting")


# ---------------------------------------------------------------- 基础工具
def _ensure_dir():
    os.makedirs(UPD_DIR, exist_ok=True)


def _read(path, default=""):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return default


def _write_atomic(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _v2_url(u):
    """基线源地址派生到新线目录：update → update-v2；GitHub 扁平附件补 update-v2/ 前缀。

    已带目录前缀的自定义源原样返回，不重复加后缀。
    """
    m = re.search(r"releases/latest/download/(.+)$", u)
    if m:
        tail = m.group(1)
        if tail == "latest.json":
            return u.replace("/download/latest.json",
                            "/download/update%s/latest.json" % LINE_SUFFIX)
        return u
    return re.sub(r"/update/latest\.json",
                  "/update%s/latest.json" % LINE_SUFFIX, u)


def _is_legacy_url(u):
    """识别旧版升级器线的源地址（遗留配置）。

    清单按版本线分级、文件名均为 latest.json：旧线在 update/，新线在 update-v2/。
    新升级器不允许被旧安装器写进 etc 的旧源拉回旧线 —— 命中旧线特征的地址剔除，
    过滤后一条不剩时回退包内内置默认（当前包所属线）。
    """
    m = re.search(r"releases/latest/download/(.+)$", u)
    if m:
        # GitHub 扁平附件：不带目录前缀的 latest.json 属旧线，带 update-v2/ 前缀属新线
        return m.group(1) == "latest.json"
    # Gitee raw：目录段为 update/（非 update-v2/）即旧线
    return bool(re.search(r"/update/latest\.json(?:\?|$)", u)) and "/update-v2/" not in u


def _load_conf():
    conf = {"urls": [_v2_url(u) for u in DEFAULT_URLS], "timeout": 4, "auto_check": 1}
    raw = _read(CONF_FILE)
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip().upper(), v.strip()
        if k == "UPDATE_URLS":
            urls = [u.strip() for u in re.split(r"[,\s]+", v) if u.strip()]
            urls = [u for u in urls if not _is_legacy_url(u)]
            if urls:
                conf["urls"] = urls
        elif k == "UPDATE_TIMEOUT":
            try:
                conf["timeout"] = max(2, min(15, int(v)))
            except ValueError:
                pass
        elif k == "AUTO_CHECK":
            conf["auto_check"] = 1 if v not in ("0", "false", "no", "off") else 0
    return conf


def local_version():
    v = _read(VERSION_FILE).strip()
    if v:
        return v
    m = re.search(r"^\s*version\s*=\s*([0-9][0-9A-Za-z.\-]*)", _read(APP_MANIFEST), re.M)
    return m.group(1) if m else "0.0.0"


def system_version():
    """基础包当前版本：从参考库里的安装器/参考库文件名反推（s2-base-pkg-1.0.8.run）。"""
    best = ""
    try:
        for f in os.listdir(REF_DIR):
            m = re.match(r"^s2-base-pkg-([0-9][0-9A-Za-z.\-]*)\.run$", f)
            if not m:
                m = re.match(r"^s2-ref-base-([0-9][0-9A-Za-z.\-]*)\.zip$", f)
            if m and (not best or _vtuple(m.group(1)) > _vtuple(best)):
                best = m.group(1)
    except Exception:
        pass
    return best


def heal_version():
    """自愈引擎当前版本：从 /usr/local/sbin/s2-heal.sh 头部「· 2.0.2 合一包」反推。"""
    try:
        head = _read(HEAL_ENGINE)[:2048]
        m = re.search(r"([0-9]+(?:\.[0-9]+)+)\s*合一包", head)
        return m.group(1) if m else ""
    except Exception:
        return ""


def heal_mode():
    """自愈当前档位：c（有 watch.path）/ b（base 单元含 shutdown.target）/ a / none。"""
    if os.path.isfile("/etc/systemd/system/s2-heal-watch.path"):
        return "c"
    u = "/etc/systemd/system/s2-heal-base.service"
    if os.path.isfile(u):
        try:
            return "b" if "shutdown.target" in _read(u) else "a"
        except Exception:
            return "a"
    return "none"


def _vtuple(v):
    out = []
    for part in re.split(r"[.\-+]", str(v)):
        m = re.match(r"^(\d+)", part)
        out.append(int(m.group(1)) if m else 0)
    while len(out) < 4:
        out.append(0)
    return tuple(out[:4])


def _newer(remote, current):
    return _vtuple(remote) > _vtuple(current)


def _http_get(url, timeout, maxsize):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "application/json,*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(maxsize + 1)
    if len(data) > maxsize:
        raise ValueError("响应超过 %d 字节" % maxsize)
    return data


# ---------------------------------------------------------------- 签名
def sig_payload(man):
    """被签名的字节：清单去掉 sig / sig_alg 后按 key 排序的紧凑 JSON。

    发布侧 build_update.py / sign_manifest.py 调同一个函数，保证两端字节完全一致。
    """
    d = {k: v for k, v in man.items() if k not in ("sig", "sig_alg")}
    return json.dumps(d, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def load_pubkey():
    """读内置公钥（hex 32 字节）。缺失或格式不对返回空串 → 只能应用层更新。"""
    try:
        with open(PUBKEY_FILE, "r", encoding="utf-8") as f:
            txt = f.read()
        txt = re.sub(r"^\s*#.*$", "", txt, flags=re.M)
        hx = re.sub(r"[^0-9a-fA-F]", "", txt)
        if len(hx) == 64:
            return bytes.fromhex(hx)
    except Exception:
        pass
    return ""


def verify_manifest(man, pub):
    """返回 (ok, 原因)。签名缺失 / 算法不符 / 验签失败都算不通过。"""
    if not man.get("sig"):
        return False, "清单缺少签名"
    if str(man.get("sig_alg") or SIG_ALG) != SIG_ALG:
        return False, "未知签名算法 %s" % man.get("sig_alg")
    try:
        sig = base64.b64decode(str(man["sig"]), validate=True)
    except Exception:
        return False, "签名不是合法 base64"
    try:
        if not ed25519.verify(sig_payload(man), sig, pub):
            return False, "清单签名校验失败"
    except Exception as e:
        return False, "清单验签异常：%s" % e
    return True, ""


def key_fingerprint(pub):
    """更新源公钥指纹（sha256 前 16 位 hex）：卡片上给用户核对「清单由哪把钥匙签的」。

    只做展示，不参与验签判定 —— 判据始终是 verify_manifest 的 ed25519 结果。
    """
    try:
        if not pub:
            return ""
        return hashlib.sha256(pub).hexdigest()[:16]
    except Exception:
        return ""


def trust_info(pub, signed=True, pkg_sha=""):
    """清单层信任信息：算法 + 公钥指纹 + 本次载荷 sha256 前 16 位。"""
    return {"alg": SIG_ALG, "key_fp": key_fingerprint(pub), "signed": bool(signed),
            "pkg_sha": str(pkg_sha or "")[:16]}


# ---------------------------------------------------------------- 状态
def read_status():
    try:
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="ascii") as f:
            return f.read().strip()
    except Exception:
        return ""


def clear_reboot_if_rebooted(st):
    """重启后「请自行重启后生效」自动消失：boot_id 与安装时不同，即说明已经重启过。

    判定只看 boot_id，不看时间——用户隔几个小时才重启，提示也必须消失。
    """
    if not isinstance(st, dict) or not st.get("reboot_required"):
        return st
    mark = str(st.get("reboot_mark") or "")
    cur = _boot_id()
    if not mark or not cur or mark == cur:
        return st
    st["reboot_required"] = False
    st["reboot_done"] = True
    msg = str(st.get("msg") or "")
    if "请自行重启后生效" in msg:
        st["msg"] = msg.replace("，请自行重启后生效", "（已重启生效）")
    try:      # 落盘清掉，避免下次读又冒出来
        _write_atomic(STATUS_FILE, json.dumps(st, ensure_ascii=False))
    except Exception:
        pass
    return st


def _running():
    st = read_status()
    if st.get("state") in PROGRESS_STATES:
        # 超过 30 分钟还停在中间态，视为上次异常中断
        if time.time() - float(st.get("ts", 0)) < 1800:
            return True
    try:
        if os.path.isdir(LOCK_DIR) and time.time() - os.path.getmtime(LOCK_DIR) > 1800:
            shutil.rmtree(LOCK_DIR, ignore_errors=True)
        return os.path.isdir(LOCK_DIR)
    except Exception:
        return False


# ---------------------------------------------------------------- 检查
def _payload_block(raw, base, kind, cur, signed=True):
    """清单里的一段系统载荷（system=基础包 / heal=自愈包）。无则返回 None。"""
    if not isinstance(raw, dict) or not raw.get("version"):
        return None
    latest = str(raw.get("version"))
    url = str(raw.get("url") or "")
    if url and not re.match(r"^https?://", url):
        url = urllib.parse.urljoin(base, url)
    blk = {
        "kind": str(raw.get("type") or kind),
        "current": cur,
        "latest": latest,
        "available": _newer(latest, cur),
        "notes": str(raw.get("notes") or ""),
        "size": int(raw.get("size") or 0),
        "sha256": str(raw.get("sha256") or "").lower(),
        "url": url,
        "mirrors": [urllib.parse.urljoin(base, u) if not re.match(r"^https?://", u) else u
                    for u in (raw.get("mirrors") or [])],
        "min_from": str(raw.get("min_from") or ""),
        "reboot": bool(raw.get("reboot", False)),
        "mode": str(raw.get("mode") or ""),
    }
    label = "系统补丁" if kind == "s2-base-pkg" else "自愈包"
    if blk["kind"] not in ALLOWED_TYPES:
        blk["available"] = False
        blk["rejected"] = True
        blk["msg"] = "未知载荷类型 %s，已拒绝（白名单：%s）" % (blk["kind"], "/".join(ALLOWED_TYPES))
        return blk
    if not signed:
        blk["available"] = False
        blk["rejected"] = True
        blk["msg"] = "清单未签名，已拒绝该系统载荷（只允许应用层更新）"
        return blk
    if not blk["sha256"] or not blk["url"]:
        blk["available"] = False
        blk["msg"] = "%s缺 url/sha256，已忽略" % label
        return blk
    if blk["min_from"] and cur and _vtuple(cur) < _vtuple(blk["min_from"]):
        blk["available"] = False
        blk["too_old"] = True
        blk["msg"] = "%s当前 %s 低于该包要求的最低版本 %s" % (label, cur, blk["min_from"])
    return blk


def _pkg_block(blk, base, default_kind):
    """清单里 base / patch 两段的规范化；缺字段返回 None。"""
    if not isinstance(blk, dict):
        return None
    u = str(blk.get("url") or "")
    if u and not re.match(r"^https?://", u):
        u = urllib.parse.urljoin(base, u)
    m = [_abs_url(x, base) for x in (blk.get("mirrors") or [])]
    if not u and not m:
        return None
    return {
        "kind": str(blk.get("kind") or default_kind),
        "version": str(blk.get("version") or ""),
        "min_base": str(blk.get("min_base") or ""),
        "size": int(blk.get("size") or 0),
        "sha256": str(blk.get("sha256") or "").lower(),
        "url": u or m[0],
        "mirrors": m,
    }


def _abs_url(u, base):
    return urllib.parse.urljoin(base, u) if u and not re.match(r"^https?://", u) else u


def three_of(ver):
    """取三段号，用于「tar.gz 不允许跨三段」的判定。"""
    parts = str(ver or "").strip().split(".")
    while len(parts) < 3:
        parts.append("0")
    return ".".join(parts[:3])


def _system_block(man, base, signed=True):
    return _payload_block(man.get("system"), base, "s2-base-pkg", system_version(), signed)


def _heal_block(man, base, signed=True):
    return _payload_block(man.get("heal"), base, "s2-heal", heal_version(), signed)


def _refresh_payloads(out):
    """缓存命中时也要把载荷的「当前版本」重新读一遍，避免升级后仍提示。"""
    for key, fn in (("system", system_version), ("heal", heal_version)):
        blk = out.get(key)
        if not isinstance(blk, dict) or not blk.get("latest"):
            continue
        if blk.get("rejected") or not out.get("signed"):
            blk["available"] = False          # 未签名/被拒的载荷永远不因缓存复活
            continue
        blk["current"] = fn()
        blk["available"] = _newer(blk["latest"], blk["current"]) and not blk.get("too_old")
    if any((out.get(k) or {}).get("available") and (out.get(k) or {}).get("reboot")
           for k in ("system", "heal")):
        out["reboot_after"] = True
    return out


def _empty_result(url, cur, note):
    """源可达但里面没有已发布的版本：这是「成功检查、没有新版本」，不是失败。"""
    out = {"ok": True, "enabled": True, "current": cur, "latest": "",
           "has_update": False, "notes": "", "published": "", "size": 0,
           "sha256": "", "url": "", "mirrors": [], "min_from": "", "force": False,
           "source": url, "signed": False, "msg": note,
           "checked": int(time.time()), "_ts": time.time()}
    try:
        _write_atomic(CACHE_FILE, json.dumps(out, ensure_ascii=False))
    except Exception:
        pass
    return out


def check(force=False, cached=False):
    _ensure_dir()
    cur = local_version()
    conf = _load_conf()

    # 只读缓存、绝不联网：给页面顶部的提示条用（页面打开时不该替用户联网）
    if cached:
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            return {"ok": False, "cached": True, "current": cur,
                    "has_update": False, "msg": "尚未检查过更新"}
        cache["cached"] = True
        latest = str(cache.get("latest") or "")
        cache["current"] = cur
        cache["has_update"] = bool(latest) and _newer(latest, cur)
        return _refresh_payloads(cache)

    if not force and conf.get("auto_check") == 0:
        return {"ok": True, "enabled": False, "current": cur,
                "has_update": False, "msg": "自动检查已关闭"}

    if not force:
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                cache = json.load(f)
            if time.time() - float(cache.get("_ts", 0)) < CACHE_TTL:
                cache["cached"] = True
                latest = str(cache.get("latest") or "")
                cache["current"] = cur
                cache["has_update"] = bool(latest) and _newer(latest, cur)
                return _refresh_payloads(cache)
        except Exception:
            pass

    errors = []
    pub = load_pubkey()
    for url in conf["urls"]:
        try:
            raw = _http_get(url, conf["timeout"], MAX_MANIFEST)
            # 网络已经通（拿到响应）就算「检查成功」：空 body / 非 JSON / 没有 version
            # 都只看作「源上暂时没有发布」，播成「未发现新版本」，不报检查失败。
            man = None
            if raw and raw.strip():
                try:
                    man = json.loads(raw.decode("utf-8"))
                except Exception:
                    man = None
            if not isinstance(man, dict) or not man.get("version"):
                return _empty_result(url, cur, "源上没有已发布的版本")
            signed = False
            if pub:
                ok_sign, why = verify_manifest(man, pub)
                if not ok_sign:
                    raise ValueError("%s（%s）" % (why, url))
                signed = True
            latest = str(man["version"])
            base = url.rsplit("/", 1)[0] + "/"

            def _abs(u):
                return urllib.parse.urljoin(base, u) if u and not re.match(r"^https?://", u) else u

            pkg = man.get("url") or ""
            pkg = _abs(pkg)
            # ---- 两段载荷（schema 3）：base=fpk 基座、patch=tar.gz 补丁 ----
            # 铁律：同一清单里两段并存 → 先装 fpk，装完再打补丁；
            # tar.gz 不允许跨三段号，patch.min_base 必须等于设备当前的前三段。
            base_blk = _pkg_block(man.get("base"), base, "fpk")
            patch_blk = _pkg_block(man.get("patch"), base, "tar.gz")
            # 顶层 version 是给不认识 base/patch 的老客户端看的（= fpk 基座版本）；
            # 新客户端要把补丁号也算进「最新」，否则 2.0.8 上会看不见 2.0.8.1。
            for _b in (base_blk, patch_blk):
                if _b and _b.get("version") and _newer(_b["version"], latest):
                    latest = _b["version"]
            cur3 = three_of(cur)
            need_base = bool(base_blk) and _vtuple(cur) < _vtuple(base_blk.get("version"))
            if need_base:
                first, kind = base_blk, "fpk"
            elif patch_blk:
                first, kind = patch_blk, "tar.gz"
            else:
                first, kind = None, str(man.get("kind") or "tar.gz")
            min_base = str((patch_blk or {}).get("min_base") or man.get("min_base") or "")
            if not need_base and kind == "tar.gz" and min_base and cur3 != min_base:
                # 设备还不在同一三段号上：不能让 tar.gz 硬跨三段
                out = {
                    "ok": True, "enabled": True, "current": cur, "latest": latest,
                    "has_update": True, "too_old": True,
                    "notes": ("tar.gz 补丁只适用于 %s，当前 %s 需先安装完整 fpk。\n"
                              % (min_base, cur)) + str(man.get("notes") or ""),
                    "published": str(man.get("published") or ""),
                    "size": int((patch_blk or man).get("size") or 0),
                    "sha256": str((patch_blk or man).get("sha256") or "").lower(),
                    "kind": "tar.gz", "url": (patch_blk or {}).get("url") or pkg, "mirrors": [],
                    "min_from": min_base, "force": bool(man.get("force")),
                    "source": url, "signed": signed, "checked": int(time.time()),
                    "_ts": time.time(), "base": None, "patch": None,
                }
                _write_atomic(CACHE_FILE, json.dumps(out, ensure_ascii=False))
                return out
            src_blk = first or man
            out = {
                "ok": True,
                "enabled": True,
                "current": cur,
                "latest": latest,
                "has_update": _newer(latest, cur),
                "notes": str(man.get("notes") or ""),
                "published": str(man.get("published") or ""),
                "size": int(src_blk.get("size") or 0),
                "sha256": str(src_blk.get("sha256") or "").lower(),
                # 载荷形态：fpk=整包交给应用中心安装（正规升级）；tar.gz=历史就地覆盖
                "kind": kind,
                "url": (src_blk.get("url") if first else pkg) or "",
                "mirrors": [_abs(u) for u in (src_blk.get("mirrors") or [])] if first else
                           [_abs(u) for u in (man.get("mirrors") or [])],
                "min_from": str(man.get("min_from") or ""),
                "min_base": min_base,
                # 先 fpk 后 tar.gz 时，patch 作为第二段交给执行器串接
                "base": base_blk if need_base else None,
                "patch": patch_blk if need_base else None,
                "force": bool(man.get("force")),
                "source": url,
                "signed": signed,
                "checked": int(time.time()),
                "_ts": time.time(),
            }
            # 清单层信任信息：卡片上显示「已验签 + 公钥指纹 + 本次载荷 sha256 前 16 位」。
            # 老的缓存里没有这段，卡片按缺失处理即可，不影响任何判定。
            out["trust"] = trust_info(pub, signed, out.get("sha256"))
            if out["min_from"] and _vtuple(cur) < _vtuple(out["min_from"]):
                out["has_update"] = True
                out["too_old"] = True
                out["notes"] = ("当前版本 %s 低于在线更新支持的最低版本 %s，"
                                "请先安装一次完整 fpk。\n" % (cur, out["min_from"])) + out["notes"]
            if not out["sha256"] or not out["url"]:
                # 只有版本号没有包：当作「源上还没发可下载的包」，仍算检查成功
                out["has_update"] = False
                out["msg"] = "源上暂无可用更新包"
            sysblk = _system_block(man, base, signed)
            if sysblk:
                out["system"] = sysblk
            healblk = _heal_block(man, base, signed)
            if healblk:
                out["heal"] = healblk
            for k in ("system", "heal"):
                blk2 = out.get(k) or {}
                if blk2.get("available") and blk2.get("reboot"):
                    out["reboot_after"] = True
            _write_atomic(CACHE_FILE, json.dumps(out, ensure_ascii=False))
            return out
        except Exception as e:
            errors.append("%s: %s" % (url, e))
            continue

    brief = ""
    for e in errors:
        m = re.search(r"(HTTP Error \d+[^,)]*|timed out|Timeout|timed out after"
                      r"|Name or service not known|Connection refused"
                      r"|CERTIFICATE_VERIFY_FAILED|404|403|500)", e)
        if m:
            brief = m.group(1)
            break
    out = {"ok": False, "enabled": True, "current": cur, "has_update": False,
           "msg": "检查更新失败：%s" % (brief or "网络或镜像不可达"),
           "errors": errors, "checked": int(time.time())}
    # 失败也落盘：卡片靠它显示「上次检查失败 + 原因」，10 分钟后自动允许重试
    # （_ts 前移，等于把这条失败缓存的寿命压到 10 分钟）
    try:
        cache_out = dict(out)
        cache_out["_ts"] = time.time() - max(0, CACHE_TTL - 600)
        _write_atomic(CACHE_FILE, json.dumps(cache_out, ensure_ascii=False))
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- 应用
def start_update(body):
    _ensure_dir()
    if _running():
        return {"ok": False, "msg": "已有更新正在进行"}
    if str(body.get("confirm") or "").upper() != "UPDATE":
        return {"ok": False, "msg": "需要确认码 UPDATE"}

    info = check(force=True)
    if not info.get("ok"):
        return {"ok": False, "msg": "检查更新失败（网络或镜像不可达）", "check": info}

    sysblk = info.get("system") or {}
    healblk = info.get("heal") or {}
    app_ok = bool(info.get("has_update")) and not info.get("too_old")
    sys_ok = bool(sysblk.get("available")) and not sysblk.get("too_old")
    heal_ok = bool(healblk.get("available")) and not healblk.get("too_old")
    # 只装某一段（卡片三块各自的「更新」按钮）；"all"/空 = 全部可用的都装
    only = str(body.get("only") or "").strip()
    if only in ("app", "system", "heal"):
        app_ok = app_ok and only == "app"
        sys_ok = sys_ok and only == "system"
        heal_ok = heal_ok and only == "heal"
    # fpk 整包升级会把本进程一并停掉，不能与基础包/自愈包同批（apply 侧也有兜底拒绝）
    if info.get("kind") == "fpk":
        sys_ok = heal_ok = False
    if not app_ok and not sys_ok and not heal_ok:
        return {"ok": False, "msg": "没有可用的新版本", "check": info}
    if app_ok and str(body.get("version") or info.get("latest")) != info.get("latest"):
        return {"ok": False, "msg": "版本已变化，请刷新后重试", "check": info}
    if sys_ok and body.get("system_version") and \
            str(body.get("system_version")) != str(sysblk.get("latest")):
        return {"ok": False, "msg": "系统补丁版本已变化，请刷新后重试", "check": info}
    if heal_ok and body.get("heal_version") and \
            str(body.get("heal_version")) != str(healblk.get("latest")):
        return {"ok": False, "msg": "自愈包版本已变化，请刷新后重试", "check": info}

    job = {"version": info.get("current"), "from": info.get("current"),
           "root": APP_ROOT, "var": VAR_DIR, "etc": ETC_DIR,
           "signed": bool(info.get("signed")),
           "app": None, "system": None, "heal": None, "patch": None}
    if app_ok:
        base_blk = info.get("base") or None
        patch_blk = info.get("patch") or None
        job["app"] = {
            "version": (base_blk or {}).get("version") or info["latest"],
            "kind": info.get("kind") or "tar.gz",
            "sha256": info["sha256"],
            "size": info.get("size") or 0,
            "urls": [info["url"]] + list(info.get("mirrors") or []),
            # 应用中心清单盖章时要把这一版的说明写进 changelog 首条
            "notes": info.get("notes") or "",
        }
        job["version"] = info["latest"]
        # 两段并存：fpk 装完后由脱离单元接着打这段 tar.gz（顺序不可颠倒）
        if base_blk and patch_blk:
            if str(patch_blk.get("min_base") or "") not in ("", three_of(base_blk.get("version"))):
                return {"ok": False, "msg": "清单里补丁与基础包三段号不一致，拒绝执行",
                        "check": info}
            job["patch"] = {
                "version": patch_blk.get("version"),
                "kind": "tar.gz",
                "sha256": patch_blk.get("sha256"),
                "size": patch_blk.get("size") or 0,
                "urls": [patch_blk["url"]] + list(patch_blk.get("mirrors") or []),
            }
    if sys_ok:
        job["system"] = {
            "kind": sysblk.get("kind") or "s2-base-pkg",
            "version": sysblk["latest"],
            "current": sysblk.get("current") or "",
            "sha256": sysblk["sha256"],
            "size": sysblk.get("size") or 0,
            "urls": [sysblk["url"]] + list(sysblk.get("mirrors") or []),
            "reboot": bool(sysblk.get("reboot")),
        }
    if heal_ok:
        job["heal"] = {
            "kind": healblk.get("kind") or "s2-heal",
            "version": healblk["latest"],
            "current": healblk.get("current") or "",
            "mode": healblk.get("mode") or "",
            "sha256": healblk["sha256"],
            "size": healblk.get("size") or 0,
            "urls": [healblk["url"]] + list(healblk.get("mirrors") or []),
            "reboot": bool(healblk.get("reboot")),
        }
    _write_atomic(JOBS_FILE, json.dumps(job, ensure_ascii=False))
    try:
        os.makedirs(LOCK_DIR, exist_ok=True)
    except FileExistsError:
        return {"ok": False, "msg": "已有更新正在进行"}

    _write_atomic(STATUS_FILE, json.dumps({
        "state": "starting", "msg": "准备更新", "pct": 0,
        "version": job["version"], "from": job["from"], "ts": time.time(),
        "has_system": bool(job["system"]), "has_heal": bool(job["heal"]),
    }, ensure_ascii=False))

    py = sys.executable or shutil.which("python3") or "/usr/bin/python3"
    try:
        logf = open(LOG_FILE, "ab")
        subprocess.Popen([py, APPLY_PY, JOBS_FILE], cwd=HERE,
                         stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                         start_new_session=True, close_fds=True)
    except Exception as e:
        shutil.rmtree(LOCK_DIR, ignore_errors=True)
        return {"ok": False, "msg": "启动更新进程失败：%s" % e}
    return {"ok": True, "msg": "已开始更新到 v%s" % job["version"],
            "version": job["version"], "system": bool(job["system"]),
            "heal": bool(job["heal"])}


# ---------------------------------------------------------------- HTTP 路由
def handle_get(handler, path):
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
    if path == "/api/update/check":
        qs2 = qs
        force = str((qs2.get("force") or ["0"])[0]).lower() in ("1", "true", "yes")
        cached = str((qs2.get("cached") or ["0"])[0]).lower() in ("1", "true", "yes")
        return check(force=force, cached=cached)
    if path == "/api/update/status":
        st = read_status()
        st["running"] = _running()
        st["current"] = local_version()
        clear_reboot_if_rebooted(st)
        return {"ok": True, "data": st}
    return {"ok": False, "msg": "未知接口"}


def handle_post(handler, path, body):
    if path == "/api/update/apply":
        return start_update(body or {})
    if path == "/api/update/reboot":
        return reboot(body or {})
    return {"ok": False, "msg": "未知接口"}


def reboot(body):
    """系统补丁落地后由用户显式点击触发；必须带确认码，绝不静默重启。"""
    if str(body.get("confirm") or "").upper() != "REBOOT":
        return {"ok": False, "msg": "需要确认码 REBOOT"}
    st = clear_reboot_if_rebooted(read_status())
    if st.get("state") in PROGRESS_STATES:
        return {"ok": False, "msg": "更新尚未结束，不能重启"}
    if not st.get("reboot_required"):
        return {"ok": False, "msg": "当前没有待生效的系统补丁"}
    try:
        subprocess.Popen(["bash", "-c", "sleep 2; systemctl reboot"],
                         stdin=subprocess.DEVNULL, start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return {"ok": False, "msg": "重启命令下发失败：%s" % e}
    return {"ok": True, "msg": "设备将在 2 秒后重启"}
