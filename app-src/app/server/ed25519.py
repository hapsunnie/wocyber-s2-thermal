#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S2 硬件管家 —— 纯 Python ed25519（ed25519-py-1.0.0）

只依赖 hashlib，不引入 cryptography / pynacl —— 设备上不需要装任何东西。

对外三个函数：
    publickey(seed32)        -> 32 字节公钥
    sign(msg, seed32)        -> 64 字节签名
    verify(msg, sig64, pk32) -> bool

算法按 RFC 8032 实现：曲线 edwards25519，SHA-512，扩展坐标做点加（最后只归一化一次，
单次验签在 ARM 上也是毫秒级）。
"""

import hashlib

q = 2 ** 255 - 19
l = 2 ** 252 + 27742317777372353535851937790883648493          # 群的阶
d = -121665 * pow(121666, q - 2, q) % q
I = pow(2, (q - 1) // 4, q)


def _H(m):
    return hashlib.sha512(m).digest()


def _sha512_int(m):
    return int.from_bytes(_H(m), "little")


# ---------------------------------------------------------------- 点运算（扩展坐标）
def _add(P, Q):
    X1, Y1, Z1, T1 = P
    X2, Y2, Z2, T2 = Q
    A = (Y1 - X1) * (Y2 - X2) % q
    B = (Y1 + X1) * (Y2 + X2) % q
    C = T1 * 2 * d * T2 % q
    D = Z1 * 2 * Z2 % q
    E = B - A
    F = D - C
    G = D + C
    H = B + A
    return (E * F % q, G * H % q, F * G % q, E * H % q)


def _mul(P, e):
    """标量乘：从高位到低位做 double-and-add。"""
    R = (0, 1, 1, 0)                     # 单位元
    if e == 0:
        return R
    for bit in bin(e)[2:]:
        R = _add(R, R)
        if bit == "1":
            R = _add(R, P)
    return R


_BY = 4 * pow(5, q - 2, q) % q


def _recover_x(y, sign):
    if y >= q:
        return None
    x2 = (y * y - 1) * pow(d * y * y + 1, q - 2, q) % q
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (q + 3) // 8, q)
    if (x * x - x2) % q != 0:
        x = x * I % q
    if (x * x - x2) % q != 0:
        return None
    if (x & 1) != sign:
        x = q - x
    return x


_BX = _recover_x(_BY, 0)
_B = (_BX, _BY, 1, _BX * _BY % q)


def _encode_point(P):
    X, Y, Z, _ = P
    zi = pow(Z, q - 2, q)
    x = X * zi % q
    y = Y * zi % q
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def _decode_point(s):
    if len(s) != 32:
        return None
    y = int.from_bytes(s, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % q)


# ---------------------------------------------------------------- 对外接口
def _expand(seed):
    if len(seed) != 32:
        raise ValueError("seed 必须是 32 字节")
    h = _H(seed)
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 255) - 1          # 清最高位（RFC 8032：a[31] &= 127）
    a |= (1 << 254)              # 置次高位（a[31] |= 64）
    a &= ~7                      # 清低三位（a[0] &= 248）
    return a, h[32:]


def publickey(seed):
    a, _ = _expand(seed)
    return _encode_point(_mul(_B, a))


def sign(msg, seed):
    a, prefix = _expand(seed)
    pk = publickey(seed)
    r = _sha512_int(prefix + msg) % l
    R = _encode_point(_mul(_B, r))
    k = _sha512_int(R + pk + msg) % l
    S = (r + k * a) % l
    return R + S.to_bytes(32, "little")


def verify(msg, sig, pk):
    if len(sig) != 64 or len(pk) != 32:
        return False
    Rs = _decode_point(sig[:32])
    A = _decode_point(pk)
    if Rs is None or A is None:
        return False
    S = int.from_bytes(sig[32:], "little")
    if S >= l:
        return False
    k = _sha512_int(sig[:32] + pk + msg) % l
    left = _mul(_B, S)
    right = _add(Rs, _mul(A, k))
    return _encode_point(left) == _encode_point(right)
