#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模块版（0.2.0）本地自测：status / check / status 三条文本路径 + 验签拒收。

不跑 upgrade（Windows 无 rsync，且真升级要重启应用），upgrade 的落地分支在真机验。
"""
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PUB = os.path.join(ROOT, "publish", "keys", "s2update.key")
sys.path.insert(0, os.path.join(ROOT, "publish"))
import sign_manifest  # noqa: E402

MOD = os.path.join(ROOT, "tools", "s2upcheck", "module", "s2upcheck", "upcheck.py")
T = tempfile.mkdtemp(prefix="s2upcheck-mod-")
APP, WORK, ETC = (os.path.join(T, x) for x in ("app", "work", "etc"))
APPSYS = os.path.join(T, "apps")          # /var/apps/s2hwctl 的替身，装 manifest


def w(p, t):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="\n") as f:
        f.write(t)


w(os.path.join(APP, "server", "VERSION"), "1.9.9")      # 故意放个错版本：manifest 才是真源
w(os.path.join(APPSYS, "manifest"), "appname = s2hwctl\nversion               = 2.0.5\n")
w(os.path.join(APP, "server", "server.py"), "#!/usr/bin/env python3\nPORT=18899\n")
w(os.path.join(ETC, "update.conf"),
  "UPDATE_URLS=file:///%s\nUPDATE_TIMEOUT=4\n" % os.path.join(T, "latest.json").replace("\\", "/"))
w(os.path.join(ETC, "settings.conf"), "PORT=18899\n")

# 假更新包
buf = io.BytesIO()
with tarfile.open(fileobj=buf, mode="w:gz") as tf:
    def add(n, d):
        ti = tarfile.TarInfo(n); b = d.encode(); ti.size = len(b)
        tf.addfile(ti, io.BytesIO(b))
    add("server/VERSION", "2.0.6")
    add("server/server.py", "#!/usr/bin/env python3\nPORT=18899\n# 2.0.6\n")
pkg = os.path.join(T, "pkg.tar.gz")
open(pkg, "wb").write(buf.getvalue())
man = {"schema": 1, "channel": "stable", "version": "2.0.6", "published": "2026-12-19T10:00:00Z",
       "url": pkg, "sha256": hashlib.sha256(open(pkg, "rb").read()).hexdigest(),
       "size": os.path.getsize(pkg)}
man = sign_manifest.sign_dict(man, PUB)
w(os.path.join(T, "latest.json"), json.dumps(man, ensure_ascii=False))

env = dict(os.environ, S2_APP_ROOT=APP, S2_APP_ETC=ETC, S2_APP_SYS=APPSYS,
           S2_UPCHECK_DIR=WORK, PYTHONIOENCODING="utf-8")


def run(*a):
    r = subprocess.run([sys.executable, MOD] + list(a), capture_output=True, text=True, env=env)
    return r.returncode, (r.stdout or "").strip(), (r.stderr or "").strip()


print("[1] status（未检查过）")
rc, out, err = run("status")
print(out)
assert rc == 0 and "当前 v2.0.5" in out and "尚未检查" in out, err

print("\n[2] status-static（无升级记录）")
rc, out, err = run("status-static")
print(out)
assert rc == 0 and "没有回滚点" in out

print("\n[3] check → 检出 2.0.6")
rc, out, err = run("check")
d = json.loads(out)
print({k: d[k] for k in ("ok", "current", "latest", "has_update")})
assert d["ok"] and d["has_update"]

print("\n[4] status 应带出最新版本（当前版本取 manifest 的 2.0.5，不是 VERSION 里的 1.9.9）")
rc, out, err = run("status")
print(out)
assert "当前 v2.0.5" in out and "最新 v2.0.6" in out and "签名通过" in out

print("\n[4b] 模拟「已升级」：升级记录 + 回滚标记在 → 当前版本以升级记录为准")
os.makedirs(WORK, exist_ok=True)
json.dump({"version": "2.0.6", "from": "2.0.5", "backup": os.path.join(WORK, "backup-x.tar.gz"),
           "ts": "2026-12-19 12:30:00"},
          open(os.path.join(WORK, "applied.json"), "w", encoding="utf-8"))
open(os.path.join(WORK, "applied"), "w").write("2.0.6\n")
rc, out, err = run("status")
print(out)
assert "当前 v2.0.6" in out and "可点「停用」回滚" in out, out
os.remove(os.path.join(WORK, "applied"))
json.dump({}, open(os.path.join(WORK, "applied.json"), "w"))

print("\n[5] rollback（无升级记录，必须空转成功）")
rc, out, err = run("rollback")
print(out)
assert rc == 0 and "没有本模块的升级记录" in out

print("\n[6] 篡改清单 → 拒收 + status 报检查失败")
bad = dict(man); bad["version"] = "9.9.9"
w(os.path.join(T, "latest.json"), json.dumps(bad, ensure_ascii=False))
rc, out, err = run("check")
d = json.loads(out)
assert not d["ok"] and "签名校验失败" in d["msg"], d
rc, out, err = run("status")
print(out)
assert "上次检查失败" in out

print("\n✅ 模块版自测通过；临时目录", T)
