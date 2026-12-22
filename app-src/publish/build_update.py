#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S2 硬件管家 —— 在线更新包构建器（s2update-build-1.0.1）

用法（Windows / Linux 均可，仅需 Python 3.8+）：

    python publish\build_update.py ^
        --src app ^
        --version 2.0.6 ^
        --notes-file notes-2.0.6.txt ^
        --out update

产物：
    update/s2hw-update-2.0.6.tar.gz
    update/latest.json          ← 与包一起提交到仓库 update/ 目录即完成发布
                                  （Gitee 镜像自动同步，客户端按清单所在地址定位包）

注意：
· 只打包代码目录（server/agent/scripts/power/cards/modules/ui），
  etc/ var/ __pycache__ *.pyc 一律不进包；
· 会把 --version 写进包内 server/VERSION，这是客户端判定版本的唯一真源；
· latest.json 里的 url 默认用相对文件名，客户端会按清单所在地址自动定位，
  所以换 CDN / 换仓库都不需要改清单。

1.0.1：--system-pkg / --heal-pkg 未指定时，沿用 --out/latest.json 里的同段，
        并核对文件仍在且 sha256 一致（对不上报错退出），避免漏参数把已发布段洗掉。
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time

CODE_DIRS = ("server", "agent", "scripts", "power", "cards", "modules", "ui")
# 应用中心生命周期回调：不在 @appcenter 目录里（在 /var/apps/<app>/cmd/），
# 但必须能随在线升级一起更新 —— 否则卸载时清不掉 update timer 与更新卡片。
CMD_DIR = "cmd"
CMD_FILES = ("install_callback", "uninstall_callback")
SKIP_DIRS = {"__pycache__", "var", "etc", "tmp", "home", "meta", "target"}
SKIP_FILES = {"settings.conf", "update.conf", ".DS_Store", "Thumbs.db"}
SKIP_SUFFIX = (".pyc", ".pyo", ".bak", ".orig", ".swp", ".log")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from sign_manifest import sign_dict            # 与签名工具共用同一套 canonical 序列化
except Exception as _e:                             # 签名代码缺失时仍可 --no-sign 打包
    sign_dict = None
    SIGN_ERR = _e


def log(msg):
    print("[build] " + msg, flush=True)


def should_skip(name):
    if name in SKIP_DIRS or name in SKIP_FILES:
        return True
    return name.endswith(SKIP_SUFFIX)


def stage_copy(src, stage, version, cmd_src=""):
    total = 0
    for d in CODE_DIRS:
        s = os.path.join(src, d)
        if not os.path.isdir(s):
            continue
        dst = os.path.join(stage, d)
        for root, dirs, files in os.walk(s):
            dirs[:] = [x for x in dirs if not should_skip(x)]
            rel = os.path.relpath(root, s)
            outdir = os.path.join(dst, rel) if rel != "." else dst
            os.makedirs(outdir, exist_ok=True)
            for f in files:
                if should_skip(f):
                    continue
                sp = os.path.join(root, f)
                if os.path.islink(sp) or not os.path.isfile(sp):
                    continue
                shutil.copy2(sp, os.path.join(outdir, f))
                total += 1
        log("打包 %s/ 完成" % d)

    # 应用中心回调：白名单两个文件，落到包内 cmd/（客户端单独覆盖 /var/apps/<app>/cmd/）
    if cmd_src and os.path.isdir(cmd_src):
        outdir = os.path.join(stage, CMD_DIR)
        os.makedirs(outdir, exist_ok=True)
        for f in CMD_FILES:
            sp = os.path.join(cmd_src, f)
            if os.path.isfile(sp):
                shutil.copy2(sp, os.path.join(outdir, f))
                total += 1
        log("打包 cmd/ 完成（%s）" % "、".join(CMD_FILES))

    vf = os.path.join(stage, "server", "VERSION")
    os.makedirs(os.path.dirname(vf), exist_ok=True)
    with open(vf, "w", encoding="utf-8", newline="\n") as f:
        f.write(version + "\n")
    return total


def make_tar(stage, out_path):
    names = []
    for root, dirs, files in os.walk(stage):
        dirs.sort()
        for f in sorted(files):
            p = os.path.join(root, f)
            names.append(os.path.relpath(p, stage).replace(os.sep, "/"))
    names.sort()
    with tarfile.open(out_path, "w:gz", compresslevel=6) as tf:
        for rel in names:
            tf.add(os.path.join(stage, rel), arcname=rel, recursive=False)
    return names


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def three_of(ver):
    """取版本号前三段，用来判定 tar.gz 补丁是否跨三段号。"""
    parts = [p for p in str(ver).strip().split(".")]
    while len(parts) < 3:
        parts.append("0")
    return ".".join(parts[:3])


def _fpk_manifest_version(path):
    """从 fpk（tar 包）里读 manifest 的 version 字段。"""
    import tarfile
    try:
        with tarfile.open(path, "r:*") as tf:
            for m in tf.getmembers():
                if m.isfile() and os.path.basename(m.name) == "manifest":
                    txt = tf.extractfile(m).read().decode("utf-8", "replace")
                    for line in txt.splitlines():
                        mm = re.match(r"^\s*version\s*[=:]\s*(\S+)", line)
                        if mm:
                            return mm.group(1).strip()
    except Exception:
        return ""
    return ""


# 三段清单里可以沿用的字段（系统层、自愈层惯例上不常变，没必要每次重传包）
CARRIED_KEYS = {
    "system": ("type", "version", "url", "size", "sha256", "min_from", "reboot"),
    "heal": ("type", "version", "url", "size", "sha256", "min_from", "mode", "reboot"),
}
SECTION_LABEL = {"system": "基础包", "heal": "自愈包"}


def inherit_section(manifest, out, key, given, base_url=""):
    """本次没带该段载荷时，沿用上一份 latest.json 的同段 —— 避免漏参数把已发布段洗掉。

    只认「文件还在 out 目录里、sha256 与旧清单一致」，任何对不上就报错退出，
    绝不静默继承一份过期或缺失的包。返回 True 表示已继承。
    """
    if given:
        return False
    man_path = os.path.join(out, "latest.json")
    if not os.path.isfile(man_path):
        return False
    try:
        with open(man_path, "r", encoding="utf-8") as f:
            old = json.load(f)
    except Exception as e:
        log("⚠ 旧清单读不出来，%s 段不继承：%r" % (SECTION_LABEL[key], e))
        return False
    blk = old.get(key)
    if not isinstance(blk, dict) or not blk.get("url"):
        return False

    label = SECTION_LABEL[key]
    name = str(blk["url"]).rstrip("/").rsplit("/", 1)[-1]
    path = os.path.join(out, name)
    if not os.path.isfile(path):
        sys.exit("旧清单的%s段引用 %s，但 %s 里没有这个文件；"
                 "请显式传该段参数重新发布" % (label, name, out))
    size = os.path.getsize(path)
    sha = sha256_of(path)
    want = str(blk.get("sha256") or "").lower()
    if sha != want:
        sys.exit("旧清单的%s段 sha256 与 %s 实际不符（清单 %s / 实际 %s），"
                 "请显式传该段参数重新发布" % (label, name, want[:12] or "空", sha[:12]))

    keep = {k: blk[k] for k in CARRIED_KEYS[key] if k in blk}
    keep["size"] = size
    keep["sha256"] = sha
    if base_url:
        keep["url"] = base_url.rstrip("/") + "/" + name
    elif re.match(r"^https?://", str(keep.get("url") or "")):
        log("⚠ 本次没传 --base-url，%s 段沿用旧清单里的绝对地址" % label)
    manifest[key] = keep
    log("沿用上次发布：%s段 %s v%s（%d B，sha256 %s…）"
        % (label, name, keep.get("version", "?"), size, sha[:12]))
    return True


def main():
    ap = argparse.ArgumentParser(description="构建 S2 硬件管家在线更新包")
    ap.add_argument("--src", default="", help="应用代码根目录（含 server/ agent/ …）；用 --app-fpk 时可省略")
    ap.add_argument("--cmd-src", default="",
                    help="应用中心回调目录（含 install_callback / uninstall_callback）；"
                         "留空则取 --src 的兄弟目录 cmd/")
    ap.add_argument("--version", required=True, help="新版本号，如 2.0.6")
    ap.add_argument("--notes", default="", help="更新说明（纯文本，\\n 换行）")
    ap.add_argument("--notes-file", default="", help="从文件读取更新说明")
    ap.add_argument("--out", default="dist", help="输出目录")
    ap.add_argument("--base-url", default="", help="清单中 url 的绝对前缀（留空=相对文件名）")
    ap.add_argument("--mirror-url", action="append", default=[],
                    help="备用下载前缀，可重复；清单里生成 mirrors")
    ap.add_argument("--min-from", default="2.0.5", help="支持在线更新的最低版本")
    ap.add_argument("--force", action="store_true", help="标记为强制更新")
    ap.add_argument("--system-pkg", default="", help="系统层补丁文件（基础包 .run），一起发布")
    ap.add_argument("--system-version", default="", help="系统补丁版本号，留空则从文件名推导")
    ap.add_argument("--system-min-from", default="", help="系统补丁要求的最低基础包版本")
    ap.add_argument("--system-reboot", action="store_true", help="系统补丁需重启才生效")
    ap.add_argument("--heal-pkg", default="", help="自愈包文件（s2-heal-*.run），一起发布")
    ap.add_argument("--heal-version", default="", help="自愈包版本，留空则从文件名推导")
    ap.add_argument("--heal-min-from", default="", help="自愈包要求的最低已装自愈版本")
    ap.add_argument("--heal-mode", default="", choices=["", "a", "b", "c"],
                    help="未装自愈时收敛到哪一档；留空=沿用设备当前档位")
    ap.add_argument("--key", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "keys", "s2update.key"),
                    help="清单签名私钥；存在则自动签名")
    ap.add_argument("--app-fpk", default="",
                    help="整包 fpk（应用层基座，交给应用中心安装）；可用 --with-patch 再挂一段 tar.gz 补丁")
    ap.add_argument("--base-version", default="",
                    help="整包 fpk 的三段版本号，留空则从 fpk 内 manifest 读取")
    ap.add_argument("--with-patch", action="store_true",
                    help="与 --app-fpk 同用：同一清单里 fpk 作 base、本版 --version 作 patch（tar.gz），"
                         "固定先装 fpk 再打补丁；patch 只允许三段号相同")
    ap.add_argument("--no-sign", action="store_true", help="不签名（只用于本地联调）")
    args = ap.parse_args()

    src = os.path.abspath(args.src) if args.src else ""
    if not args.app_fpk and not os.path.isfile(os.path.join(src, "server", "server.py")):
        sys.exit("源目录缺少 server/server.py：%s" % src)

    notes = args.notes
    if args.notes_file:
        with open(args.notes_file, "r", encoding="utf-8") as f:
            notes = f.read()

    os.makedirs(args.out, exist_ok=True)

    if args.app_fpk:
        # ---- 整包模式：fpk 是应用层「基座」；带 --with-patch 时同一清单再挂一段 tar.gz 补丁 ----
        # 顺序铁律：清单里 fpk 与 tar.gz 并存 → 先装 fpk，装完再由脱离单元打补丁。
        # tar.gz 不允许跨三段号，所以 patch.min_base 必须等于 base 的前三段。
        fp = os.path.abspath(args.app_fpk)
        if not os.path.isfile(fp):
            sys.exit("fpk 不存在：%s" % fp)
        bver = args.base_version or _fpk_manifest_version(fp)
        if not bver:
            sys.exit("无法从 fpk 内 manifest 读到版本号，请显式传 --base-version")
        pkg_name = "s2hwctl-%s.fpk" % bver
        pkg_path = os.path.join(args.out, pkg_name)
        if os.path.abspath(pkg_path) != fp:
            shutil.copy2(fp, pkg_path)
        size = os.path.getsize(pkg_path)
        digest = sha256_of(pkg_path)
        url = pkg_name if not args.base_url else args.base_url.rstrip("/") + "/" + pkg_name
        base = {
            "kind": "fpk",
            "version": bver,
            "size": size,
            "sha256": digest,
            "url": url,
            "mirrors": [m.rstrip("/") + "/" + pkg_name for m in args.mirror_url],
        }
        log("基础包 fpk：%s（%d B，sha256 %s…）→ 由应用中心安装" % (pkg_name, size, digest[:12]))

        if not args.with_patch:
            manifest = {
                "schema": 2,
                "app": "s2hwctl",
                "kind": "fpk",
                "version": bver,
                "min_from": args.min_from,
                "published": time.strftime("%Y-%m-%d %H:%M"),
                "notes": notes.strip(),
                "size": size,
                "sha256": digest,
                "url": url,
                "mirrors": base["mirrors"],
            }
        else:
            if three_of(args.version) != three_of(bver):
                sys.exit("tar.gz 不允许跨三段号：patch %s 与 base %s 前三段不一致"
                         % (args.version, bver))
            pkg_name2 = "s2hw-update-%s.tar.gz" % args.version
            pkg_path2 = os.path.join(args.out, pkg_name2)
            stage = tempfile.mkdtemp(prefix="s2upd-")
            cmd_src = args.cmd_src or os.path.join(os.path.dirname(src), CMD_DIR)
            try:
                n = stage_copy(src, stage, args.version, cmd_src)
                log("共 %d 个文件，开始压缩 …" % n)
                names = make_tar(stage, pkg_path2)
            finally:
                shutil.rmtree(stage, ignore_errors=True)
            psize = os.path.getsize(pkg_path2)
            psha = sha256_of(pkg_path2)
            purl = pkg_name2 if not args.base_url else args.base_url.rstrip("/") + "/" + pkg_name2
            patch = {
                "kind": "tar.gz",
                "version": args.version,
                "min_base": three_of(bver),
                "size": psize,
                "sha256": psha,
                "url": purl,
                "mirrors": [m.rstrip("/") + "/" + pkg_name2 for m in args.mirror_url],
                "files": len(names),
            }
            log("补丁 tar.gz：%s（%d B，sha256 %s…）→ fpk 装完后就地覆盖"
                % (pkg_name2, psize, psha[:12]))
            # 顶层字段必须保持「老客户端能直接吃」的形态：kind=fpk + 基座版本/包。
            # 2.0.7 及更早的代码不认识 base/patch，只会看顶层：让它直接装 fpk 2.0.8；
            # 顶层绝不能写 "fpk+tar.gz" 或指向 tar.gz —— 旧版 apply 会把未知 kind
            # 当 tar.gz 解包，等于拿补丁跨三段硬盖，正是要禁掉的动作。
            manifest = {
                "schema": 3,
                "app": "s2hwctl",
                "kind": "fpk",
                "version": bver,
                "min_from": args.min_from,
                "published": time.strftime("%Y-%m-%d %H:%M"),
                "notes": notes.strip(),
                "size": size,
                "sha256": digest,
                "url": url,
                "mirrors": base["mirrors"],
                "latest": args.version,
                "base": base,
                "patch": patch,
            }
    else:
        pkg_name = "s2hw-update-%s.tar.gz" % args.version
        pkg_path = os.path.join(args.out, pkg_name)
        stage = tempfile.mkdtemp(prefix="s2upd-")
        cmd_src = args.cmd_src or os.path.join(os.path.dirname(src), CMD_DIR)
        try:
            n = stage_copy(src, stage, args.version, cmd_src)
            log("共 %d 个文件，开始压缩 …" % n)
            names = make_tar(stage, pkg_path)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        size = os.path.getsize(pkg_path)
        digest = sha256_of(pkg_path)
        url = pkg_name if not args.base_url else args.base_url.rstrip("/") + "/" + pkg_name
        manifest = {
            "schema": 1,
            "app": "s2hwctl",
            "kind": "tar.gz",
            "version": args.version,
            "min_base": three_of(args.version),
            "min_from": args.min_from,
            "published": time.strftime("%Y-%m-%d %H:%M"),
            "notes": notes.strip(),
            "size": size,
            "sha256": digest,
            "url": url,
            "mirrors": [m.rstrip("/") + "/" + pkg_name for m in args.mirror_url],
            "files": len(names),
        }
    if args.force:
        manifest["force"] = True

    # ---- 可选：系统层补丁（基础包），与本包并列发布 ----
    if args.system_pkg:
        sp = os.path.abspath(args.system_pkg)
        if not os.path.isfile(sp):
            sys.exit("系统补丁不存在：%s" % sp)
        sver = args.system_version
        if not sver:
            m = re.search(r"s2-base-pkg-([0-9][0-9A-Za-z.\-]*)\.run$", os.path.basename(sp))
            if not m:
                sys.exit("无法从文件名推导系统补丁版本，请显式传 --system-version")
            sver = m.group(1)
        sname = "s2-base-pkg-%s.run" % sver
        sdst = os.path.join(args.out, sname)
        if os.path.abspath(sdst) != sp:
            shutil.copy2(sp, sdst)
        ssize = os.path.getsize(sdst)
        ssha = sha256_of(sdst)
        manifest["system"] = {
            "type": "s2-base-pkg",
            "version": sver,
            "url": sname,
            "size": ssize,
            "sha256": ssha,
            "min_from": args.system_min_from,
            "reboot": bool(args.system_reboot),
        }
        log("系统补丁：%s（%d B，sha256 %s…）" % (sname, ssize, ssha[:12]))

    # ---- 可选：自愈包，与上面的载荷并列发布（不并进应用包）----
    if args.heal_pkg:
        hp = os.path.abspath(args.heal_pkg)
        if not os.path.isfile(hp):
            sys.exit("自愈包不存在：%s" % hp)
        hver = args.heal_version
        if not hver:
            m = re.search(r"([0-9]+(?:\.[0-9]+)+)", os.path.basename(hp))
            if not m:
                sys.exit("无法从文件名推导自愈版本，请显式传 --heal-version")
            hver = m.group(1)
        # 清单里的 url 必须是纯 ASCII：设备端下载用裸 urllib，不做 quote，
        # 中文文件名会在 http.client 编码阶段抛 UnicodeEncodeError。
        hname = "s2-heal-%s.run" % hver
        hdst = os.path.join(args.out, hname)
        if os.path.abspath(hdst) != hp:
            shutil.copy2(hp, hdst)
        hsize = os.path.getsize(hdst)
        hsha = sha256_of(hdst)
        manifest["heal"] = {
            "type": "s2-heal",
            "version": hver,
            "url": hname,
            "size": hsize,
            "sha256": hsha,
            "min_from": args.heal_min_from,
            "mode": args.heal_mode,
            "reboot": False,
        }
        log("自愈包：%s（%d B，sha256 %s…）" % (hname, hsize, hsha[:12]))

    # ---- 本次没带的段：沿用上一份 latest.json（防止漏参数把已发布的两段洗掉）----
    inherit_section(manifest, args.out, "system", bool(args.system_pkg), args.base_url)
    inherit_section(manifest, args.out, "heal", bool(args.heal_pkg), args.base_url)

    man_path = os.path.join(args.out, "latest.json")
    if not args.no_sign and os.path.isfile(args.key):
        if sign_dict is None:
            sys.exit("签名模块不可用：%s（联调可加 --no-sign）" % SIGN_ERR)
        try:
            manifest = sign_dict(manifest, args.key)
            log("清单已签名（ed25519，sig %s…）" % manifest["sig"][:16])
        except Exception as e:
            sys.exit("清单签名失败：%s（本地联调可加 --no-sign）" % e)
    elif not args.no_sign:
        log("⚠ 没找到私钥 %s，清单未签名 —— 设备端会拒绝系统载荷，只能推应用层" % args.key)

    with open(man_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
        f.write("\n")

    log("包体：%s（%.2f MB）" % (pkg_path, size / 1048576.0))
    log("sha256：%s" % digest)
    log("清单：%s" % man_path)
    log("上传 %s 与 latest.json 到同一目录即可发布" % pkg_name)


if __name__ == "__main__":
    main()
