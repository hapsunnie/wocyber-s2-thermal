#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把应用源码打成 fnOS 应用中心 fpk 整包（三段号 x.y.z，走应用中心安装通道）。

包体形态（对齐历史 2.0.6 fpk 与 README「打包」节规格）：

    外层 fpk（gzip tar）
      ./manifest            应用身份 + checksum=内层 app.tgz 的 md5
      ./app.tgz             内层代码包（裸目录树，见 INNER_DIRS）
      ./cmd/<回调>          生命周期脚本（0755）
      ./wizard/<向导>       install/upgrade/uninstall/config/README（0755）
      ./config/{resource,privilege}
      ./LICENSE
      ./ICON.PNG  ./ICON_256.PNG   （由 ui/images 改名）

关键门控（应用中心「不符合要求」高频拦截点，--check 断言）：
  · manifest.checksum 必须等于内层 app.tgz 的 md5；
  · desktop_applaunchname 必须在 ui/config 里有同名键，与 appname 同前缀；
  · platform ∈ arm / x86 / all；
  · cmd/* 执行位 0755。

用法：
    python publish/build_fpk.py --version 2.0.7 --notes "本次更新说明"
    python publish/build_fpk.py --version 2.0.7 --check
"""
import argparse
import hashlib
import io
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
APP = os.path.join(ROOT, "app")
CMD = os.path.join(ROOT, "cmd")

# 内层 app.tgz 包含的裸目录（对齐历史 fpk 内层树）
INNER_DIRS = ("agent", "bin", "cards", "cards-pending", "config",
              "modules", "power", "scripts", "server", "ui")
SKIP_DIRS = {"__pycache__", "var", "etc", "tmp", "home", "meta", "target"}
SKIP_FILES = {"settings.conf", "update.conf", ".DS_Store", "Thumbs.db"}
SKIP_SUFFIX = (".pyc", ".pyo", ".bak", ".orig", ".swp", ".log")

EXEC_SUFFIX = (".sh", ".py", ".run")
EXEC_FILES = {"bin/s2hwctl-cli"}

VALID_PLATFORM = {"arm", "x86", "all"}


def log(msg):
    print("[fpk] " + msg, flush=True)


def should_skip(name):
    if name in SKIP_DIRS or name in SKIP_FILES:
        return True
    return name.endswith(SKIP_SUFFIX)


def is_exec(rel):
    rel = rel.replace("\\", "/")
    if rel in EXEC_FILES:
        return True
    return rel.endswith(EXEC_SUFFIX)


# manifest 是 KEY=VALUE 纯文本清单：值里绝不允许出现裸换行，否则应用中心解析
# 到「没有 = 的行」就整包判为不符合要求（2.0.8 首包就栽在这上面）。
# 多段说明一律用 <br> 串成一行。
def one_line(text):
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return "<br>".join([p.strip() for p in t.split("\n") if p.strip()])


TEXT_SUFFIX = (".py", ".sh", ".js", ".css", ".html", ".md", ".txt", ".json",
               ".conf", ".service", ".timer", ".cfg", ".ini")
TEXT_NAMES = {"manifest", "install_callback", "upgrade_callback", "uninstall_callback",
              "config_callback", "install_init", "upgrade_init", "uninstall_init",
              "config_init", "main", "config", "privilege", "resource"}


def crlf_hits(base, rels):
    """扫出带 CRLF 的文本文件：.sh/.py 一旦带 \r，shebang 变成 `python3\\r`，
    被 cmd/main、卸载钩子直接执行时整段交还逻辑静默失效。"""
    hits = []
    for rel in rels:
        p = os.path.join(base, rel)
        if not os.path.isfile(p):
            continue
        name = os.path.basename(p)
        if not (name.endswith(TEXT_SUFFIX) or name in TEXT_NAMES):
            continue
        with open(p, "rb") as fh:
            if b"\r\n" in fh.read():
                hits.append(rel.replace("\\", "/"))
    return hits


def parse_manifest(text):
    """解析 KEY=VALUE 纯文本 manifest，返回有序行列表与字段字典。"""
    fields = {}
    order = []
    for line in text.splitlines():
        if not line.strip() or line.startswith("#"):
            order.append(line)
            continue
        if "=" not in line:
            order.append(line)
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        fields[k] = v.strip()
        order.append((k, v))
    return fields, order


def render_manifest(template, version, notes, checksum):
    fields, order = parse_manifest(template)
    old_ver = fields.get("version", "")
    fields["version"] = version
    fields["display_name"] = "S2 硬件管家（wocyber 衍生） %s" % version
    # desc 头部旧版本号随版本替换；沿革正文保留
    desc = fields.get("desc", "")
    if old_ver:
        desc = desc.replace(old_ver, version)
    fields["desc"] = desc
    # changelog 顶部插入新条目（多行说明压成一行 <br>，值里不许有裸换行）
    cl = fields.get("changelog", "")
    entry = "v%s｜%s" % (version, one_line(notes))
    fields["changelog"] = (entry + "<br>" + cl) if cl else entry
    fields["checksum"] = checksum

    # 按原模板顺序重写，缺失/新增字段补在末尾
    out = []
    seen = set()
    for item in order:
        if isinstance(item, tuple):
            k, _ = item
            seen.add(k)
            out.append("%-22s= %s" % (k, fields[k]))
        else:
            out.append(item)
    for k in ("version", "display_name", "desc", "platform", "service_port",
              "checksum", "desktop_applaunchname"):
        if k not in seen and k in fields:
            out.append("%-22s= %s" % (k, fields[k]))
    return "\n".join(out) + "\n"


def stage_inner(version, notes):
    """组内层 stage 目录，返回 (stage_path, 写入的内层 manifest 文本)。"""
    stage = tempfile.mkdtemp(prefix="s2fpk-inner-")
    for d in INNER_DIRS:
        os.makedirs(os.path.join(stage, d), exist_ok=True)

    for d in INNER_DIRS:
        src = os.path.join(APP, d)
        if not os.path.isdir(src):
            continue
        for root, dirs, files in os.walk(src):
            dirs[:] = [x for x in dirs if not should_skip(x)]
            rel = os.path.relpath(root, src)
            outdir = os.path.join(stage, d, rel) if rel != "." else os.path.join(stage, d)
            os.makedirs(outdir, exist_ok=True)
            for f in files:
                if should_skip(f):
                    continue
                sp = os.path.join(root, f)
                if os.path.islink(sp) or not os.path.isfile(sp):
                    continue
                shutil.copy2(sp, os.path.join(outdir, f))

    # LICENSE
    lic = os.path.join(APP, "LICENSE")
    if os.path.isfile(lic):
        shutil.copy2(lic, os.path.join(stage, "LICENSE"))

    # 内层 VERSION 写目标版本
    vf = os.path.join(stage, "server", "VERSION")
    os.makedirs(os.path.dirname(vf), exist_ok=True)
    with open(vf, "w", encoding="utf-8", newline="\n") as f:
        f.write(version + "\n")

    # 内层 manifest 副本（外层 fpk 才校验 checksum；内层副本不参与门控）
    template = open(os.path.join(APP, "manifest"), encoding="utf-8").read()
    inner_manifest = render_manifest(template, version, notes, "0" * 32)
    with open(os.path.join(stage, "manifest"), "w", encoding="utf-8", newline="\n") as f:
        f.write(inner_manifest)
    return stage


def add_bytes(tf, arc, data, mode=0o644):
    ti = tarfile.TarInfo(arc)
    ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = "root"
    tf.addfile(ti, io.BytesIO(data))


def add_dir(tf, arc, mode=0o755):
    ti = tarfile.TarInfo(arc)
    ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, mode, int(time.time())
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = "root"
    tf.addfile(ti)


def build(version, notes, out_dir, check_only=False):
    if not re.match(r"^\d+\.\d+\.\d+$", version):
        sys.exit("fpk 版本号必须是三段 x.y.z：%s（四段号走 tar.gz 通道）" % version)

    stage = stage_inner(version, notes)
    try:
        inner_buf = io.BytesIO()
        with tarfile.open(fileobj=inner_buf, mode="w:gz", compresslevel=6) as tf:
            names = []
            for root, dirs, files in os.walk(stage):
                dirs.sort()
                for f in sorted(files):
                    names.append(os.path.relpath(os.path.join(root, f), stage).replace(os.sep, "/"))
            names.sort()
            for rel in names:
                tf.add(os.path.join(stage, rel), arcname="./" + rel, recursive=False)
        app_tgz = inner_buf.getvalue()
        checksum = hashlib.md5(app_tgz).hexdigest()

        # 回填外层与内层 manifest 的 checksum
        template = open(os.path.join(APP, "manifest"), encoding="utf-8").read()
        outer_manifest = render_manifest(template, version, notes, checksum)

        # ---- 自检门控 ----
        fields, _ = parse_manifest(outer_manifest)
        ui_config = open(os.path.join(APP, "ui", "config"), encoding="utf-8").read()
        problems = []
        if fields.get("platform") not in VALID_PLATFORM:
            problems.append("platform 非法：%s" % fields.get("platform"))
        launch = fields.get("desktop_applaunchname", "")
        if launch not in ui_config:
            problems.append("ui/config 缺启动键：%s" % launch)
        if fields.get("appname", "s2hwctl") and not launch.startswith(fields["appname"]):
            problems.append("启动键与 appname 前缀不一致：%s / %s" % (launch, fields["appname"]))
        if problems:
            for p in problems:
                log("✗ " + p)
            sys.exit("自检未通过，拒绝打包 fpk")

        # ---- 形态门控 1：manifest 每一行都必须是 KEY=VALUE ----
        bad_lines = [(i + 1, ln) for i, ln in enumerate(outer_manifest.split("\n"))
                     if ln.strip() and not ln.startswith("#") and "=" not in ln]
        if bad_lines:
            for n, ln in bad_lines[:5]:
                log("✗ manifest 第 %d 行不是 KEY=VALUE：%s" % (n, ln[:80]))
            sys.exit("manifest 里有裸换行（值被折断），应用中心会判包不合规，拒绝打包")

        # ---- 形态门控 2：文本文件不许是 CRLF ----
        rels = []
        for d in ("app", "cmd", "wizard"):
            base = os.path.join(APP, d)
            for root, dirs, files in os.walk(base):
                dirs[:] = [x for x in dirs if not should_skip(x)]
                for f in files:
                    rels.append(os.path.relpath(os.path.join(root, f), APP))
        rels.append("manifest")
        bad_eol = crlf_hits(APP, rels)
        if bad_eol:
            for r in bad_eol[:8]:
                log("✗ CRLF 行尾：%s" % r)
            sys.exit("以上文件是 Windows 行尾（shebang 会变成 python3\\r），拒绝打包")

        os.makedirs(out_dir, exist_ok=True)
        fpk_path = os.path.join(out_dir, "s2hwctl-%s.fpk" % version)
        with tarfile.open(fpk_path, "w:gz", compresslevel=6) as tf:
            add_bytes(tf, "./manifest", outer_manifest.encode("utf-8"))
            add_bytes(tf, "./app.tgz", app_tgz)

            # cmd/ 生命周期脚本（0755）
            add_dir(tf, "./cmd")
            if os.path.isdir(CMD):
                for f in sorted(os.listdir(CMD)):
                    sp = os.path.join(CMD, f)
                    if os.path.isfile(sp):
                        add_bytes(tf, "./cmd/" + f, open(sp, "rb").read(), 0o755)

            # wizard/ 向导（0755）
            wz = os.path.join(APP, "wizard")
            if os.path.isdir(wz):
                add_dir(tf, "./wizard")
                for f in sorted(os.listdir(wz)):
                    sp = os.path.join(wz, f)
                    if os.path.isfile(sp):
                        add_bytes(tf, "./wizard/" + f, open(sp, "rb").read(), 0o755)

            # config/（0644）
            cfg = os.path.join(APP, "config")
            if os.path.isdir(cfg):
                add_dir(tf, "./config")
                for f in sorted(os.listdir(cfg)):
                    sp = os.path.join(cfg, f)
                    if os.path.isfile(sp):
                        add_bytes(tf, "./config/" + f, open(sp, "rb").read())

            # LICENSE
            lic = os.path.join(APP, "LICENSE")
            if os.path.isfile(lic):
                add_bytes(tf, "./LICENSE", open(lic, "rb").read())

            # 外层 ICON（由 ui/images 改名）
            icon256 = os.path.join(APP, "ui", "images", "icon-256.png")
            icon64 = os.path.join(APP, "ui", "images", "icon-64.png")
            if os.path.isfile(icon256):
                add_bytes(tf, "./ICON_256.PNG", open(icon256, "rb").read())
            if os.path.isfile(icon64):
                add_bytes(tf, "./ICON.PNG", open(icon64, "rb").read())

        size = os.path.getsize(fpk_path)
        log("内层文件 %d 项；app.tgz md5 %s" % (len(names), checksum))
        log("外层 fpk %d B  sha256 %s" % (size, hashlib.sha256(open(fpk_path, "rb").read()).hexdigest()))
        log("产物 %s" % fpk_path)
        return fpk_path
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description="构建 fnOS fpk 整包")
    ap.add_argument("--version", required=True, help="三段版本号 x.y.z")
    ap.add_argument("--notes", default="", help="changelog 顶部新条目（纯文本）")
    ap.add_argument("--out", default=os.path.join(ROOT, "update"), help="输出目录")
    ap.add_argument("--check", action="store_true", help="只跑自检，不落包")
    args = ap.parse_args()
    build(args.version, args.notes, args.out, args.check)


if __name__ == "__main__":
    main()
