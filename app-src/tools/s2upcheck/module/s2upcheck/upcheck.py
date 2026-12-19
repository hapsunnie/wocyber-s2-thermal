#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
s2upcheck —— 「在线更新」补丁模块 0.2.0（硬件管家 2.0.5 的更新通道验证件）

模块契约（hwctl.op_patch / patch_view）：
    SCRIPT status           只读，输出多行状态文本（<15s，禁联网）
    SCRIPT status-static    只读，输出静态记录：上次升级、回滚点
    SCRIPT upgrade          「启用」→ 检查 → 派后台 worker 真升级（<30s 返回）
    SCRIPT rollback         「停用」→ 有本次升级的回滚点才还原，否则只说明（幂等）

worker 负责：下载 → sha256 → 解包 → py_compile 预检 → tar 备份 → rsync 覆盖 →
重启应用 → 探活 25s → 成功写 applied.json + CONF 标记，失败 tar 还原并重起。

与管家代码零耦合：只读 update.conf、只碰 server/agent/power/ui（整目录替换）与
scripts/cards/modules（增量），etc/ 与 /vol1 数据盘一律不碰。
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ed25519                                   # noqa: E402

APP = os.environ.get("S2_APP_ROOT", "/vol1/@appcenter/s2hwctl")
APPSYS = os.environ.get("S2_APP_SYS", "/var/apps/s2hwctl")
ETC = os.environ.get("S2_APP_ETC", os.path.join(APPSYS, "etc"))
WORK = os.environ.get("S2_UPCHECK_DIR", "/var/lib/s2upcheck")
STATE = os.path.join(WORK, "state.json")
LAST = os.path.join(WORK, "last.json")
APPLIED = os.path.join(WORK, "applied.json")
LOG = os.path.join(WORK, "worker.log")
JOB = os.path.join(WORK, "job.json")
MINE = os.path.join(WORK, "mine.tar.gz")
STAGE = os.path.join(WORK, "stage")
MARKER = os.environ.get("S2_UPCHECK_MARK", os.path.join(WORK, "applied"))

PUBKEY = "0b7bdbce68b168b21a86d8957611199d6e3d9f48e731795c699d1a18520f2be8"
DEFAULT_URLS = ("https://gitee.com/hapsunnie/wocyber-s2-thermal/raw/main/update/latest.json,"
                "https://github.com/hapsunnie/wocyber-s2-thermal/releases/latest/download/latest.json")
CODE_REPLACE = ("server", "agent", "power", "ui")
CODE_MERGE = ("scripts", "cards", "modules")
UA = "s2upcheck-module/0.2.0"
MAX_MANIFEST = 256 * 1024


def now():
    return time.strftime("%F %T")


def read(path, default=""):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return default


def jread(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else (default if default is not None else {})
    except Exception:
        return default if default is not None else {}


def jwrite(path, d):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, path)


def load_conf():
    urls, timeout = [], 4
    for line in read(os.path.join(ETC, "update.conf")).splitlines():
        line = line.strip()
        if line.startswith("UPDATE_URLS="):
            urls = [u.strip() for u in line.split("=", 1)[1].split(",") if u.strip()]
        elif line.startswith("UPDATE_TIMEOUT="):
            m = re.match(r"\d+", line.split("=", 1)[1])
            if m:
                timeout = max(2, min(12, int(m.group(0))))
    return urls or [u for u in DEFAULT_URLS.split(",") if u], timeout


def local_version():
    """当前版本，唯一真源是 appcenter 的 manifest（真机上 /var/apps/s2hwctl/manifest
    的 `version =`，代码目录里没有 VERSION 文件）。顺序：
       ① 本模块的升级记录（且回滚标记还在）——升级后 manifest 不会跟着变，不看它就会
          永远提示"可升级"；
       ② manifest 的 version；
       ③ 代码目录 server/VERSION（我们自己升级时落的那份，仅供交叉核对）。
    """
    ap = jread(APPLIED)
    if ap.get("version") and os.path.exists(MARKER):
        return str(ap["version"])
    for p in (os.path.join(APPSYS, "manifest"), os.path.join(APP, "manifest")):
        for line in read(p).splitlines():
            m = re.match(r"^\s*version\s*=\s*(\S+)", line)
            if m:
                return m.group(1)
    return read(os.path.join(APP, "server", "VERSION")).strip() or "0.0.0"


def vtuple(v):
    out = []
    for part in re.split(r"[.\-+]", str(v)):
        m = re.match(r"^(\d+)", part)
        out.append(int(m.group(1)) if m else 0)
    while len(out) < 4:
        out.append(0)
    return tuple(out[:4])


def sig_payload(man):
    d = {k: v for k, v in man.items() if k not in ("sig", "sig_alg")}
    return json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def verify_sig(man):
    if not man.get("sig"):
        return False, "清单缺少签名"
    try:
        import base64
        sig = base64.b64decode(str(man["sig"]), validate=True)
    except Exception:
        return False, "签名不是合法 base64"
    try:
        if not ed25519.verify(sig_payload(man), sig, bytes.fromhex(PUBKEY)):
            return False, "签名校验失败"
    except Exception as e:
        return False, "验签异常：%s" % e
    return True, ""


def http_get(url, timeout, limit):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError("响应过大")
    return data


# ---------------------------------------------------------------- 检查
def do_check(url_override=""):
    urls, timeout = load_conf()
    if url_override:
        urls = [url_override]
    errors = []
    for url in urls:
        try:
            if url.startswith("file://") or os.path.isfile(url):
                path = url[7:] if url.startswith("file://") else url
                if os.name == "nt" and re.match(r"^/[A-Za-z]:", path):
                    path = path[1:]
                raw = open(path, "rb").read(MAX_MANIFEST)
            else:
                raw = http_get(url, timeout, MAX_MANIFEST)
            man = json.loads(raw.decode("utf-8"))
            if not isinstance(man, dict) or not man.get("version"):
                raise ValueError("清单缺少 version")
            ok, why = verify_sig(man)
            if not ok:
                raise ValueError(why)
            cur = local_version()
            base = url.rsplit("/", 1)[0] + "/" if "/" in url else ""
            pkg = man.get("url") or ""
            if pkg and not re.match(r"^https?://", pkg) and not os.path.isfile(pkg):
                pkg = base + pkg
            res = {"ok": True, "current": cur, "latest": str(man["version"]),
                   "has_update": vtuple(man["version"]) > vtuple(cur),
                   "notes": str(man.get("notes") or ""),
                   "published": str(man.get("published") or ""),
                   "size": int(man.get("size") or 0),
                   "sha256": str(man.get("sha256") or "").lower(),
                   "url": pkg, "source": url, "checked": now()}
            jwrite(LAST, res)
            return res
        except Exception as e:
            errors.append("%s: %s" % (url, e))
    res = {"ok": False, "msg": "；".join(errors)[:200], "checked": now()}
    jwrite(LAST, res)
    return res


# ---------------------------------------------------------------- 状态文本
def running():
    st = jread(STATE)
    if st.get("state") not in ("queued", "downloading", "verifying", "extracting",
                               "precheck", "backing_up", "applying", "restarting"):
        return False
    try:
        return bool(st.get("pid")) and os.path.exists("/proc/%d" % int(st["pid"]))
    except Exception:
        return False


def cmd_status():
    cur = local_version()
    last = jread(LAST)
    st = jread(STATE)
    out = ["当前 v%s" % cur]
    if last.get("ok"):
        out.append("最新 v%s%s · 签名通过" % (
            last.get("latest", "?"),
            "" if last.get("has_update") else "（已是最新）"))
        out.append("检查于 %s" % str(last.get("checked", ""))[5:])
    elif last.get("msg"):
        out.append("上次检查失败：%s" % str(last["msg"])[:80])
    else:
        out.append("尚未检查过更新源")
    if st.get("state"):
        out.append("任务 %s %s%% %s" % (st.get("state"), int(float(st.get("pct") or 0)),
                                       str(st.get("msg") or "")[:60]))
    ap = jread(APPLIED)
    if ap.get("version"):
        out.append("上次升级 v%s→v%s，可点「停用」回滚" % (ap.get("from", "?"), ap["version"]))
    return "\n".join(out)[:300]


def cmd_status_static():
    ap = jread(APPLIED)
    if not ap.get("version"):
        return "尚未通过本模块升级过（没有回滚点）"
    bks = sorted([f for f in os.listdir(WORK) if f.startswith("backup-") and f.endswith(".tar.gz")]) \
        if os.path.isdir(WORK) else []
    out = ["上次升级 %s：v%s → v%s" % (ap.get("ts", "?"), ap.get("from", "?"), ap.get("version")),
           "回滚点 %d 个%s" % (len(bks), ("，最近 " + bks[-1]) if bks else "")]
    if not os.path.exists(MARKER):
        out.append("回滚标记已清（当前版本不再是升级结果）")
    return "\n".join(out)[:300]


# ---------------------------------------------------------------- 预览/落地
def diff_tree(stage):
    added = changed = removed = 0
    samples = []
    for d in CODE_REPLACE + CODE_MERGE:
        src = os.path.join(stage, d)
        if not os.path.isdir(src):
            continue
        for root, _, files in os.walk(src):
            for f in files:
                s = os.path.join(root, f)
                rel = os.path.relpath(s, stage)
                t = os.path.join(APP, rel)
                if not os.path.isfile(t):
                    added += 1
                    if len(samples) < 6:
                        samples.append("+ " + rel)
                elif open(s, "rb").read() != open(t, "rb").read():
                    changed += 1
                    if len(samples) < 6:
                        samples.append("~ " + rel)
    for d in CODE_REPLACE:
        dst = os.path.join(APP, d)
        if not os.path.isdir(dst):
            continue
        for root, _, files in os.walk(dst):
            for f in files:
                rel = os.path.relpath(os.path.join(root, f), APP)
                if not os.path.isfile(os.path.join(stage, rel)):
                    removed += 1
                    if len(samples) < 6:
                        samples.append("- " + rel)
    return {"added": added, "changed": changed, "removed": removed, "samples": samples}


def app_port():
    for line in read(os.path.join(ETC, "settings.conf")).splitlines():
        m = re.match(r"^\s*PORT\s*=\s*(\d+)", line)
        if m:
            return int(m.group(1))
    return 18899


def app_alive(seconds=25):
    url = "http://127.0.0.1:%d/api/cards" % app_port()
    end = time.time() + seconds
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1)
    return False


def restart_app():
    for cmd in (os.path.join(APPSYS, "cmd", "main"), os.path.join(APP, "cmd", "main")):
        if os.path.isfile(cmd):
            subprocess.run(["bash", cmd, "stop"], capture_output=True, timeout=120)
            time.sleep(1)
            subprocess.run(["bash", cmd, "start"], capture_output=True, timeout=120)
            return True
    return False


# ---------------------------------------------------------------- worker
def log(msg):
    line = "[%s] %s" % (now(), msg)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def st(state, msg="", pct=None, **extra):
    d = jread(STATE)
    d.update({"state": state, "msg": msg, "ts": now()})
    if pct is not None:
        d["pct"] = round(float(pct), 1)
    d.update(extra)
    jwrite(STATE, d)
    log("状态=%s %s%s" % (state, msg, "" if pct is None else " (%.0f%%)" % pct))


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def worker():
    job = jread(JOB)
    os.makedirs(WORK, exist_ok=True)
    try:
        st("downloading", "下载更新包", 2, pid=os.getpid(), apply=True)
        url, want = job["url"], job["sha256"]
        if re.match(r"^https?://", url):
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            src = urllib.request.urlopen(req, timeout=30)
            total = int(src.headers.get("Content-Length") or 0)
        else:
            src = open(url, "rb")
            total = os.path.getsize(url)
        with src, open(MINE, "wb") as out:
            got = 0
            while True:
                buf = src.read(256 * 1024)
                if not buf:
                    break
                out.write(buf)
                got += len(buf)
                if total:
                    st("downloading", "下载 %d/%d KB" % (got // 1024, total // 1024),
                       2 + 18.0 * got / total)
        got_size = os.path.getsize(MINE)
        if got_size < 128:
            raise RuntimeError("下载内容过小（%d B）" % got_size)
        log("下载完成：%d 字节" % got_size)

        st("verifying", "校验 sha256", 22)
        got_sha = sha256_of(MINE)
        if not want or got_sha != want:
            raise RuntimeError("sha256 不匹配（期望 %s，实际 %s）"
                               % ((want or "?")[:16], got_sha[:16]))
        log("sha256 通过：%s" % got_sha)

        st("extracting", "解包", 28)
        if os.path.isdir(STAGE):
            shutil.rmtree(STAGE, ignore_errors=True)
        os.makedirs(STAGE)
        with tarfile.open(MINE, "r:gz") as tf:
            members = tf.getmembers()
            for m in members:
                name = m.name.lstrip("./")
                if name.startswith("/") or ".." in name.split("/"):
                    raise RuntimeError("包内路径非法：%s" % m.name)
                if not (m.isreg() or m.isdir()):
                    raise RuntimeError("包内含链接或特殊文件：%s" % m.name)
            try:
                tf.extractall(STAGE, members=members, filter="data")
            except TypeError:
                tf.extractall(STAGE, members=members)
        if not os.path.isfile(os.path.join(STAGE, "server", "server.py")):
            raise RuntimeError("包结构不对：缺少 server/server.py")

        st("precheck", "语法预检", 36)
        pys = []
        for d in ("server", "agent", "power"):
            for r, _, fs in os.walk(os.path.join(STAGE, d)):
                pys += [os.path.join(r, f) for f in fs if f.endswith(".py")]
        rc = subprocess.run([sys.executable, "-m", "py_compile"] + pys,
                            capture_output=True, text=True, timeout=180)
        if rc.returncode != 0:
            raise RuntimeError("预检失败：%s" % (rc.stderr or rc.stdout)[-300:])
        log("预检通过（%d 个 py）" % len(pys))

        dv = diff_tree(STAGE)
        log("差异：新增 %d / 修改 %d / 删除 %d" % (dv["added"], dv["changed"], dv["removed"]))
        st("precheck", "预检通过：新增 %d / 修改 %d / 删除 %d"
           % (dv["added"], dv["changed"], dv["removed"]), 50, diff=dv)

        stamp = time.strftime("%Y%m%d-%H%M%S")
        bk = os.path.join(WORK, "backup-%s.tar.gz" % stamp)
        st("backing_up", "备份当前版本", 55, backup=bk)
        items = [d for d in CODE_REPLACE + CODE_MERGE if os.path.isdir(os.path.join(APP, d))]
        rc = subprocess.run(["tar", "czf", bk, "-C", APP] + items,
                            capture_output=True, text=True, timeout=300)
        if rc.returncode != 0:
            raise RuntimeError("备份失败：%s" % (rc.stderr or "")[-200:])

        st("applying", "写入新版本", 65)
        for d in CODE_REPLACE:
            src, dst = os.path.join(STAGE, d), os.path.join(APP, d)
            if not os.path.isdir(src):
                continue
            os.makedirs(dst, exist_ok=True)
            rc = subprocess.run(["rsync", "-a", "--delete", "--exclude=__pycache__",
                                 "--exclude=*.pyc", src + "/", dst + "/"],
                                capture_output=True, text=True, timeout=300)
            if rc.returncode != 0:
                raise RuntimeError("写入 %s 失败：%s" % (d, rc.stderr[-200:]))
        for d in CODE_MERGE:
            src, dst = os.path.join(STAGE, d), os.path.join(APP, d)
            if not os.path.isdir(src):
                continue
            os.makedirs(dst, exist_ok=True)
            rc = subprocess.run(["rsync", "-a", src + "/", dst + "/"],
                                capture_output=True, text=True, timeout=300)
            if rc.returncode != 0:
                raise RuntimeError("写入 %s 失败：%s" % (d, rc.stderr[-200:]))
        v = os.path.join(STAGE, "server", "VERSION")
        if os.path.isfile(v):
            shutil.copy2(v, os.path.join(APP, "server", "VERSION"))

        st("restarting", "重启应用", 80)
        restart_app()
        if not app_alive(25):
            raise RuntimeError("重启后服务未响应")

        with open(MARKER, "w", encoding="utf-8") as f:
            f.write("%s\n" % job.get("version"))
        jwrite(APPLIED, {"version": job.get("version"), "from": job.get("from"),
                         "backup": bk, "ts": now()})
        st("done", "升级完成：v%s → v%s" % (job.get("from"), job.get("version")), 100,
           diff=dv, backup=bk, current=local_version())
    except Exception as e:
        err = " ".join(str(e).split())
        log("失败：%s" % err)
        bk = jread(STATE).get("backup") or ""
        if bk and os.path.isfile(bk):
            try:
                subprocess.run(["tar", "xzf", bk, "-C", APP], timeout=300)
                restart_app()
                app_alive(20)
                st("failed", "%s；已回滚到备份" % err, 0)
                return
            except Exception as e2:
                log("回滚失败：%r" % (e2,))
        st("failed", err + "；回滚失败，请重装 fpk", 0)
    finally:
        try:
            os.remove(MINE)
        except Exception:
            pass


# ---------------------------------------------------------------- 动作
def cmd_upgrade():
    if running():
        print("已有升级任务在进行，进度见状态行")
        return 0
    info = do_check()
    if not info.get("ok"):
        print("检查更新失败：%s" % str(info.get("msg"))[:150])
        return 1
    cur, latest = info["current"], info["latest"]
    if not info["has_update"]:
        print("已是最新版本 v%s，无需升级" % cur)
        return 0
    if not info.get("url") or not info.get("sha256"):
        print("清单缺包地址或 sha256，拒绝升级")
        return 1
    jwrite(JOB, {"url": info["url"], "sha256": info["sha256"], "version": latest,
                 "from": cur, "size": info.get("size") or 0, "ts": now()})
    jwrite(STATE, {"state": "queued", "msg": "排队中", "pct": 0.0, "ts": now(),
                   "version": latest, "from_": cur, "diff": {}})
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "worker"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, cwd=WORK)
    print("已派发升级：v%s → v%s（约 30~60 秒，页面会短暂断开，状态行自动刷新）" % (cur, latest))
    return 0


def cmd_rollback():
    ap = jread(APPLIED)
    cur = local_version()
    if not ap.get("version"):
        print("没有本模块的升级记录，无需回滚（当前 v%s）" % cur)
        return 0
    if ap["version"] != cur:
        print("当前 v%s 与升级记录 v%s 不一致，不动手（可能是别人升/降过）"
              % (cur, ap["version"]))
        return 0
    bk = ap.get("backup") or ""
    if not os.path.isfile(bk):
        print("回滚点已不在：%s" % bk)
        return 1
    rc = subprocess.run(["tar", "xzf", bk, "-C", APP], capture_output=True, text=True, timeout=300)
    if rc.returncode != 0:
        print("回滚解包失败：%s" % (rc.stderr or "")[-150:])
        return 1
    restart_app()
    ok = app_alive(25)
    try:
        os.remove(MARKER)
    except Exception:
        pass
    jwrite(APPLIED, {})
    jwrite(STATE, {"state": "rolled_back" if ok else "failed",
                   "msg": "已回滚到 v%s" % ap.get("from") if ok else "回滚后服务未响应",
                   "pct": 100 if ok else 0, "ts": now()})
    print(("已回滚到 v%s（备份 %s）" % (ap.get("from"), os.path.basename(bk))) if ok
          else "已还原文件但服务未起来，请到脚本窗口看 /var/lib/s2upcheck/worker.log")
    return 0 if ok else 1


def main():
    op = sys.argv[1] if len(sys.argv) > 1 else "status"
    if op == "status":
        print(cmd_status())
        return 0
    if op == "status-static":
        print(cmd_status_static())
        return 0
    if op == "upgrade":
        return cmd_upgrade()
    if op == "rollback":
        return cmd_rollback()
    if op == "check":
        print(json.dumps(do_check(sys.argv[2] if len(sys.argv) > 2 else ""), ensure_ascii=False))
        return 0
    if op == "worker":
        worker()
        return 0
    print("未知子命令：%s" % op)
    return 2


if __name__ == "__main__":
    sys.exit(main())
