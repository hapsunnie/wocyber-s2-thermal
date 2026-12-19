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
    4) 应用中心 更新 PostgreSQL appcenter.app 里这一行的 version、name 尾部版本、
                i18n 介绍标题里的版本串，并把 is_stop 复位（界面读的是库，不是磁盘清单；
                旧值先快照成 json，带 rollback_sql）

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


# ---------------------------------------------------------------- 4) 应用中心记录
# 应用中心的「当前版本 / 名称」不读 /var/apps/<app>/manifest —— 它在安装 fpk 时把
# version、name 写进 PostgreSQL 的 appcenter.app 表，之后一律读这张表。所以只在磁盘
# 清单上盖章，界面永远停在 fpk 那次安装的版本。这里补一步：按 app_name 单行更新
# 两列（version、name 尾部的版本串），改前把旧值快照成 json + 可直接回滚的 sql。
AC_DB = "appcenter"
AC_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")


def _psql(sql, tmpdir, timeout=30):
    """以 postgres 身份跑一条 SQL。用临时文件传语句，避免引号在多层 shell 里失真。"""
    path = os.path.join(tmpdir, "s2post-%d.sql" % int(time.time() * 1000))
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(sql.rstrip("\n") + "\n")
        r = run(["runuser", "-u", "postgres", "--", "psql", "-d", AC_DB,
                 "-At", "-q", "-v", "ON_ERROR_STOP=1", "-f", path], timeout=timeout)
    except Exception as e:
        log("⚠ 连不上应用中心数据库：%r" % (e,))
        return None
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
    if not r or r.returncode != 0:
        log("⚠ 数据库查询失败：%s" % (((r.stderr or r.stdout) if r else "")[-180:].strip()))
        return None
    return (r.stdout or "").strip()


def sync_appcenter(root, version, upd, notes=""):
    """让应用中心的显示与真实安装一致。

    详情页那一屏的字来自四个不同字段，少改一个就会错位（出现过「当前版本 2.0.12、
    标题还是 2.0.4」）：
        app.version                      → 「当前版本」
        app.name                         → 列表里的名字
        i18n.zh-CN.DisplayName           → 详情页标题（和 name 同形但是独立字段）
        i18n.zh-CN.Desc 开头「· x.y.z」  → 应用介绍首行
        i18n.zh-CN.ChangeLog             → 更新说明
    另外 app.is_stop 记的是「是否被停过」，在线升级是应用自己重启的，应用中心不会跟着
    复位，界面就会显示成「启用」（看着像待启用）—— 升级成功后置 false。
    """
    ver = str(version or "").strip()
    if not AC_VERSION_RE.match(ver):
        log("版本串不合法（%r），跳过应用中心记录同步" % (ver,))
        return
    app = os.path.basename(root.rstrip("/")) or "s2hwctl"

    cols = _psql("select count(*) from information_schema.columns "
                 "where table_name='app' and column_name in "
                 "('version','name','is_stop','i18n_matadata');", upd)
    if cols is None:
        return
    if cols.strip() != "4":
        log("⚠ 应用中心表结构与预期不符（version/name/is_stop/i18n_matadata 列不全），跳过")
        return

    raw = _psql("select json_build_object('id', id, 'version', version, 'name', name, "
                "'is_stop', is_stop, 'i18n', i18n_matadata::jsonb)::text "
                "from app where app_name = '%s';" % app, upd)
    if raw is None:
        return
    if not raw:
        log("应用中心没有 %s 的记录（可能不是经应用中心安装），跳过" % app)
        return
    try:
        cur = json.loads(raw)
    except Exception as e:
        log("⚠ 应用中心记录解析失败：%r" % (e,))
        return

    i18n = cur.get("i18n") or {}
    zh = i18n.get("zh-CN") or {}
    cur_ver, cur_name = str(cur.get("version") or ""), str(cur.get("name") or "")
    cur_stop = bool(cur.get("is_stop"))
    cur_dn = str(zh.get("DisplayName") or "")
    cur_desc = str(zh.get("Desc") or "")
    cur_cl = str(zh.get("ChangeLog") or "")

    new_ver = ver
    new_name = re.sub(r"\d+\.\d+\.\d+$", ver, cur_name) if cur_name else cur_name
    new_dn = re.sub(r"\d+\.\d+\.\d+$", ver, cur_dn) if cur_dn else cur_dn
    new_desc = re.sub(r"·[ \t]*\d+\.\d+\.\d+", "· " + ver, cur_desc, count=1) if cur_desc else cur_desc
    note = " ".join(str(notes or "").split())
    if len(note) > 120:
        note = note[:120] + "…"
    if cur_cl.startswith("v" + ver):
        new_cl = cur_cl
    elif note:
        new_cl = "v%s｜%s｜%s" % (ver, note, cur_cl)
    else:
        new_cl = "v%s｜%s" % (ver, cur_cl)

    changed = [k for k, a, b in (("当前版本", cur_ver, new_ver),
                                 ("名称", cur_name, new_name),
                                 ("标题", cur_dn, new_dn),
                                 ("介绍标题", cur_desc, new_desc),
                                 ("更新说明", cur_cl, new_cl)) if a != b]
    if cur_stop:
        changed.append("启用状态")
    if not changed:
        log("应用中心记录已是 v%s（版本/标题/介绍/更新说明/启用状态），未改动" % ver)
        return

    snap = os.path.join(upd, "appcenter-prev-%s.json" % time.strftime("%Y%m%d-%H%M%S"))
    try:
        with open(snap, "w", encoding="utf-8", newline="\n") as f:
            json.dump({"id": cur.get("id"), "version": cur_ver, "name": cur_name,
                       "is_stop": cur_stop, "i18n": i18n,
                       "rollback_sql":
                           "update app set version=%s, name=%s, is_stop=%s, i18n_matadata=%s::jsonb "
                           "where id=%s;" % (_sql_quote(cur_ver), _sql_quote(cur_name),
                                             "true" if cur_stop else "false",
                                             _sql_quote(json.dumps(i18n, ensure_ascii=False)),
                                             cur.get("id"))},
                      f, ensure_ascii=False, indent=1)
        log("应用中心旧记录已备份：%s" % snap)
    except Exception as e:
        log("⚠ 备份旧记录失败（%r），本次不改数据库" % (e,))
        return

    new_zh = dict(zh)
    if new_dn:
        new_zh["DisplayName"] = new_dn
    if new_desc:
        new_zh["Desc"] = new_desc
    if new_cl:
        new_zh["ChangeLog"] = new_cl
    new_i18n = dict(i18n)
    new_i18n["zh-CN"] = new_zh

    out = _psql("update app set version = %s, name = %s, is_stop = false, "
                "i18n_matadata = %s::jsonb where app_name = %s "
                "returning version, name, is_stop, "
                "i18n_matadata::jsonb #>> '{zh-CN,DisplayName}';"
                % (_sql_quote(new_ver), _sql_quote(new_name),
                   _sql_quote(json.dumps(new_i18n, ensure_ascii=False)), _sql_quote(app)), upd)
    if out is None:
        log("⚠ 应用中心记录未更新（数据库拒绝），界面仍是 v%s" % cur_ver)
        return
    log("应用中心记录已同步：%s → %s（%s；回滚见 %s 里的 rollback_sql）"
        % (cur_ver, ver, "、".join(changed), os.path.basename(snap)))


def _sql_quote(s):
    return "'" + str(s or "").replace("'", "''") + "'"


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
        sync_appcenter(root, version, upd, app.get("notes"))
    else:
        log("本次没有应用层变更，只对齐卡片")
    sync_cards(root)
    log("收尾结束")
    return 0


if __name__ == "__main__":
    sys.exit(main())
