#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S2 硬件管家 —— 在线更新执行器（s2update_apply-1.2.2）

由 s2update.start_update() 以独立会话拉起。一个 job 里可以带三段，按顺序执行：

  app    应用层：download → sha256 → 解包 → py 预检 → tar 备份 → rsync → 守护更新
                 → 重启服务 → 25s 健康检查；任一环节失败回滚到备份并重启
  system 系统层（基础包 s2-base-pkg，承载 dtb / fnEnv fdtfile）：download → sha256
                 → 包体自验(--check) → 装前自检(--status) → 非交互安装(--apply)
                 → 装后自检(--status)；失败用参考库里上一版安装器 --apply 还原
  heal   自愈包（s2-heal-*.run，模式收敛引擎）：download → sha256 → 包体自验(--check)
                 → 备份自愈落点 → --mode=<当前档位> 收敛（清单可指定 mode）
                 → --status 挡回校验；失败用落点备份还原并回到原档位

边界：app 段只覆盖 server/agent/power/ui/scripts/cards/modules，不碰 etc/var；
      system 段只在基础包自己的清单范围内写，包体自带逐文件备份到
      /var/lib/s2-ref/backup/<ts>/；heal 段只写 /usr/local/sbin/s2-heal.sh 与
      /etc/systemd/system/s2-heal-*，本程序在收敛前把这几项整体打 tar 备份。
"""

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.request

UA = "s2hwctl-updater/1.1"
CHUNK = 256 * 1024
MAX_PKG = 200 * 1024 * 1024
CODE_DIRS_DELETE = ("server", "agent", "power", "ui")
CODE_DIRS_KEEP = ("scripts", "cards", "modules")
APP_PCT = (0, 70)          # app 段占的进度区间
SYS_PCT = (70, 85)         # 基础包（含 dtb/fdtfile）
HEAL_PCT = (85, 100)       # 自愈包（模式收敛）
HEAL_ENGINE = "/usr/local/sbin/s2-heal.sh"
HEAL_UNIT_GLOB_DIR = "/etc/systemd/system"
APP_CENTER_CLI = os.environ.get("S2_APPCENTER_CLI", "/usr/trim/bin/appcenter-cli")

# 脱离应用进程执行的安装脚本：应用中心 stop→uninstall 时会把 s2hwctl 的整个 cgroup 收走，
# 所以这段必须活在独立单元里。它自己把结果写回 install-result.json，供升级回来后的卡片读。
FPK_INSTALL_SH = r'''#!/bin/bash
# S2 硬件管家 —— 整包升级执行段（由 s2update_apply.py 生成，独立 systemd 单元运行）
# 顺序铁律：先装 fpk（本段主体），装完若清单还挂了 tar.gz 补丁，再由本段串接补丁。
set -u
DIR="$1"; ENVF="$2"; VOL="$3"; LOG="$4"; RES="$5"; VER="$6"; PJOB="${7:-}"; PVER="${8:-}"
: > "$LOG"
exec >>"$LOG" 2>&1
echo "== $(date '+%F %T') 交给应用中心安装 v$VER"
echo "== 目录 $DIR  卷 $VOL  目标版本 $VER"
"__CLI__" install-local -d "$DIR" -e "$ENVF" -v "$VOL"
rc=$?
echo "== install-local rc=$rc"
code=""
got=""
ok=0
for i in $(seq 1 150); do
  got="$(tr -d '[:space:]' < /vol1/@appcenter/s2hwctl/server/VERSION 2>/dev/null)"
  code="$(curl -fsS -m 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:__PORT__/" 2>/dev/null)"
  if [ "$got" = "$VER" ] && [ "$code" = "200" ]; then ok=1; break; fi
  sleep 2
done
echo "== $(date '+%F %T') 基础包装完 ok=$ok 版本=$got http=$code"
# ---- 第二段：tar.gz 补丁（只允许同三段号，清单已在上游校验）----
if [ "$ok" = "1" ] && [ -n "$PJOB" ] && [ -f "$PJOB" ]; then
  echo "== $(date '+%F %T') 开始应用补丁 v$PVER"
  python3 /vol1/@appcenter/s2hwctl/server/s2update_apply.py "$PJOB"
  prc=$?
  pgot="$(tr -d '[:space:]' < /vol1/@appcenter/s2hwctl/server/VERSION 2>/dev/null)"
  echo "== $(date '+%F %T') 补丁结束 rc=$prc 版本=$pgot"
  if [ "$pgot" = "$PVER" ]; then
    got="$pgot"
  else
    ok=0; code="patch:$prc"
  fi
fi
cat > "$RES" <<JSON
{"ok":$ok,"rc":$rc,"version":"$got","want":"${PVER:-$VER}","http":"$code","at":"$(date '+%F %T')","log":"$LOG"}
JSON
[ "$ok" = "1" ] && rm -rf "$DIR"
exit 0
'''
DAEMON_BIN = os.environ.get("S2_DAEMON_BIN", "/usr/local/bin/s2hw-daemon.py")
DAEMON_UNIT = os.environ.get("S2_DAEMON_UNIT", "/etc/systemd/system/s2hw-daemon.service")
# 应用中心的生命周期回调不在 @appcenter 目录里，而在 /var/apps/<app>/cmd/。
# 在线升级要一并更新它们（卸载清理、重装接回 timer 都靠这两个文件），所以单独一个落点。
# 真正写它们的是 server/s2post.py（升级后的新代码执行），这里只留着回滚时用。
# S2_APP_CMD 给的是 cmd/main 文件路径（不是目录），必须取 dirname 再用。
def _cmd_dir():
    v = (os.environ.get("S2_APP_CMD") or "").strip()
    if v:
        d = os.path.dirname(v.rstrip("/"))
        if os.path.basename(d) == "cmd":
            return d
    return "/var/apps/s2hwctl/cmd"


APP_CMD_DIR = _cmd_dir()
CMD_FILES = ("install_callback", "uninstall_callback")   # 白名单：只允许这两个


def now():
    return time.strftime("%F %T")


def _vtuple(v):
    out = []
    for part in re.split(r"[.\-+]", str(v)):
        m = re.match(r"^(\d+)", part)
        out.append(int(m.group(1)) if m else 0)
    while len(out) < 4:
        out.append(0)
    return tuple(out[:4])


class Runner:
    def __init__(self, job):
        self.job = job
        self.app = job.get("app") or None
        self.sys = job.get("system") or None
        self.heal = job.get("heal") or None
        self.root = job["root"]
        self.var = job["var"]
        self.etc = job["etc"]
        self.phase = "app" if self.app else ("system" if self.sys else "heal")
        self.upd = os.path.join(self.var, "update")
        self.status_file = os.path.join(self.upd, "status.json")
        self.log_file = os.path.join(self.upd, "apply.log")
        self.pkg_kind = str((job.get("app") or {}).get("kind") or "tar.gz")
        self.pkg = os.path.join(self.upd, "pkg.fpk" if self.pkg_kind == "fpk" else "pkg.tar.gz")
        self.syspkg = os.path.join(self.upd, "sys-pkg.run")
        self.healpkg = os.path.join(self.upd, "heal-pkg.run")
        self.stage = os.path.join(self.upd, "stage")
        self.lock = os.path.join(self.upd, "lock")
        self.backup = None
        self.reboot_required = False
        os.makedirs(self.upd, exist_ok=True)

    # ---------------- 基础 ----------------
    def log(self, msg):
        line = "[%s] %s" % (now(), msg)
        print(line, flush=True)
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def status(self, state, msg="", pct=None, **extra):
        try:
            with open(self.status_file, "r", encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            d = {}
        d.update({"state": state, "msg": msg, "version": self.job["version"],
                  "from": self.job.get("from", ""), "ts": time.time(),
                  "phase": self.phase,
                  "has_system": bool(self.sys), "has_heal": bool(self.heal)})
        if self.sys:
            d["sys_version"] = self.sys.get("version")
            d["sys_current"] = self.sys.get("current")
        if self.heal:
            d["heal_version"] = self.heal.get("version")
            d["heal_current"] = self.heal.get("current")
        if self.reboot_required:
            d["reboot_required"] = True
            d["reboot_mark"] = self._boot_id()
        for k, v in extra.items():
            d[k] = v
        if pct is not None:
            d["pct"] = round(float(pct), 1)
        try:
            tmp = self.status_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, self.status_file)
        except Exception:
            pass
        self.log("状态=%s %s%s" % (state, msg, "" if pct is None else " (%.1f%%)" % pct))

    def run(self, cmd, **kw):
        return subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True,
                              text=True, timeout=kw.pop("timeout", 300), **kw)

    @staticmethod
    def span(pct, lo, hi):
        """把段内 0~100 映射到整体区间。"""
        return lo + (hi - lo) * max(0.0, min(100.0, pct)) / 100.0

    # ---------------- 下载 / 校验（两段共用） ----------------
    def download(self, urls, dest, label, lo, hi):
        self.status("downloading", "下载%s" % label, lo)
        last_err = None
        for url in urls or []:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                with urllib.request.urlopen(req, timeout=20) as r, open(dest, "wb") as out:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        buf = r.read(CHUNK)
                        if not buf:
                            break
                        out.write(buf)
                        got += len(buf)
                        if got > MAX_PKG:
                            raise ValueError("包体超过 %d MB" % (MAX_PKG // 1024 // 1024))
                        if total:
                            self.status("downloading", "下载%s %d/%d KB"
                                        % (label, got // 1024, total // 1024),
                                        self.span(got * 100.0 / total, lo, hi))
                if os.path.getsize(dest) < 200:
                    raise ValueError("下载内容过小")
                self.log("下载成功：%s（%d 字节）" % (url, os.path.getsize(dest)))
                return
            except Exception as e:
                last_err = "%s: %s" % (url, e)
                self.log("下载失败，换下一个源：%s" % last_err)
                try:
                    os.remove(dest)
                except OSError:
                    pass
        raise RuntimeError("所有下载源均失败：%s" % last_err)

    def verify(self, path, want, label, lo=None, hi=None):
        self.status("verifying", "校验%s sha256" % label,
                    None if lo is None else self.span(8, lo, hi))
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for buf in iter(lambda: f.read(1024 * 1024), b""):
                h.update(buf)
        got = h.hexdigest()
        if not want or got != want.lower():
            raise RuntimeError("%s sha256 不匹配（期望 %s，实际 %s）"
                               % (label, (want or "?")[:16], got[:16]))
        self.log("%s sha256 校验通过：%s" % (label, got))

    # ---------------- 应用层（整包 fpk：交给应用中心自己安装） ----------------
    # 2.0.5 起应用层改成「下载整包 fpk → 解成 install-local 认识的目录 → 请应用中心安装」。
    # 不覆盖文件、不改数据库：版本号 / 状态 / 名称 / 介绍 / 更新说明全部由应用中心写。
    # install-local 对「已安装」的应用会走 停→卸→装→启 的完整流程（约 90 秒），
    # 期间本进程会被应用中心一并停掉，所以真正的安装必须甩到独立 systemd 单元里跑，
    # 结果由一个 survives-app 的 shell 脚本写回 install-result.json。
    def fpk_dir_path(self):
        # 必须落在「真实路径」上：/var/apps/<app> 是应用自己的目录，
        # 应用中心安装时会先卸载，整个 /var/apps/<app> 会被删掉 ——
        # 那时还在里面的 install-dir / install.env 就一起没了，安装器只剩
        # 一句「Something wrong with environment variables.」。realpath 解析到
        # /vol1/@appdata/<app>/update，卸载不动这里。
        return os.path.join(os.path.realpath(self.upd), "install-dir")

    def fpk_log(self):
        return os.path.join(os.path.realpath(self.upd),
                            "install-%s.log" % time.strftime("%Y%m%d-%H%M%S"))

    def fpk_sign(self, d):
        """读 fpk 里的开发者签名（META-INF）：证书指纹 + 包内校验表核对结果。

        在线更新这条路上，签名在应用中心界面上是看不到的（只有一句「接受来自本地
        应用的签名风险」），所以只能由我们自己把证书指纹和校验结果读出来给用户看。
        只做展示与留痕，放行判定仍在应用中心那一侧。
        """
        repo = os.path.join(d, "META-INF")
        info = {"alg": "", "cert_fp": "", "cert_ok": False, "checks": "", "checks_ok": False}
        want = ""
        try:
            with open(os.path.join(repo, "signature.json"), "r", encoding="utf-8") as f:
                sig = json.load(f)
            info["alg"] = str(sig.get("algorithm") or "")
            want = str(sig.get("certificate_sha256") or "").lower()
        except Exception:
            pass
        try:
            with open(os.path.join(repo, "developer.crt"), "rb") as f:
                got = hashlib.sha256(f.read()).hexdigest()
            info["cert_fp"] = got[:16]
            info["cert_ok"] = bool(want) and got == want
        except Exception:
            pass
        try:
            with open(os.path.join(repo, "checksums.json"), "r", encoding="utf-8") as f:
                files = (json.load(f) or {}).get("files") or []
            ok = 0
            for e in files:
                rel = str(e.get("path") or "").lstrip("./")
                if not rel or ".." in rel.split("/"):
                    continue
                try:
                    with open(os.path.join(d, rel), "rb") as fh:
                        if hashlib.sha256(fh.read()).hexdigest() == \
                                str(e.get("sha256") or "").lower():
                            ok += 1
                except Exception:
                    pass
            info["checks"] = "%d/%d" % (ok, len(files))
            info["checks_ok"] = bool(files) and ok == len(files)
        except Exception:
            pass
        self.log("包签名：%s 证书 %s（%s），包内校验 %s%s"
                 % (info["alg"] or "无", info["cert_fp"] or "无证书",
                    "匹配" if info["cert_ok"] else "未匹配",
                    info["checks"] or "无校验表",
                    "" if info["checks_ok"] else "（有不符项）"))
        return info

    def fpk_prepare(self):
        self.status("extracting", "解包升级包", self.span(12, *APP_PCT))
        d = self.fpk_dir_path()
        if os.path.isdir(d):
            shutil.rmtree(d, ignore_errors=True)
        os.makedirs(d)
        with tarfile.open(self.pkg, "r:gz") as tf:
            for m in tf.getmembers():
                n = m.name.lstrip("./")
                if n.startswith("/") or ".." in n.split("/"):
                    raise RuntimeError("包内路径非法：%s" % m.name)
            try:
                tf.extractall(d, members=tf.getmembers(), filter="data")
            except TypeError:
                tf.extractall(d)
        for f in ("manifest", "app.tgz"):
            if not os.path.isfile(os.path.join(d, f)):
                raise RuntimeError("不是合法的 fpk：缺少 %s" % f)
        # 校验表里含 app.tgz，必须在解出/删掉它之前算
        sign = self.fpk_sign(d)
        appdir = os.path.join(d, "app")
        os.makedirs(appdir, exist_ok=True)
        with tarfile.open(os.path.join(d, "app.tgz"), "r:gz") as tf:
            try:
                tf.extractall(appdir, filter="data")
            except TypeError:
                tf.extractall(appdir)
        os.remove(os.path.join(d, "app.tgz"))
        if not os.path.isfile(os.path.join(appdir, "server", "server.py")):
            raise RuntimeError("fpk 里的应用结构不对：缺少 server/server.py")
        want = self._fpk_manifest_version(d)
        if want and want != self.app.get("version"):
            raise RuntimeError("包内版本 %s 与清单 %s 不一致" % (want, self.app.get("version")))
        pys = []
        for root, _, files in os.walk(os.path.join(appdir, "server")):
            pys += [os.path.join(root, f) for f in files if f.endswith(".py")]
        r = self.run([sys.executable, "-m", "py_compile"] + pys, timeout=180)
        if r.returncode != 0:
            raise RuntimeError("预检失败（py_compile）：%s" % (r.stderr or r.stdout)[-500:])
        self.log("解包与预检通过（%d 个 py），安装目录 %s" % (len(pys), d))
        # 落进 status.json：卡片在「正在更新 / 已交给应用中心」两态都能显示这行
        self.status("extracting", "解包升级包 · 包签名 %s" % (sign.get("cert_fp") or "无"),
                    pkg_sign=sign)
        return d

    @staticmethod
    def _fpk_manifest_version(d):
        try:
            with open(os.path.join(d, "manifest"), "r", encoding="utf-8") as f:
                for line in f:
                    m = re.match(r"^\s*version\s*=\s*(\S+)", line)
                    if m:
                        return m.group(1)
        except Exception:
            pass
        return ""

    def _app_port(self):
        return self.port_str()

    def port_str(self):
        """应用真实监听端口的唯一解析口径（str）。

        [order] ① 本进程导出的 S2_APP_PORT（server.py 启动时按真实监听口写入）
                ② 本进程环境变量 PORT（cmd/main 按 settings.conf 起的）
                ③ settings.conf 的 PORT=（用户/向导明确写入）
                ④ 18899
        绝不允许"读不到就退回 18899"直接参与判断：端口是用户可改的，
        猜错的两个后果都很难看 —— 重启后探活探不到自己（误判失败 → 回滚），
        或把 18899 写进 install.env，让 install_callback 把用户端口复位。
        """
        for k in ("S2_APP_PORT", "PORT"):
            v = (os.environ.get(k) or "").strip()
            if v.isdigit():
                return v
        try:
            for line in open(os.path.join(self.etc, "settings.conf"), encoding="utf-8"):
                m = re.match(r"^\s*PORT\s*=\s*(\d+)", line)
                if m:
                    return m.group(1)
        except Exception:
            pass
        return "18899"

    def fpk_launch(self, d):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        base = os.path.realpath(self.upd)
        log = self.fpk_log()
        result = os.path.join(base, "install-result.json")
        envf = os.path.join(base, "install.env")
        with open(envf, "w", encoding="utf-8") as f:
            f.write("wizard_port=%s\n" % self._app_port())
        # 卷号必须跟应用自己的真实落盘卷一致：install-local -v 指错卷会把应用
        # 装到另一块盘，或直接被应用中心拒掉（表现为“升级失败”）。
        # 以 var 目录的真实路径为准（/vol2/@appdata/s2hwctl → 2），
        # 环境变量只作兜底。
        m = re.match(r"^/vol(\d+)(?:/|$)", os.path.realpath(self.var))
        vol = m.group(1) if m else os.environ.get("S2_VOLUME", "1")
        ver = self.app.get("version")
        # ---- 第二段：tar.gz 补丁先排好队，等 fpk 装完由安装段串接执行 ----
        patch = self.job.get("patch") or None
        pj, pver = "", ""
        if patch:
            pver = str(patch.get("version") or "")
            pj = os.path.join(base, "patch-job.json")
            pjob = {
                "version": pver,
                "from": str(self.job.get("from") or ver or ""),
                "root": self.root, "var": self.var, "etc": self.etc,
                "signed": bool(self.job.get("signed")),
                "app": {"version": pver, "kind": "tar.gz",
                        "sha256": patch.get("sha256"),
                        "size": int(patch.get("size") or 0),
                        "urls": list(patch.get("urls") or [])},
                "system": None, "heal": None,
            }
            with open(pj, "w", encoding="utf-8") as f:
                json.dump(pjob, f, ensure_ascii=False)
            self.log("补丁已排队：v%s，等 fpk 装完后串接执行" % pver)
        sh = os.path.join(base, "do-install-%s.sh" % stamp)
        with open(sh, "w", encoding="utf-8", newline="\n") as f:
            f.write(FPK_INSTALL_SH.replace("__CLI__", APP_CENTER_CLI)
                    .replace("__PORT__", self._app_port()))
        os.chmod(sh, 0o755)
        try:
            os.remove(result)
        except OSError:
            pass
        self.status("installing", "已交给应用中心安装 v%s" % ver, self.span(80, *APP_PCT),
                    install_started=stamp)
        self.log("调用应用中心安装：install-local -d %s -v %s" % (d, vol))
        args = ["/bin/bash", sh, d, envf, vol, log, result, ver, pj, pver]
        started = False
        try:
            r = self.run(["systemd-run", "--unit=s2hw-update-apply", "--collect",
                          "--no-block",
                          "--property=Type=oneshot", "--property=Nice=10"] + args,
                         timeout=30)
            started = r.returncode == 0
            if not started:
                self.log("systemd-run 失败（%s），改用 setsid" % (r.stderr or r.stdout)[-200:])
        except Exception as e:
            self.log("systemd-run 异常（%s），改用 setsid" % e)
        if not started:
            subprocess.Popen(["setsid", "/bin/bash"] + args, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, close_fds=True)
        self.log("安装已脱离当前进程执行，日志：%s" % log)
        return True

    def extract(self):
        self.status("extracting", "解包", self.span(10, *APP_PCT))
        if os.path.isdir(self.stage):
            shutil.rmtree(self.stage, ignore_errors=True)
        os.makedirs(self.stage)
        with tarfile.open(self.pkg, "r:gz") as tf:
            members = tf.getmembers()
            for m in members:
                name = m.name.lstrip("./")
                if name.startswith("/") or ".." in name.split("/"):
                    raise RuntimeError("包内路径非法：%s" % m.name)
                if not (m.isreg() or m.isdir()):
                    raise RuntimeError("包内含链接或特殊文件：%s" % m.name)
            try:
                tf.extractall(self.stage, members=members, filter="data")
            except TypeError:      # Python < 3.12 无 filter 参数
                tf.extractall(self.stage, members=members)
        if not os.path.isfile(os.path.join(self.stage, "server", "server.py")):
            raise RuntimeError("包结构不对：缺少 server/server.py")
        pys = []
        for d, _, files in os.walk(os.path.join(self.stage, "server")):
            pys += [os.path.join(d, f) for f in files if f.endswith(".py")]
        r = self.run([sys.executable, "-m", "py_compile"] + pys, timeout=120)
        if r.returncode != 0:
            raise RuntimeError("预检失败（py_compile）：%s" % (r.stderr or r.stdout)[-500:])
        self.log("解包与预检通过（%d 个 py）" % len(pys))

    def do_backup(self):
        self.status("backing_up", "备份当前版本", self.span(20, *APP_PCT))
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.backup = os.path.join(self.upd, "backup-%s-%s.tar.gz"
                                   % (self.job.get("from", "old"), stamp))
        items = [d for d in CODE_DIRS_DELETE + CODE_DIRS_KEEP
                 if os.path.isdir(os.path.join(self.root, d))]
        cmd = ["tar", "czf", self.backup, "-C", self.root] + items
        r = self.run(cmd, timeout=300)
        if r.returncode != 0:
            raise RuntimeError("备份失败：%s" % (r.stderr or "")[-300:])
        self.log("备份完成：%s" % self.backup)
        try:
            bks = sorted([os.path.join(self.upd, f) for f in os.listdir(self.upd)
                          if f.startswith("backup-") and f.endswith(".tar.gz")],
                         key=os.path.getmtime)
            for old in bks[:-2]:
                os.remove(old)
        except Exception:
            pass

    def apply_files(self):
        self.status("applying", "写入新版本文件", self.span(35, *APP_PCT))
        for d in CODE_DIRS_DELETE:
            src = os.path.join(self.stage, d)
            if not os.path.isdir(src):
                continue
            dst = os.path.join(self.root, d)
            os.makedirs(dst, exist_ok=True)
            r = self.run(["rsync", "-a", "--delete",
                          "--exclude=__pycache__", "--exclude=*.pyc",
                          src + "/", dst + "/"], timeout=300)
            if r.returncode != 0:
                raise RuntimeError("写入 %s 失败：%s" % (d, r.stderr[-300:]))
            self.log("已更新 %s/" % d)
        for d in CODE_DIRS_KEEP:
            src = os.path.join(self.stage, d)
            if not os.path.isdir(src):
                continue
            dst = os.path.join(self.root, d)
            os.makedirs(dst, exist_ok=True)
            r = self.run(["rsync", "-a", src + "/", dst + "/"], timeout=300)
            if r.returncode != 0:
                raise RuntimeError("写入 %s 失败：%s" % (d, r.stderr[-300:]))
            self.log("已更新 %s/" % d)
        v = os.path.join(self.stage, "server", "VERSION")
        if os.path.isfile(v):
            shutil.copy2(v, os.path.join(self.root, "server", "VERSION"))

    # ---------------- 硬件守护（/usr/local/bin + root 单元） ----------------
    def sysd(self, verb, unit="s2hw-daemon", timeout=30):
        r = self.run(["systemctl", verb, unit], timeout=timeout)
        return (r.stdout or "").strip()

    def update_daemon(self):
        """agent/ 里带了新守护就同步到 /usr/local/bin，并带预检与装后存活确认地重启。

        护栏（C 方案）：
          换之前  py_compile 预检新文件（失败=根本没动系统）
          换之后  重启，8 秒内必须回到 active，且再等 3 秒仍 active（防崩溃循环）
          没起来  换回旧二进制 + 重启，日志写明「已回滚守护」
        同内容直接跳过，不产生任何写入与重启。
        """
        src = os.path.join(self.root, "agent", "s2hw-daemon.py")
        unit_src = os.path.join(self.root, "agent", "s2hw-daemon.service")
        if not os.path.isfile(src):
            return
        dst = DAEMON_BIN
        unit_dst = DAEMON_UNIT
        try:
            same = (os.path.isfile(dst) and
                    open(src, "rb").read() == open(dst, "rb").read())
        except Exception:
            same = False
        if same:
            return

        # 1) 预检：语法不过就完全不落地
        self.status("applying", "预检硬件守护")
        import py_compile
        try:
            py_compile.compile(src, cfile=os.path.join(self.upd, "daemon.pyc"),
                               doraise=True)
        except Exception as e:
            raise RuntimeError("硬件守护预检失败，未替换：%s" % e)

        was_active = self.sysd("is-active") == "active"

        # 2) 备份旧二进制（只在真替换时才存在）
        backup = ""
        if os.path.isfile(dst):
            backup = os.path.join(self.upd, "daemon-prev-%s"
                                  % time.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(dst, backup)

        # 3) 替换
        shutil.copy2(src, dst)
        os.chmod(dst, 0o755)
        if os.path.isfile(unit_src):
            shutil.copy2(unit_src, unit_dst)
        self.run(["systemctl", "daemon-reload"], timeout=60)

        if not was_active:
            self.log("硬件守护原本未运行：已替换文件，未做重启")
            return

        # 4) 重启 + 存活确认
        self.status("restarting", "重启硬件守护")
        self.run(["systemctl", "restart", "s2hw-daemon"], timeout=90)
        if self.wait_daemon(8):
            self.log("硬件守护已更新并恢复正常（8 秒确认）")
            return

        # 5) 没起来 → 还原
        self.log("硬件守护重启后未恢复，开始回滚")
        if backup and os.path.isfile(backup):
            shutil.copy2(backup, dst)
            os.chmod(dst, 0o755)
            self.run(["systemctl", "daemon-reload"], timeout=60)
            self.run(["systemctl", "restart", "s2hw-daemon"], timeout=90)
            if self.wait_daemon(8):
                self.log("已回滚守护到上一版并恢复正常")
            else:
                self.log("⚠ 回滚后守护仍未恢复，请手工检查 journalctl -u s2hw-daemon")
        else:
            self.log("⚠ 无旧版本可回滚，守护未恢复，请手工检查")

    def post(self):
        """收尾全部交给**新装进去的** server/s2post.py：回调同步、清单盖章、卡片对齐。

        本进程跑的是升级前那份代码，任何新增步骤写在这里都只有「下一版起」才存在，
        跨版本升级就会整段漏掉（2.0.5 直升 2.0.8 时回调没同步、清单没盖章就是这么来的）。
        交给随包发布的 s2post.py，从多老的版本跳过来都由最新逻辑补齐。
        失败只记日志，不判升级失败 —— 代码已经换好并跑起来了。
        """
        script = os.path.join(self.root, "server", "s2post.py")
        if not os.path.isfile(script):
            self.log("⚠ 新版本未带 server/s2post.py，跳过收尾")
            return
        py = sys.executable or "/usr/bin/python3"
        self.status("applying", "收尾：回调与清单")
        try:
            r = self.run([py, script, "--job", os.path.join(self.upd, "job.json"),
                          "--stage", self.stage], timeout=300)
            for line in ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-20:]:
                self.log("  | " + line)
            if r.returncode != 0:
                self.log("⚠ 收尾脚本退出码 %s（不影响升级结果）" % r.returncode)
        except Exception as e:
            self.log("⚠ 收尾脚本异常（不影响升级结果）：%r" % (e,))

    def restore_cmd(self):
        """回滚时把回调换回上一版：取 upd 目录里最新的一份 cmd-prev-*.tar.gz。"""
        cands = []
        try:
            cands = [os.path.join(self.upd, f) for f in os.listdir(self.upd)
                     if f.startswith("cmd-prev-") and f.endswith(".tar.gz")]
        except Exception:
            pass
        cands.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        if not cands:
            return
        r = self.run(["tar", "xzf", cands[0], "-C", APP_CMD_DIR], timeout=120)
        if r.returncode == 0:
            self.log("应用回调已回滚到上一版（%s）" % os.path.basename(cands[0]))
            for n in CMD_FILES:
                p = os.path.join(APP_CMD_DIR, n)
                if os.path.isfile(p):
                    os.chmod(p, 0o755)
        else:
            self.log("⚠ 应用回调回滚失败：%s" % (r.stderr or "")[-200:])

    def wait_daemon(self, seconds=8, settle=3):
        """重启后要连续稳定：先等到 active，再等 settle 秒确认没崩溃循环。"""
        end = time.time() + seconds
        while time.time() < end:
            if self.sysd("is-active") == "active":
                break
            time.sleep(1)
        else:
            return False
        time.sleep(settle)
        return self.sysd("is-active") == "active"
        self.log("硬件守护已更新并重启")

    # ---------------- 重启 / 回滚（应用层） ----------------
    def app_cmd(self):
        for p in ("/var/apps/s2hwctl/cmd/main",
                  os.path.join(self.root, "cmd", "main")):
            if os.path.isfile(p):
                return p
        return ""

    def app_name(self):
        return self.job.get("app_name") or "s2hwctl"

    def _cli_available(self):
        return os.path.isfile(APP_CENTER_CLI)

    def _cli_stop(self):
        """交应用中心正式停止：由中心注销并登记状态，避免被外力杀进程误判为崩溃、
        状态停在 start 不回 running。返回中心 CLI 是否成功。"""
        r = self.run('"%s" stop %s' % (APP_CENTER_CLI, self.app_name()), timeout=120)
        return r.returncode == 0

    def _cli_start(self, wait=45):
        """交应用中心重新拉起：中心 fork 并登记跟踪，StartCheck 探活通过后翻 running。

        不能同步等中心 CLI 返回：`appcenter-cli start` 会一直阻塞到 StartCheck 探活
        通过（实测 40 秒上下），这段时间进度停在原地、页面看着像卡死。改为后台发起
        CLI，本进程自己轮询端口判活；期间每 5 秒刷一次状态文案，让页面知道在等什么。
        返回端口是否已可服务；CLI 明显失败（非 0 退出）时返回 False 交给兜底。
        """
        try:
            p = subprocess.Popen([APP_CENTER_CLI, "start", self.app_name()],
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 start_new_session=True, close_fds=True)
        except Exception as e:
            self.log("调用中心 CLI start 失败：%s" % e)
            return False
        port = self.port()
        end = time.time() + wait
        tick = time.time() + 5
        while time.time() < end:
            if self._http_up(port):
                return True
            if p.poll() is not None and (p.returncode or 0) != 0:
                self.log("中心 CLI start 返回 %s" % p.returncode)
                return False
            if time.time() >= tick:
                tick = time.time() + 5
                waited = int(wait - max(0.0, end - time.time()))
                self.status("restarting", "正在重启应用（已等 %d 秒）" % waited,
                            self.span(96, *APP_PCT))
            time.sleep(1)
        return self._http_up(port)

    def _http_up(self, port):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/api/update/status" % port,
                                        timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def _kill_residual(self):
        """先清掉旧进程、释放端口。

        旧实例残留占着端口会让随后的中心 start 探活失败；口径与 cmd/main stop 一致：
        TERM → 等待 10 秒 → KILL；按 PID 文件定位，只清登记 PID，不牵连进程组。
        """
        pid_file = os.path.join(self.var, "app.pid")
        if not os.path.isfile(pid_file):
            return
        try:
            pid = int(open(pid_file, encoding="utf-8").read().strip())
        except Exception:
            return
        if pid <= 0:
            return
        try:
            os.kill(pid, 0)
        except Exception:
            return  # 已退出
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
        for _ in range(10):
            time.sleep(1)
            try:
                os.kill(pid, 0)
            except Exception:
                return
        try:
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
        try:
            os.remove(pid_file)
        except OSError:
            pass

    def _cmd_restart(self):
        """CLI 不可用时的兜底：直接走应用自己的 cmd/main 启停。"""
        cmd = self.app_cmd()
        if cmd:
            self.run("bash %s stop >/dev/null 2>&1; sleep 1; bash %s start >/dev/null 2>&1"
                     % (cmd, cmd), timeout=120)
        else:
            self.run("appcenter-cli stop %s >/dev/null 2>&1; sleep 1; "
                     "appcenter-cli start %s >/dev/null 2>&1"
                     % (self.app_name(), self.app_name()), timeout=120)

    def restart(self):
        # 顺序：先彻底清掉旧进程、释放端口（旧实例占着端口会让中心 start 探活失败），
        # 再交应用中心 CLI 正式登记停止 / 拉起（中心 fork 并跟踪，探活通过后翻 running）。
        # CLI 缺失或启动失败时退回 cmd/main 启停。
        if self._cli_available():
            self._kill_residual()
            self._cli_stop()
            if not self._cli_start():
                self.log("中心 CLI start 未成功，退回 cmd/main 启停")
                self._cmd_restart()
        else:
            self._cmd_restart()

    def port(self):
        """重启后探活用的端口：走 port_str() 同一口径，不再只看 settings.conf。"""
        try:
            return int(self.port_str())
        except (TypeError, ValueError):
            return 18899

    def wait_http(self, seconds=25):
        port = self.port()
        url = "http://127.0.0.1:%d/api/update/status" % port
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

    def rollback(self):
        if not self.backup or not os.path.isfile(self.backup):
            self.log("没有可用备份，无法回滚")
            return False
        self.log("开始回滚：%s" % self.backup)
        try:
            self.run(["tar", "xzf", self.backup, "-C", self.root], timeout=300)
            self.restore_cmd()
            return True
        except Exception as e:
            self.log("回滚失败：%r" % (e,))
            return False

    # ---------------- 系统层（基础包） ----------------
    def sys_run(self, verb, timeout=600):
        r = self.run(["sh", self.syspkg, verb], timeout=timeout)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        for line in out.splitlines()[-20:]:
            self.log("  | " + line)
        return r.returncode, out

    def sys_installer_versions(self):
        """参考库里现有的基础包安装器：[(版本, 路径)]，按版本升序。"""
        items = []
        try:
            for f in os.listdir("/var/lib/s2-ref"):
                m = re.match(r"^s2-base-pkg-([0-9][0-9A-Za-z.\-]*)\.run$", f)
                if m:
                    items.append((m.group(1), os.path.join("/var/lib/s2-ref", f)))
        except Exception:
            pass
        return sorted(items, key=lambda x: _vtuple(x[0]))

    @staticmethod
    def _boot_id():
        try:
            with open("/proc/sys/kernel/random/boot_id", "r", encoding="ascii") as f:
                return f.read().strip()
        except Exception:
            return ""

    @staticmethod
    def _sha_file(path):
        try:
            h = hashlib.sha256()
            with open(path, "rb") as f:
                for b in iter(lambda: f.read(1 << 20), b""):
                    h.update(b)
            return h.hexdigest()
        except Exception:
            return ""

    def boot_snapshot(self, tag="装前"):
        """只读快照：当前 fdtfile 指针与 /boot 下 dtb 的 sha256。只读，不写任何文件。

        返回指纹字典，装后再取一次做比对：**只有真的换了 dtb 才要求重启**，
        只改风扇/温控这类纯用户态内容的补丁不该打扰用户重启。
        同时这份日志也是人工还原的线索（dtb 文件不会被 OTA 删除，指针才是关键）。
        """
        fdt = ""
        try:
            with open("/boot/fnEnv.txt", "r", encoding="utf-8", errors="replace") as f:
                for ln in f.read().splitlines():
                    if ln.strip().startswith("fdtfile="):
                        fdt = ln.strip()
                        break
        except Exception as e:
            fdt = "读不到（%s）" % e.__class__.__name__
        fp = {"fdtfile": fdt, "dtb": {}}
        dtbs = []
        try:
            for f in sorted(os.listdir("/boot")):
                if f.endswith(".dtb"):
                    p = os.path.join("/boot", f)
                    h = self._sha_file(p)
                    fp["dtb"][f] = h
                    dtbs.append("%s(%d B, %s)" % (f, os.path.getsize(p),
                                                  time.strftime("%m-%d %H:%M",
                                                                time.localtime(os.path.getmtime(p)))))
        except Exception:
            pass
        self.log("%s只读快照：%s；/boot dtb=%s" % (tag, fdt or "fnEnv 无 fdtfile 行",
                                                  "、".join(dtbs) or "无"))
        return fp

    def sys_phase(self):
        target = self.sys.get("version") or ""
        lo, hi = SYS_PCT
        self.status("downloading", "下载系统补丁 %s" % target, lo)
        self.download(self.sys.get("urls"), self.syspkg, "系统补丁", lo, lo + 5)

        self.verify(self.syspkg, self.sys.get("sha256"), "系统补丁", *SYS_PCT)

        self.status("verifying", "校验基础包包体", lo + 8)
        rc, out = self.sys_run("--check", timeout=180)
        if rc != 0:
            raise RuntimeError("基础包包体自验失败：%s" % out[-200:])
        self.log("基础包包体自验通过")

        self.status("applying", "安装前自检", lo + 12)
        rc_before, out_before = self.sys_run("--status", timeout=180)
        self.log("装前自检退出码=%s（0=一致，1=有偏差，属正常）" % rc_before)

        prev = [(v, p) for v, p in self.sys_installer_versions()
                if _vtuple(v) < _vtuple(target)]
        self.log("参考库中低于目标版本的安装器：%s"
                 % (", ".join(v for v, _ in prev) or "无"))
        before = self.boot_snapshot("装前")
        if not prev:
            self.log("⚠ 参考库没有更低版本安装器：本次若失败无法自动回退；"
                     "按上面的快照人工还原，或从仓库 pkg/Previous_Versions 取旧版安装器重新 --apply")

        self.status("applying", "执行基础包安装（--apply）", lo + 20)
        rc, out = self.sys_run("--apply", timeout=900)
        if rc != 0:
            raise RuntimeError("基础包安装失败（--apply 退出码 %s）：%s" % (rc, out[-200:]))

        # 是否要重启：只看 dtb 指针与 DTBB 文件有没有真的变。
        # 基础包的收尾文案总是带「需重启」，直接按文案判会让纯用户态补丁也要求重启。
        after = self.boot_snapshot("装后")
        if after != before:
            self.reboot_required = True
            self.dtb_changed = True
            self.log("装后比对：fdtfile 指针或 /boot dtb 有变动 → 需自行重启后生效")
        elif not before.get("dtb") or not after.get("dtb"):
            # 读不全（无 dtb 或权限不足）时判不了，退回包声明
            if self.sys.get("reboot") or "需重启" in out:
                self.reboot_required = True
                self.log("装后比对不可判定，按包声明记为需重启")
            else:
                self.log("装后比对不可判定，包声明也无需重启 → 不提示重启")
        else:
            self.log("装后比对：dtb 未变动 → 本次不提示重启")

        self.status("verifying", "安装后自检", hi - 8)
        rc_after, out_after = self.sys_run("--status", timeout=180)
        if rc_after != 0:
            raise RuntimeError("装后自检未通过（--status 退出码 %s）：%s"
                               % (rc_after, out_after[-300:]))
        self.log("基础包 %s 安装完成并自检通过" % target)

    def sys_rollback(self):
        """用参考库里低于失败版本的最高一版安装器 --apply 还原。"""
        target = self.sys.get("version") or ""
        cands = [(v, p) for v, p in self.sys_installer_versions()
                 if _vtuple(v) < _vtuple(target)]
        if not cands:
            self.log("参考库中没有可回退的旧安装器，需人工处理")
            return False
        ver, path = cands[-1]
        self.log("尝试用 %s 的安装器还原：%s" % (ver, path))
        try:
            r = self.run(["sh", path, "--apply"], timeout=900)
            ok = (r.returncode == 0)
            for line in ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-10:]:
                self.log("  < " + line)
            self.log("回退到 %s %s" % (ver, "成功" if ok else "失败"))
            if ok:
                self.reboot_required = True
            return ok
        except Exception as e:
            self.log("回退异常：%r" % (e,))
            return False

    # ---------------- 自愈包（模式收敛） ----------------
    def heal_run(self, verb, timeout=600):
        r = self.run(["bash", self.healpkg, verb], timeout=timeout)
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        for line in out.splitlines()[-25:]:
            self.log("  | " + line)
        return r.returncode, out

    def heal_files(self):
        """自愈包的落点：引擎 + /etc/systemd/system/s2-heal-*。"""
        files = []
        if os.path.isfile(HEAL_ENGINE):
            files.append(HEAL_ENGINE)
        try:
            for f in sorted(os.listdir(HEAL_UNIT_GLOB_DIR)):
                if f.startswith("s2-heal-"):
                    files.append(os.path.join(HEAL_UNIT_GLOB_DIR, f))
        except Exception:
            pass
        return files

    def heal_mode(self):
        if os.path.isfile("/etc/systemd/system/s2-heal-watch.path"):
            return "c"
        u = "/etc/systemd/system/s2-heal-base.service"
        if os.path.isfile(u):
            try:
                return "b" if "shutdown.target" in open(u, encoding="utf-8").read() else "a"
            except Exception:
                return "a"
        return "none"

    def heal_backup(self):
        files = self.heal_files()
        if not files:
            self.log("原机上没有自愈落点（纯净镜像），无需备份，直接安装")
            return ""
        path = os.path.join(self.upd, "heal-backup-%s-%s.tar.gz"
                            % (self.heal_mode(), time.strftime("%Y%m%d-%H%M%S")))
        r = self.run(["tar", "czf", path, "-P"] + files, timeout=120)
        if r.returncode != 0:
            raise RuntimeError("自愈落点备份失败：%s" % (r.stderr or "")[-300:])
        self.log("自愈落点备份：%s（模式 %s，%d 个文件）"
                 % (path, self.heal_mode(), len(files)))
        return path

    def heal_restore(self, path, mode):
        """回滚自愈落点并用旧包重新收敛到原档位。"""
        if not path or not os.path.isfile(path):
            self.log("没有自愈落点备份，无法回滚")
            return False
        try:
            r = self.run(["tar", "xzf", path, "-C", "/", "-P"], timeout=120)
            if r.returncode != 0:
                self.log("还原自愈落点失败：%s" % (r.stderr or "")[-300:])
                return False
            self.run(["systemctl", "daemon-reload"], timeout=60)
            if mode in ("a", "b"):
                self.run(["systemctl", "enable", "s2-heal-base.service"], timeout=60)
                self.run(["systemctl", "restart", "s2-heal-base.service"], timeout=90)
            elif mode == "c":
                self.run(["systemctl", "enable", "s2-heal-watch.path"], timeout=60)
                self.run(["systemctl", "enable", "s2-heal-audit.timer"], timeout=60)
                self.run(["systemctl", "restart", "s2-heal-watch.path"], timeout=90)
            self.log("自愈落点已还原到模式 %s，" % mode + "引擎文件已恢复")
            return True
        except Exception as e:
            self.log("还原自愈落点异常：%r" % (e,))
            return False

    def heal_phase(self):
        target = self.heal.get("version") or ""
        lo, hi = HEAL_PCT
        self.healpkg_backup = ""
        self.heal_prev_mode = self.heal_mode()

        self.status("downloading", "下载自愈包 %s" % target, lo)
        self.download(self.heal.get("urls"), self.healpkg, "自愈包", lo, lo + 4)

        self.verify(self.healpkg, self.heal.get("sha256"), "自愈包", *HEAL_PCT)

        self.status("verifying", "校验自愈包包体", lo + 6)
        rc, out = self.heal_run("--check", timeout=180)
        if rc != 0:
            raise RuntimeError("自愈包包体自验失败：%s" % out[-200:])
        self.log("自愈包包体自验通过")

        mode = self.heal.get("mode") or self.heal_prev_mode
        if mode not in ("a", "b", "c"):
            self.log("自愈当前未安装（none）且清单未指定 mode，跳过自愈段")
            self.status("applying", "自愈未安装，跳过（需先手工选档）", hi - 6)
            return
        if self.heal_prev_mode == "none":
            self.log("自愈未安装（纯净镜像）：本次从零安装到 %s 档" % mode)
        else:
            self.log("自愈目标档位：%s（升级前 %s）" % (mode, self.heal_prev_mode))

        self.status("applying", "备份自愈落点", lo + 9)
        self.healpkg_backup = self.heal_backup()

        self.status("applying", "收敛自愈到 %s 档" % mode, lo + 12)
        rc, out = self.heal_run("--mode=" + mode, timeout=600)
        if rc != 0:
            raise RuntimeError("自愈包收敛失败（退出码 %s）：%s" % (rc, out[-200:]))

        self.status("verifying", "自愈自检", hi - 8)
        rc, out = self.heal_run("--status", timeout=180)
        m = re.search(r"当前模式：\s*([abc]|none)", out)
        got = m.group(1) if m else "?"
        if got != mode:
            raise RuntimeError("自愈自检挡回：期望档位 %s，实际 %s" % (mode, got))
        if "✘" in out:
            raise RuntimeError("自愈自检有落点缺失（--status 报 ✘）")
        self.log("自愈 %s 已收敛到 %s 档并自检通过" % (target, mode))

    # ---------------- 主流程 ----------------
    def main(self):
        self.log("==== 在线更新开始：v%s → v%s（app=%s system=%s） ===="
                 % (self.job.get("from"), self.job.get("version"),
                    bool(self.app), bool(self.sys)))
        try:
            if (self.sys or self.heal) and not self.job.get("signed"):
                raise RuntimeError("清单未签名，拒绝执行系统载荷；只允许应用层更新")
            usage = shutil.disk_usage(self.var)
            need = max(64 << 20, int((self.app or {}).get("size") or 0) * 3)
            if usage.free < need:
                raise RuntimeError("空间不足：需要 %d MB，可用 %d MB"
                                   % (need >> 20, usage.free >> 20))

            if self.app:
                self.phase = "app"
                lo, hi = APP_PCT
                self.download(self.app.get("urls"), self.pkg, "更新包", lo, lo + 8)
                self.verify(self.pkg, self.app.get("sha256"), "更新包", *APP_PCT)
                if self.pkg_kind == "fpk":
                    # 2.0.5 起：整包交给应用中心安装，本进程只负责到「唤起安装」为止，
                    # 装完的重启/探活/结果由独立的安装单元完成（本进程会被一并停掉）。
                    if self.sys or self.heal:
                        raise RuntimeError("整包升级会把本进程一并停掉，不能与基础包/自愈包同批执行")
                    d = self.fpk_prepare()
                    self.fpk_launch(d)
                    self.log("应用层已交接给应用中心，等待其完成安装 v%s"
                             % self.app.get("version"))
                    return
                else:
                    self.extract()
                    self.do_backup()
                    self.apply_files()
                    self.update_daemon()
                    self.status("restarting", "正在重启应用（页面会短暂断开）",
                                self.span(96, lo, hi))
                    self.restart()
                    if not self.wait_http(25):
                        raise RuntimeError("重启后服务未响应")
                    # 收尾（回调同步 + 清单盖章 + 卡片对齐）全部交给**新装进去的** s2post.py：
                    # 本进程跑的是升级前的代码，新增步骤在这里写死就会「跨版本丢掉」。
                    self.post()
                    self.log("应用层更新完成 v%s" % self.app.get("version"))

            if self.sys:
                self.phase = "system"
                self.sys_phase()

            if self.heal:
                self.phase = "heal"
                self.heal_phase()

            parts = []
            if self.app:
                parts.append("应用 v%s" % self.app.get("version"))
            if self.sys:
                parts.append("基础包 %s" % self.sys.get("version"))
            if self.heal:
                parts.append("自愈包 %s" % self.heal.get("version"))
            msg = "已更新：" + "、".join(parts or ["无变更"])
            if self.reboot_required:
                msg += "，请自行重启后生效"
            self.status("done", msg, 100)
            self.log("==== 更新完成 ====")
        except Exception as e:
            err = " ".join(str(e).split())
            self.log("更新失败（%s 段）：%s" % (self.phase, err))
            if self.phase == "app":
                if not self.backup:
                    self.status("failed", "%s；未写入任何文件" % err, 0)
                    return
                ok = self.rollback()
                try:
                    self.restart()
                    self.wait_http(20)
                except Exception:
                    pass
                self.status("failed", ("%s；已回滚到 v%s" % (err, self.job.get("from")))
                            if ok else ("%s；回滚失败，请重装 fpk" % err), 0)
            elif self.phase == "system":
                ok = self.sys_rollback()
                self.status("failed", ("%s；基础包已回退到上一版，需重启确认" % err)
                            if ok else ("%s；系统补丁回退失败，请手工处理" % err), 0)
            else:
                ok = self.heal_restore(getattr(self, "healpkg_backup", ""),
                                       getattr(self, "heal_prev_mode", "none"))
                self.status("failed", ("%s；自愈落点已还原到 %s 档"
                                       % (err, getattr(self, "heal_prev_mode", "?")))
                            if ok else ("%s；自愈回滚失败，请手工选档收敛" % err), 0)
        finally:
            shutil.rmtree(self.lock, ignore_errors=True)
            for p in (self.pkg, self.syspkg, self.healpkg):
                try:
                    os.remove(p)
                except Exception:
                    pass
            shutil.rmtree(self.stage, ignore_errors=True)


if __name__ == "__main__":
    if len(sys.argv) < 2 or not os.path.isfile(sys.argv[1]):
        sys.exit("usage: s2update_apply.py <job.json>")
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        job = json.load(f)
    if not os.environ.get("S2_VAR_DIR"):
        os.environ["S2_VAR_DIR"] = job["var"]
    Runner(job).main()
