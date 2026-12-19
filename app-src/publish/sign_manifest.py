#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S2 硬件管家 —— 清单签名工具（s2update-sign-1.0.0）

私钥只在本机，公钥进应用包：设备验签失败就整份清单不采用，系统载荷（基础包/自愈包）
一律拒绝。

用法：

    # 1) 第一次：生成密钥对（私钥 publish/keys/s2update.key，公钥写进 app/server/）
    python publish\\sign_manifest.py --keygen

    # 2) 给清单签名（就地改写 update/latest.json，追加 sig / sig_alg）
    python publish\\sign_manifest.py --manifest update\\latest.json

    # 3) 用应用里的公钥复核
    python publish\\sign_manifest.py --manifest update\\latest.json --verify

注意：
· publish/keys/s2update.key 绝对不能进仓库（见 publish/keys/.gitignore）。
  丢了私钥只能重新生成并让所有设备装一次带新公钥的包；
· build_update.py 在私钥存在时会自动调用本工具签名，不需要手动跑第二步。
"""

import argparse
import base64
import json
import os
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "app", "server"))

import ed25519          # noqa: E402
import s2update         # noqa: E402

DEF_KEY = os.path.join(HERE, "keys", "s2update.key")
DEF_PUB = os.path.join(ROOT, "app", "server", "s2update_pubkey.txt")


def log(msg):
    print("[sign] " + msg, flush=True)


def keygen(path, pub_out, force=False):
    if os.path.exists(path) and not force:
        sys.exit("私钥已存在：%s（确要覆盖请加 --force，覆盖后旧设备全部失效）" % path)
    seed = os.urandom(32)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="ascii", newline="\n") as f:
        f.write(seed.hex() + "\n")
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        pass
    pub = ed25519.publickey(seed)
    os.makedirs(os.path.dirname(pub_out), exist_ok=True)
    with open(pub_out, "w", encoding="utf-8", newline="\n") as f:
        f.write("# S2 硬件管家 更新清单验签公钥（ed25519，由 publish/sign_manifest.py --keygen 生成）\n")
        f.write("# 对应私钥只在本机，切勿提交；换公钥必须随应用包发布一次\n")
        f.write(pub.hex() + "\n")
    log("私钥：%s" % path)
    log("公钥：%s" % pub_out)
    log("公钥指纹：%s" % pub.hex())
    return pub


def load_key(path):
    if not os.path.isfile(path):
        sys.exit("私钥不存在：%s（先跑 --keygen）" % path)
    hx = "".join(c for c in open(path, encoding="ascii").read() if c in "0123456789abcdefABCDEF")
    if len(hx) != 64:
        sys.exit("私钥文件格式不对（应为 64 位 hex）")
    return bytes.fromhex(hx)


def sign_dict(man, key_path):
    """就地给清单 dict 加 sig_alg / sig，返回该 dict。"""
    seed = load_key(key_path)
    man["sig_alg"] = s2update.SIG_ALG
    man.pop("sig", None)
    sig = ed25519.sign(s2update.sig_payload(man), seed)
    man["sig"] = base64.b64encode(sig).decode("ascii")
    return man


def sign_manifest(path, key_path):
    man = json.load(open(path, encoding="utf-8"))
    man = sign_dict(man, key_path)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(man, f, ensure_ascii=False, indent=2)
        f.write("\n")
    log("已签名：%s（%s v%s，sig %s…）"
        % (path, man.get("app"), man.get("version"), man["sig"][:16]))
    return man


def verify_manifest(path, pub_path):
    man = json.load(open(path, encoding="utf-8"))
    s2update.PUBKEY_FILE = pub_path
    pub = s2update.load_pubkey()
    if not pub:
        sys.exit("公钥文件为空或格式不对：%s" % pub_path)
    ok, why = s2update.verify_manifest(man, pub)
    log(("验签通过：%s v%s" % (man.get("app"), man.get("version")))
        if ok else ("验签失败：%s" % why))
    return ok


def main():
    ap = argparse.ArgumentParser(description="S2 硬件管家清单签名 / 验签 / 生成密钥")
    ap.add_argument("--keygen", action="store_true", help="生成密钥对（写入私钥与公钥文件）")
    ap.add_argument("--force", action="store_true", help="密钥已存在时覆盖（危险）")
    ap.add_argument("--key", default=DEF_KEY, help="私钥路径")
    ap.add_argument("--pub", default=DEF_PUB, help="公钥输出/校验路径")
    ap.add_argument("--manifest", default="", help="要签名的 latest.json")
    ap.add_argument("--verify", action="store_true", help="只验签，不改文件")
    args = ap.parse_args()

    if args.keygen:
        keygen(args.key, args.pub, args.force)
        return
    if not args.manifest:
        sys.exit("需要 --manifest update\\latest.json（或 --keygen）")
    if args.verify:
        sys.exit(0 if verify_manifest(args.manifest, args.pub) else 1)
    sign_manifest(args.manifest, args.key)


if __name__ == "__main__":
    main()
