#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 module/s2upcheck/ 打成一个可拖进脚本窗口的 .run（补丁模块自解压包）。

    python build_module_run.py            # → s2upcheck-<MODULE_VER>.run

产物 = installer.sh 头部（#S2PKG type=patch、payload sha256、版本注入）
       + 分界行 + tar.gz（files/{module.conf,s2upcheck.sh,upcheck.py,ed25519.py}）

与 SATA/USB 兼容补丁同一套形态：装到 /etc/s2hwctl/patches.d/<id>/，框架扫描即出卡。
"""
import hashlib
import io
import os
import re
import sys
import tarfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "module", "s2upcheck")
INSTALLER = os.path.join(HERE, "module", "installer.sh")
MARKER = "#__S2_PAYLOAD_BELOW__"
FILES = ["module.conf", "s2upcheck.sh", "upcheck.py", "ed25519.py"]
MODE = {"s2upcheck.sh": 0o755, "upcheck.py": 0o755}


def rd(p):
    with open(p, "rb") as f:
        return f.read()


def mod_ver():
    txt = rd(os.path.join(SRC, "module.conf")).decode("utf-8")
    m = re.search(r"^MODULE_VER=(.+)$", txt, re.M)
    return m.group(1).strip() if m else "0.0.0"


def build_payload():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        d = tarfile.TarInfo("files")
        d.type, d.mode, d.mtime = tarfile.DIRTYPE, 0o755, int(time.time())
        tf.addfile(d)
        for name in FILES:
            path = os.path.join(SRC, name)
            if not os.path.isfile(path):
                sys.exit("缺少源文件：%s" % path)
            data = rd(path)
            if b"\r\n" in data:
                sys.exit("%s 含 CRLF，必须转 LF" % name)
            ti = tarfile.TarInfo("files/" + name)
            ti.size, ti.mode, ti.mtime = len(data), MODE.get(name, 0o644), int(time.time())
            ti.uname = ti.gname = "root"
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def main():
    ver = mod_ver()
    out = os.path.join(HERE, "s2upcheck-%s.run" % ver)
    if "--out" in sys.argv:
        out = sys.argv[sys.argv.index("--out") + 1]

    head = rd(INSTALLER).decode("utf-8").replace("\r\n", "\n")
    if head.count("__PAYLOAD_SHA256__") != 1 or MARKER in head:
        sys.exit("installer.sh 的占位符/标记数量不对")
    if head.count("VER='0.2.1'") != 1:
        sys.exit("installer.sh 缺少唯一的 VER='0.2.1' 行")

    payload = build_payload()
    sha = hashlib.sha256(payload).hexdigest()
    head = head.replace("__PAYLOAD_SHA256__", sha).replace("VER='0.2.1'", "VER='%s'" % ver)

    blobs = [head.encode("utf-8")]
    if not head.endswith("\n"):
        blobs.append(b"\n")
    blobs.append((MARKER + "\n").encode("utf-8"))
    blobs.append(payload)
    with open(out, "wb") as f:
        f.write(b"".join(blobs))
    try:
        os.chmod(out, 0o755)
    except Exception:
        pass

    print("产物：%s" % out)
    print("模块版本：%s    文件：%d 个" % (ver, len(FILES)))
    print("payload：%d B  sha256 %s" % (len(payload), sha))
    print("整体：%d B  sha256 %s" % (os.path.getsize(out), hashlib.sha256(rd(out)).hexdigest()))


if __name__ == "__main__":
    main()
