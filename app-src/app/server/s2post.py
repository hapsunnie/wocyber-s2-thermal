#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""s2post —— 在线升级收尾（s2post-1.0.0）

为什么单独一个文件、而不是写在 s2update_apply.py 里：

    升级器在内存里跑的是「升级前」那份代码。升级过程中新加的任何步骤，
    在老进程里根本不存在，所以只有「从包含该步骤的版本往上走」才会执行 ——
    这就是 2.0.5 一步升到 2.0.8 时，回调没同步、清单没盖章的原因。

    把收尾动作放进随每个包一起发布、升级完立刻由**新代码**执行的 s2post.py，
    不论从多老的版本跳过来，都会用最新逻辑补齐这几步，不会再跳过关键版本。

三件事，彼此独立，任何一步失败只记日志、不判升级失败（代码已经换好并跑起来了）：

    1) cmd      同步应用中心回调 install_callback / uninstall_callback
                与 s2hw-daemon 同一套护栏：内容相同跳过 → bash -n 预检 →
                tar 备份 → 换 → sync
    2) manifest 给应用中心清单盖章：version、display_name 尾部版本、changelog 首条
                checksum / desc 正文 / service_port / ctl_stop 一律不碰
    3) cards    把随包卡片里 auto_update: true 的对齐到 /usr/local/share/s2-cards/
                （应用启动时也会对齐一次，这里只是让升级后立刻生效）

    说明：第四段版本号只用于不经应用中心的轻量修补（就地覆盖代码，不写应用中心
    数据库）；凡涉及 install / uninstall 回调的变更，必须走应用中心 fpk 安装，
    中心库的版本与介绍由应用中心自己写，本脚本不碰 PostgreSQL。

用法（由 s2update_apply.py 调用，也可手工补跑）：
    python3 s2post.py --job /vol1/@appdata/s2hwctl/update/job.json \
                      --stage /vol1/@appdata/s2hwctl/update/stage
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

CMD_FILES = ("install_callback", "uninstall_callback")
S2_CARDS = os.environ.get("S2_CARDS_DIR", "/usr/local/share/s2-cards")
DEFAULT_APP_ROOT = os.environ.get("S2_APP_ROOT", "/vol1/@appcenter/s2hwctl")


def log(msg):
    print("[s2post %s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def run(cmd, timeout=120):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        log("执行失败 %r：%r" % (cmd, e))
        return None


def app_cmd_dir(root):
    """应用中心回调目录。

    S2_APP_CMD 的语义是「cmd/main 这个文件的路径」（cmd/main 把它注入给子进程），
    不是目录 —— 直接拿来当目录会在老版本上建出 cmd/main 目录，所以这里一律取 dirname，
    并且只认 basename 为 cmd 的那一层，其余情况回落到默认落点。
    """
    v = (os.environ.get("S2_APP_CMD") or "").strip()
    if v:
        d = os.path.dirname(v.rstrip("/"))
        if os.path.basename(d) == "cmd":
            return d
    name = os.path.basename(root.rstrip("/")) or "s2hwctl"
    return "/var/apps/%s/cmd" % name


def manifest_path(root):
    p = os.environ.get("S2_HUB_MANIFEST")
    if p:
        return p
    name = os.path.basename(root.rstrip("/")) or "s2hwctl"
    return "/var/apps/%s/manifest" % name


# ---------------------------------------------------------------- 1) 回调
def sync_cmd(stage, root, upd):
    src = os.path.join(stage, "cmd")
    if not os.path.isdir(src):
        log("包内没有 cmd/，跳过回调同步")
        return
    dst = app_cmd_dir(root)
    todo = []
    for name in CMD_FILES:
        sp, dp = os.path.join(src, name), os.path.join(dst, name)
        if not os.path.isfile(sp):
            continue
        try:
            if os.path.isfile(dp) and open(sp, "rb").read() == open(dp, "rb").read():
                continue
        except Exception:
            pass
        todo.append((name, sp, dp))
    if not todo:
        log("应用回调已是最新，未改动")
        return

    for name, sp, _ in todo:
        r = run(["bash", "-n", sp], timeout=30)
        if not r or r.returncode != 0:
            log("⚠ 回调预检失败（%s），本次不改回调：%s"
                % (name, ((r.stderr or r.stdout) if r else "")[-200:]))
            return

    bak = os.path.join(upd, "cmd-prev-%s.tar.gz" % time.strftime("%Y%m%d-%H%M%S"))
    present = [n for n in CMD_FILES if os.path.isfile(os.path.join(dst, n))]
    if present:
        r = run(["tar", "czf", bak, "-C", dst] + present, timeout=120)
        if not r or r.returncode != 0:
            log("⚠ 备份现有回调失败，本次不改回调")
            return
        log("回调已备份：%s" % bak)

    try:
        os.makedirs(dst, exist_ok=True)
        for name, sp, dp in todo:
            shutil.copy2(sp, dp)
            os.chmod(dp, 0o755)
            log("应用回调已更新：cmd/%s" % name)
        run(["sync"], timeout=30)
    except Exception as e:
        log("⚠ 回调写入失败：%r" % (e,))


# ---------------------------------------------------------------- 2) 清单盖章
def stamp_manifest(root, version, notes):
    path = manifest_path(root)
    ver = str(version or "").strip()
    if not ver or not os.path.isfile(path):
        log("清单不存在或版本为空，跳过盖章")
        return
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except Exception as e:
        log("⚠ 清单读不出来，跳过盖章：%r" % (e,))
        return

    note = " ".join(str(notes or "").split())
    if len(note) > 180:
        note = note[:180] + "…"
    changed, out = [], []
    for ln in lines:
        m = re.match(r"^(\s*version\s*=\s*)(.*)$", ln)
        if m and m.group(2).strip() != ver:
            out.append(m.group(1) + ver)
            changed.append("version")
            continue
        m = re.match(r"^(\s*display_name\s*=\s*)(.*?)(\d+\.\d+\.\d+)\s*$", ln)
        if m and m.group(3) != ver:
            out.append(m.group(1) + m.group(2) + ver)
            changed.append("display_name")
            continue
        m = re.match(r"^(\s*changelog\s*=\s*)(.*)$", ln)
        if m and not m.group(2).startswith("v" + ver):
            head = ("v%s｜%s｜" % (ver, note)) if note else ("v%s｜" % ver)
            out.append(m.group(1) + head + m.group(2))
            changed.append("changelog")
            continue
        out.append(ln)
    if not changed:
        log("清单已是 v%s，未改动" % ver)
        return

    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(out) + "\n")
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o644)
        except Exception:
            pass
        log("应用清单已盖章：%s（%s）" % (ver, "、".join(changed)))
    except Exception as e:
        log("⚠ 清单写入失败（不影响升级）：%r" % (e,))
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


# ---------------------------------------------------------------- 3) 随包卡片
def sync_cards(root):
    src = os.path.join(root, "cards")
    if not os.path.isdir(src):
        return
    for cid in sorted(os.listdir(src)):
        d = os.path.join(src, cid)
        cj = os.path.join(d, "card.json")
        if not os.path.isfile(cj):
            continue
        try:
            with open(cj, encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            continue
        if not meta.get("auto_update"):
            continue
        dst = os.path.join(S2_CARDS, cid)
        try:
            os.makedirs(dst, exist_ok=True)
            n = 0
            for name in sorted(os.listdir(d)):
                sp = os.path.join(d, name)
                if not os.path.isfile(sp):
                    continue
                shutil.copy2(sp, os.path.join(dst, name))
                if name.endswith(".sh"):
                    os.chmod(os.path.join(dst, name), 0o755)
                n += 1
            log("随包卡片已对齐：%s（%d 个文件）" % (cid, n))
        except Exception as e:
            log("⚠ 卡片对齐失败（%s）：%r" % (cid, e))


def main():
    ap = argparse.ArgumentParser(description="在线升级收尾")
    ap.add_argument("--job", required=True, help="job.json 路径")
    ap.add_argument("--stage", default="", help="解包目录（含 cmd/ cards/）")
    args = ap.parse_args()

    try:
        with open(args.job, encoding="utf-8") as f:
            job = json.load(f)
    except Exception as e:
        log("读 job 失败：%r" % (e,))
        return 1

    root = job.get("root") or DEFAULT_APP_ROOT
    upd = os.path.join(job.get("var") or os.path.dirname(args.job), "update")
    stage = args.stage or os.path.join(upd, "stage")
    app = job.get("app") or {}
    version = str(app.get("version") or job.get("version") or "")
    log("收尾开始：root=%s version=%s stage=%s" % (root, version, stage))

    if app:
        sync_cmd(stage, root, upd)
        stamp_manifest(root, version, app.get("notes"))
    else:
        log("本次没有应用层变更，只对齐卡片")
    sync_cards(root)
    log("收尾结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
