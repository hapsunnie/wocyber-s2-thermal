#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「在线更新能力一次性安装器」打成可拖进脚本窗口的 .run。

包体形态与 SATA/USB 兼容、s2upcheck 完全一致（s2gate 协议）：

    #!/usr/bin/env bash
    #S2PKG:type=patch ver=<VER> root=1        ← 前 5 行内的协议声明
    ...壳（自校验 payload sha256 → 解包 → 转发给 install/install-online-update.sh）...
    #__S2_PAYLOAD_BELOW__                    ← s2gate 认的分界标记
    <tar.gz 原始字节>

要点：分界标记必须逐字节等于 `#__S2_PAYLOAD_BELOW__`（s2gate.RUN_MARK），
payload 用二进制追加而不是 base64（同 upcheck），否则脚本窗口拒收。

文件清单不在这里另抄：直接解析安装器的 `FILES="..."`，改清单只改一处。
"""
import hashlib
import io
import os
import re
import sys
import tarfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INSTALL_SH = os.path.join(ROOT, "install", "install-online-update.sh")
APP = os.path.join(ROOT, "app")
OUT_DIR = os.path.join(ROOT, "install")

MARKER = "#__S2_PAYLOAD_BELOW__"

SHELL = r'''#!/usr/bin/env bash
#S2PKG:type=patch ver=__VER__ root=1
# =============================================================
# S2 硬件管家 · 在线更新能力安装包 __VER__（一次性，自解压 .run）
#
# 装什么：应用内在线更新（检查 / ed25519 验签 / 下载 / 备份 / 回滚）
#         +「在线更新」卡片（基础包 / 自愈包 / 硬件管家 三块）
#         + 页面顶部提示条
# 只写：/vol1/@appcenter/s2hwctl（代码）、/vol1/@appdata/s2hwctl/update（状态与备份）、
#       /usr/local/share/s2-cards/update（卡片）
# 不碰：/vol1 其它目录、eMMC 引导区、自愈落点、DTB
#
# 用法：
#   ./s2update-install-__VER__.run             安装（窗口内自动免 y/N）
#   ./s2update-install-__VER__.run --dry-run   只看会改哪些文件
#   ./s2update-install-__VER__.run --restore <备份目录>
#   bash ./s2update-install-__VER__.run --check 只验包体（不需要 root）
# =============================================================
set -uo pipefail

PAYLOAD_SHA256='__SHA__'
MARKER=$'\x23__S2_PAYLOAD_BELOW__'
RUN_SELF="$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")"
VER='__VER__'

for c in tar sha256sum grep tail cut mktemp rm awk; do
  command -v "$c" >/dev/null 2>&1 || { echo "缺少命令 $c"; exit 1; }
done

[ -r "$RUN_SELF" ] || { echo "读不到自身：$RUN_SELF"; exit 1; }

TMP="$(mktemp -d /tmp/s2upd-install.XXXXXX)"
cleanup() { [ -n "${TMP:-}" ] && rm -rf "$TMP"; }
trap cleanup EXIT INT TERM

marker_line="$(grep -an "^${MARKER}$" "$RUN_SELF" | head -n1 | cut -d: -f1 || true)"
if [ -z "${marker_line}" ]; then
  echo "未找到 payload 分界标记——文件被截断，拒绝执行"; exit 1
fi
tail -n +$((marker_line + 1)) "$RUN_SELF" > "${TMP}/payload.tar.gz"
actual="$(sha256sum "${TMP}/payload.tar.gz" | awk '{print $1}')"
if [ "$actual" != "$PAYLOAD_SHA256" ]; then
  echo "payload 校验失败：实际 ${actual} / 期望 ${PAYLOAD_SHA256}"; exit 1
fi

if [ "${1:-}" = "--check" ]; then
  echo "包体完整（S2PKG type=patch ver=${VER} root=1，payload ${PAYLOAD_SHA256:0:16}…）"
  exit 0
fi

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "请用 root 运行（脚本窗口会自动提权）：sudo bash $0"; exit 1
fi

tar -xzf "${TMP}/payload.tar.gz" -C "$TMP" || { echo "解包失败"; exit 1; }
[ -f "$TMP/install/install-online-update.sh" ] || { echo "payload 里没有安装器"; exit 1; }

rc=0
bash "$TMP/install/install-online-update.sh" "$@" || rc=$?
# 必须在分界标记之前结束 shell：否则 bash 会继续把下面的二进制载荷当脚本解析，
# 表现为「选 N 取消后卡死 / 甩出一堆乱码和 syntax error」。
exit "$rc"
'''


def files_from_installer():
    with open(INSTALL_SH, "r", encoding="utf-8") as f:
        txt = f.read()
    m = re.search(r'^FILES="([^"]+)"', txt, re.M)
    if not m:
        sys.exit("安装器里找不到 FILES=... 清单")
    return m.group(1).split()


def src_of(name):
    """cmd/* 的唯一真源在工程根的 cmd/（与 build_update.py 的 --cmd-src 一致）；
    app/cmd/ 只是历史副本，不再作为来源，避免两处各改一半。"""
    if name.startswith("cmd/"):
        return os.path.join(ROOT, name)
    return os.path.join(APP, name)


def build(version):
    if not re.match(r"^\d+\.\d+\.\d+$", version):
        sys.exit("版本号必须是 x.y.z：%s" % version)
    names = files_from_installer()
    missing = [n for n in names if not os.path.isfile(src_of(n))]
    if missing:
        sys.exit("缺文件：%s" % ", ".join(missing))

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=9) as tar:

        def add_dir(arc):
            ti = tarfile.TarInfo(arc)
            ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, int(time.time())
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            tar.addfile(ti)

        def add_file(path, arc, mode=0o644):
            data = open(path, "rb").read()
            ti = tarfile.TarInfo(arc)
            ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = "root"
            tar.addfile(ti, io.BytesIO(data))

        add_dir("install")
        add_file(INSTALL_SH, "install/install-online-update.sh", 0o755)
        add_dir("app")
        for n in names:
            parts = n.split("/")
            for i in range(1, len(parts)):
                add_dir("app/" + "/".join(parts[:i]))
            add_file(src_of(n), "app/" + n)

    payload = buf.getvalue()
    sha = hashlib.sha256(payload).hexdigest()

    head = SHELL.replace("__VER__", version).replace("__SHA__", sha)
    head = head.rstrip("\n") + "\n\n" + MARKER + "\n"
    if head.count(MARKER) != 1:
        sys.exit("壳里分界标记数量不对")

    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, "s2update-install-%s.run" % version)
    with open(path, "wb") as f:
        f.write(head.encode("utf-8"))
        f.write(payload)
    try:
        os.chmod(path, 0o755)
    except Exception:
        pass

    data = open(path, "rb").read()
    print("[run] 文件 %d 个（含安装器）" % (len(names) + 1))
    for n in names:
        print("        app/" + n)
    print("[run] payload %d B  sha256 %s" % (len(payload), sha))
    print("[run] 整体   %d B  sha256 %s" % (len(data), hashlib.sha256(data).hexdigest()))
    print("[run] 产物   %s" % path)
    return path


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else "1.2.14")
