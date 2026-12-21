# -*- coding: utf-8 -*-
"""重算 wocyber-s2-thermal 仓库全量 SHA256SUMS（根 + pkg/）。

用法（仓库根目录或任意目录均可）：
    python tool/生成-SHA256SUMS.py

产物：
    <仓库根>/SHA256SUMS.txt      sha256  相对路径  (大小 B)      覆盖 SCOPE 目录 + ROOT_FILES
    <仓库根>/pkg/SHA256SUMS.txt  sha256  相对 pkg/ 的路径        仅 pkg/ 目录

约定期：
    - 忽略 .git、__pycache__、.gitkeep，以及清单文件自身
    - 换行统一 LF，按路径排序，方便 diff
    - 发版后重跑一次即可，勿手改清单
"""
import io
import os
import hashlib

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SCOPE = ['dtb', 'pkg', 'tool', 'docs', 'etc', 'update', 'update-v2']
ROOT_FILES = [
    'README.md',
    'LICENSE',
    '硬件管家-内置在线升级说明.html',
    '在线更新卡片-安装与使用说明.html',
]
SKIP_DIRS = {'.git', '__pycache__'}
SKIP_NAMES = {'SHA256SUMS.txt', '.gitkeep'}


def sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def walk_scope():
    out = []
    for name in ROOT_FILES:
        p = os.path.join(REPO, name)
        if os.path.isfile(p):
            out.append((name, p))
    for d in SCOPE:
        base = os.path.join(REPO, d)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(x for x in dirnames if x not in SKIP_DIRS)
            for f in sorted(filenames):
                if f in SKIP_NAMES:
                    continue
                p = os.path.join(dirpath, f)
                out.append((os.path.relpath(p, REPO).replace(os.sep, '/'), p))
    return out


def read_old_lines(path):
    """旧清单 -> {路径: 整行}，用于打印差异。路径取第 2 列。"""
    d = {}
    if not os.path.isfile(path):
        return d
    for line in io.open(path, encoding='utf-8'):
        line = line.strip()
        if not line or '  ' not in line:
            continue
        rel = line.split('  ', 1)[1]
        if rel.endswith(')') and '  (' in rel:
            rel = rel.rsplit('  (', 1)[0]
        d[rel] = line
    return d


# ---- 根清单 ----
entries = [(rel, p) for rel, p in walk_scope()]
new_lines = ['%s  %s  (%d B)' % (sha(p), rel, os.path.getsize(p)) for rel, p in entries]
new_lines.sort(key=lambda s: s.split('  ', 1)[1])

root_sum = os.path.join(REPO, 'SHA256SUMS.txt')
old = read_old_lines(root_sum)
new_map = {l.split('  ', 1)[1].rsplit('  (', 1)[0]: l for l in new_lines}
added = sorted(set(new_map) - set(old))
removed = sorted(set(old) - set(new_map))
changed = sorted(k for k in set(new_map) & set(old)
                 if new_map[k].split('  ', 1)[0] != old[k].split('  ', 1)[0])

with io.open(root_sum, 'w', encoding='utf-8', newline='\n') as f:
    f.write('\n'.join(new_lines) + '\n')

# ---- pkg/SHA256SUMS.txt ----
pkg_dir = os.path.join(REPO, 'pkg')
pkg_lines = []
for dirpath, dirnames, filenames in os.walk(pkg_dir):
    dirnames[:] = sorted(x for x in dirnames if x not in SKIP_DIRS)
    for f in sorted(filenames):
        if f in SKIP_NAMES:
            continue
        p = os.path.join(dirpath, f)
        pkg_lines.append((sha(p), os.path.relpath(p, pkg_dir).replace(os.sep, '/')))
pkg_lines.sort(key=lambda t: t[1])
with io.open(os.path.join(pkg_dir, 'SHA256SUMS.txt'), 'w', encoding='utf-8', newline='\n') as f:
    for h, n in pkg_lines:
        f.write('%s  %s\n' % (h, n))

# ---- 汇报 ----
print('仓库：%s' % REPO)
print('根清单：%d 条   新增 %d / 消失 %d / 哈希变动 %d'
      % (len(new_lines), len(added), len(removed), len(changed)))
for tag, items in (('新增', added), ('消失', removed), ('变动', changed)):
    for it in items:
        print('  %s  %s' % (tag, it))
print('pkg 清单：%d 条' % len(pkg_lines))
