#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""打包产物静态校验（不依赖 bash）：分界标记、payload sha256、包内清单与权限、CRLF、占位符残留。"""
import hashlib
import io
import os
import re
import sys
import tarfile
import tempfile

RUN = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "s2upcheck-0.1.0.run")
MARKER = b"#__S2_PAYLOAD_BELOW__"

raw = open(RUN, "rb").read()
lines = raw.split(b"\n")
idx = [i for i, l in enumerate(lines) if l == MARKER]
assert len(idx) == 1, "分界标记必须全文唯一，实际 %d 处" % len(idx)
i = idx[0]
head = b"\n".join(lines[:i]) + b"\n"
payload = b"\n".join(lines[i + 1:])

h = head.decode("utf-8")
assert "\r\n" not in h, "installer 头部含 CRLF"
assert "__PAYLOAD_SHA256__" not in h, "payload 占位符未替换"
m = re.search(r"PAYLOAD_SHA256='([0-9a-f]{64})'", h)
assert m, "未找到 payload sha256 声明"
sha = hashlib.sha256(payload).hexdigest()
assert m.group(1) == sha, "payload sha 不符：头 %s / 实 %s" % (m.group(1)[:16], sha[:16])
assert re.search(r"#S2PKG:type=(card|patch) ver=\d", h.split("\n")[1]), "第 2 行必须是 S2PKG 声明"

with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tf:
    names = tf.getnames()
    print("包内：")
    for nm in names:
        ti = tf.getmember(nm)
        print("  %-24s %06o %s %d B" % (nm, ti.mode, "dir " if ti.isdir() else "file", ti.size))
        assert ti.isdir() or ti.isreg(), "不允许链接/特殊文件：%s" % nm
    need = {"files/card.json", "files/card.html", "files/card.js",
            "files/run.sh", "files/upcheck.py", "files/ed25519.py"}
    need_mod = {"files/module.conf", "files/s2upcheck.sh",
                "files/upcheck.py", "files/ed25519.py"}
    if "type=patch" in h.split("\n")[1]:
        need = need_mod
    assert need <= set(names), "缺文件：%s" % (need - set(names))
    for nm in names:
        if nm.endswith(".sh"):
            body = tf.extractfile(nm).read()
            assert b"\r\n" not in body, "%s 含 CRLF" % nm

tmp = tempfile.mkdtemp(prefix="verify-run-")
with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as tf:
    tf.extractall(tmp)
print("\ninstaller 头部 %d B，payload %d B，整体 %d B" % (len(head), len(payload), len(raw)))
print("整体 sha256 %s" % hashlib.sha256(raw).hexdigest())
print("✅ 产物结构校验通过")
