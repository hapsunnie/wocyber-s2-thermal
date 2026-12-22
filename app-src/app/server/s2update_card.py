#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「在线更新」卡片的后端 —— 三线（基础包 / 自愈包 / 硬件管家）版本与更新动作。

    status    当前三段版本 + 远端版本 + 是否有更新 + 驻留检查服务状态
    enable    安装并启用每日检查（systemd timer），写 auto.enabled
    disable   停掉 timer（保留 unit 文件），删 auto.enabled
    check     立刻检查一次（跳过 6 小时缓存）
    update    {"target":"app|system|heal"} 派发对应那一段的更新
    cron      定时器入口：检查一次并在有更新时落 newver.json，供页面提示条用

只用标准库 + 同目录的 s2update.py / s2update_apply.py，不重复实现验签与下载。
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import s2update as U                     # noqa: E402

UNIT_DIR = os.environ.get("S2_UNIT_DIR", "/etc/systemd/system")
SVC = "s2hw-update-check.service"
TMR = "s2hw-update-check.timer"
ENABLED_FILE = os.path.join(U.UPD_DIR, "auto.enabled")
# 用户主动点过「停用」的凭据：安装器看到它就保持关闭；没有它就是默认开。
DISABLED_FILE = os.path.join(U.UPD_DIR, "auto.disabled")
NEWVER_FILE = os.path.join(U.UPD_DIR, "newver.json")


def _sh(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True,
                           text=True, timeout=timeout)
        return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def _active(unit):
    rc, out, _ = _sh(["systemctl", "is-active", unit])
    return out.strip()


def _isenabled(unit):
    rc, out, _ = _sh(["systemctl", "is-enabled", unit])
    return out.strip()


def _next_run():
    rc, out, _ = _sh(["systemctl", "show", TMR, "-p", "NextElapseUSecRealtime",
                      "--value"])
    if rc != 0 or not out.strip():
        return ""
    raw = out.strip()
    # 形如 "Sat 2026-12-20 12:00:00 CST" 或空；只取到秒
    return raw if len(raw) < 40 else raw[:40]


def _enabled():
    # 以 systemd 的真实状态为准（enabled 或 active 都算开着），auto.enabled 只是
    # 「用户曾经启用过」的痕迹，供重装后接回；不能反过来用它当唯一判据 ——
    # 一旦启用流程被打断（超时 / 关窗口），就会出现「实际已启用、界面显示未开启」。
    return _active(TMR) == "active" or _isenabled(TMR) == "enabled"


def _cache_state():
    """(有没有缓存, 上次检查是否成功, 距今秒数)。"""
    try:
        with open(U.CACHE_FILE, "r", encoding="utf-8") as f:
            c = json.load(f)
        return True, bool(c.get("ok")), max(0, time.time() - float(c.get("_ts") or 0))
    except Exception:
        return False, False, 0


def _spawn_check():
    """打开卡片时没缓存就在后台真查一次；30 秒内不重复拉，避免刷页面把源刷爆。

    去抖标记落 /run（tmpfs）：它只是"30 秒内别再拉"的瞬时凭据，重启/清理掉无所谓，
    没理由为它每半分钟在 eMMC 上写一笔（离线时卡片一开着就会一直触发）。
    """
    stamp = os.path.join(os.environ.get("S2_RUN_DIR", "/run/s2hwctl"), "check.launch")
    try:
        if time.time() - os.path.getmtime(stamp) < 30:
            return False
    except Exception:
        pass
    try:
        os.makedirs(os.path.dirname(stamp), exist_ok=True)
        with open(stamp, "w", encoding="utf-8") as f:
            f.write(str(int(time.time())))
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "check"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except Exception:
        return False


def _write_units():
    py = sys.executable or "/usr/bin/python3"
    app = U.APP_ROOT
    svc = """[Unit]
Description=S2 硬件管家 · 每日检查在线更新
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
Nice=10
ExecStart={py} {app}/server/s2update_card.py cron
""".format(py=py, app=app)
    tmr = """[Unit]
Description=S2 硬件管家 · 每 24 小时检查一次在线更新

[Timer]
OnBootSec=5min
OnUnitActiveSec=24h
Persistent=true
Unit={svc}

[Install]
WantedBy=timers.target
""".format(svc=SVC)
    os.makedirs(UNIT_DIR, exist_ok=True)
    for name, body in ((SVC, svc), (TMR, tmr)):
        p = os.path.join(UNIT_DIR, name)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, p)


def _remove_units():
    for name in (SVC, TMR):
        try:
            os.remove(os.path.join(UNIT_DIR, name))
        except Exception:
            pass


# ---------------------------------------------------------------- 视图
HUB_MANIFEST = os.environ.get("S2_HUB_MANIFEST", "/var/apps/s2hwctl/manifest")


def _hub_version():
    """应用中心列出的版本号（/var/apps/<app>/manifest 的 version 行）。

    在线升级成功后由 s2update_apply.update_manifest() 盖章；这里只读，
    用来在卡片上区分「应用中心版本」与「功能版本」。
    """
    try:
        with open(HUB_MANIFEST, "r", encoding="utf-8", errors="replace") as f:
            for ln in f:
                m = re.match(r"^\s*version\s*=\s*(\S+)", ln)
                if m:
                    return m.group(1)
    except Exception:
        pass
    return ""


def _install_result():
    """整包升级的结果（由脱离进程的安装单元写入 install-result.json）。

    只在它比 status.json 更新时才算数：这样「升级完成后固定显示已完成」不会一直挂着，
    下一次检查/更新重写 status.json 之后旧结果自然失效。
    """
    p = os.path.join(U.UPD_DIR, "install-result.json")
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        try:
            if os.path.getmtime(p) < os.path.getmtime(U.STATUS_FILE):
                return None
        except OSError:
            pass
        return d
    except Exception:
        return None


def _view(force=False):
    # 卡片一打开只读缓存（不联网），要联网就得点「立即检查」或等每日定时器
    info = U.check(force=True) if force else U.check(cached=True)
    cur = {"app": U.local_version(), "system": U.system_version(),
           "heal": U.heal_version(), "heal_mode": U.heal_mode()}
    def blk(key, latest, avail, extra=None):
        d = {"current": cur[key], "latest": latest or "", "available": bool(avail)}
        if extra:
            d.update(extra)
        return d
    remote = {
        "app": blk("app", info.get("latest") if info.get("ok") else "",
                   (info.get("ok") and info.get("has_update"))),
        "system": blk("system", (info.get("system") or {}).get("latest", ""),
                      (info.get("system") or {}).get("available")),
        "heal": blk("heal", (info.get("heal") or {}).get("latest", ""),
                    (info.get("heal") or {}).get("available")),
    }
    for k, src in (("system", info.get("system") or {}), ("heal", info.get("heal") or {})):
        remote[k]["note"] = src.get("notes") or src.get("msg") or ""
        if src.get("too_old"):
            remote[k]["too_old"] = True
        if src.get("mode"):
            remote[k]["mode"] = src["mode"]
    remote["app"]["note"] = info.get("notes") or info.get("msg") or ""
    if info.get("too_old"):
        remote["app"]["too_old"] = True
    checked = info.get("checked") or 0
    return {
        "ok": True,
        "enabled": _enabled(),
        "timer": {"installed": os.path.exists(os.path.join(UNIT_DIR, TMR)),
                  "active": _active(TMR), "next": _next_run()},
        "current": cur,
        "hub_version": _hub_version(),
        "remote": remote,
        "signed": bool(info.get("signed")),
        # 清单层信任信息（算法 / 公钥指纹 / 载荷 sha256 前 16 位）：卡片显示这一行
        "trust": info.get("trust") or {},
        "source": info.get("source") or "",
        "checked": time.strftime("%m-%d %H:%M", time.localtime(checked)) if checked else "",
        "check_ok": bool(info.get("ok")),
        "check_msg": info.get("msg") or "",
        "cached": bool(info.get("cached")),
        "checking": False,
        "job": _job_view(),
        "running": U._running(),
    }


def _job_view():
    """升级进度：整包升级到「交给应用中心」后本进程会消失，结果以 install-result.json 为准。"""
    job = U.read_status() or {}
    # from/ts 只记在 status.json 里：交给应用中心的那个进程会被整包安装杀掉，
    # install-result.json 里没有这两个字段，必须从这里补，否则卡片只能显示「v? → vX」
    frm = str(job.get("from") or "")
    ts = job.get("ts") or 0
    # 包签名信息只写在 status.json（解包时落盘），install-result 里没有，必须在这里带过去
    ps = job.get("pkg_sign") or {}
    ir = _install_result()
    if ir:
        if ir.get("ok"):
            return {"state": "done", "pct": 100,
                    "msg": "已升级到 v%s（应用中心安装完成）" % (ir.get("version") or "?"),
                    "version": ir.get("version") or "", "from": frm, "ts": ts,
                    "pkg_sign": ps, "install": ir}
        return {"state": "failed", "pct": 0,
                "msg": "应用中心安装失败（rc=%s），日志 %s" % (ir.get("rc"), ir.get("log") or ""),
                "version": ir.get("version") or "", "from": frm, "ts": ts,
                "pkg_sign": ps, "install": ir}
    return job


def cmd_status():
    """打开卡片：启用着就往后台真查一次；没启用就只报缓存，不联网。"""
    view = _view(force=False)
    have, ok, age = _cache_state()
    if view["enabled"] and (not have or (not ok and age > 600)):
        view["checking"] = _spawn_check() or True
    return {"ok": True, "data": view}


def cmd_check():
    return {"ok": True, "data": _view(force=True)}


def cmd_enable():
    if _enabled():
        return {"ok": True, "msg": "自动检查已经在运行", "data": _view(force=False)}
    try:
        _write_units()
    except Exception as e:
        return {"ok": False, "msg": "写入 systemd 单元失败：%s" % e}
    rc1, out1, err1 = _sh(["systemctl", "daemon-reload"], timeout=10)
    # 关键：绝不能用 `enable --now`。timer 带 Persistent=true + OnBootSec=5min，
    # 开机早过了 5 分钟 → enable --now 会立刻拉起 oneshot 服务并**等它跑完**，
    # 而那次 cron 要联网查源（数秒到十几秒）。卡片 run.sh 只有 20 秒硬上限，
    # 于是第一次点「启用」被截断 → 界面报失败、可 systemd 侧其实已经启用。
    # 因此拆成：enable（快）+ start --no-block（立即返回，检查在后台跑）。
    rc2, out2, err2 = _sh(["systemctl", "enable", TMR, "--no-block"], timeout=10)
    if rc1 != 0 or rc2 != 0:
        return {"ok": False, "msg": "启用失败：%s" % ((err1 or err2 or out1 or out2)[:200])}
    _sh(["systemctl", "start", TMR, "--no-block"], timeout=10)
    try:
        os.makedirs(U.UPD_DIR, exist_ok=True)
        try:
            os.remove(DISABLED_FILE)          # 启用即撤销"用户要求关闭"的标记
        except Exception:
            pass
        with open(ENABLED_FILE, "w", encoding="utf-8") as f:
            f.write(time.strftime("%F %T") + "\n")
    except Exception:
        pass
    # 开启后立刻在后台检一次，卡片马上能显示"是否有更新"
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "cron"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        pass
    return {"ok": True, "msg": "已启用：每 24 小时自动检查一次（开机 5 分钟后也检查一次）",
            "data": _view(force=False)}


def cmd_disable():
    _sh(["systemctl", "disable", "--now", TMR], timeout=15)
    try:
        os.remove(ENABLED_FILE)
    except Exception:
        pass
    # 留痕：用户是主动关的。此后重装 / 升级都不会再擅自把它开回来。
    try:
        os.makedirs(U.UPD_DIR, exist_ok=True)
        with open(DISABLED_FILE, "w", encoding="utf-8") as f:
            f.write(time.strftime("%F %T") + "\n")
    except Exception:
        pass
    return {"ok": True, "msg": "已停用自动检查（已下载的更新与三线版本状态不变）",
            "data": _view(force=False)}


def cmd_update(params):
    target = str(params.get("target") or "")
    if target not in ("app", "system", "heal"):
        return {"ok": False, "msg": "未知目标：%s" % target}
    r = U.start_update({"confirm": "UPDATE", "only": target})
    if not r.get("ok"):
        return {"ok": False, "msg": r.get("msg") or "启动更新失败"}
    return {"ok": True, "msg": r.get("msg") or "已开始更新", "data": _view(force=False)}


def cmd_cron():
    """定时器入口：检查一次；有更新时落 newver.json，给页面提示条读。"""
    info = U.check(force=True)
    try:
        os.makedirs(U.UPD_DIR, exist_ok=True)
        if info.get("ok") and (info.get("has_update")
                               or (info.get("system") or {}).get("available")
                               or (info.get("heal") or {}).get("available")):
            with open(NEWVER_FILE, "w", encoding="utf-8") as f:
                json.dump({"ts": int(time.time()),
                           "app": info.get("latest") if info.get("has_update") else "",
                           "system": (info.get("system") or {}).get("latest") or "",
                           "heal": (info.get("heal") or {}).get("latest") or ""},
                          f, ensure_ascii=False)
        elif os.path.exists(NEWVER_FILE):
            os.remove(NEWVER_FILE)
    except Exception:
        pass
    return {"ok": True, "msg": "检查完成"}


def main():
    op = sys.argv[1] if len(sys.argv) > 1 else "status"
    params = {}
    if len(sys.argv) > 2:
        try:
            params = json.loads(sys.argv[2])
        except Exception:
            params = {}
    fn = {"status": cmd_status, "check": cmd_check, "enable": cmd_enable,
          "disable": cmd_disable, "cron": cmd_cron}.get(op)
    if op == "update":
        out = cmd_update(params)
    elif fn:
        out = fn()
    else:
        out = {"ok": False, "msg": "未知 op：%s" % op}
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
