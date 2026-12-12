# 排障与退出码

---

## 1. 退出码

### 迁移总控

| 码 | 含义 | 处理 |
|---|---|---|
| 0 | 全链通过 | — |
| 10 | 前置检查失败（非 root / 机型不符 / 三件套缺件） | 按打印的提示补 |
| 11 | 已是终态，无需迁移（幂等短路） | 正常，不用管 |
| 20 | 清理没跑干净 | 跑 `--status` 看哪一段还有残留 |
| 21 | 闸门 A 未过：旧族入口仍在 | 看 `--verify-old-clean` 的 `✘` 行 |
| 30 | base 安装/修复失败 | 看 base 输出的 `❌` 行 |
| 31 | 闸门 B 未过：落点与清单不一致 | 先确认旧甲已净，再看是否无写权限 |
| 40 | 自愈收敛失败 | 看自愈安装输出 |
| 41 / 42 | 闸门 C 未过：`--status` / `--audit` 不一致 | 看具体偏差项 |
| 50 | 终验未过：新族落完但仍有旧入口 | 人工看入口面，必要时 `--rollback` |

### 清理脚本

| 码 | 含义 |
|---|---|
| 0 | 成功 / 旧甲已净 |
| 1 | 前置失败（非 root、快照写不了、回滚目录不存在） |
| 2 | `--verify-old-clean` 仍有旧族残留 |
| 3 | 参数错误 |

### base / 自愈

`--status` / `--audit` 一律：`0` 一致，非 0 有偏差。带 `❌` 的行就是偏差项。

---

## 2. 按现象查

### 总控显示「自愈：未找到」

先看总控打的那行提示。三种可能：

1. 目录里只有旧族（`S2自愈-1.x`）→ 会提示「属旧族 1.x，已忽略；本链只装 2.0 及以上」。
2. 目录里一个自愈包都没有 → 放到总控同目录，或用 `--heal=路径`。
3. 文件名不是 `S2自愈-<版本>` 形式，且包头没有 `#S2PKG ... ver=` → 版本读不出来，被判为非法。改名即可。

### 闸门 A 一直返回 21

`--verify-old-clean` 会列出命中的入口面。按类型处理：

| 命中类型 | 处理 |
|---|---|
| `文本引用 /etc/crontab`、`/etc/cron.d/*`、`/var/spool/cron/crontabs/*` | 由 `--apply` 自动注释；若仍命中，检查是否 immutable |
| `文本引用 /etc/rc.local` | 同上 |
| `文本引用 /etc/udev/rules.d/*` | 删除规则后 `udevadm control --reload-rules` |
| `厂商规则 /lib/...` | 脚本不改 `/lib`：卸载对应包，或手工删该文件后 reload |
| `软链` | 记录后删除即可 |
| `其它单元` | 把该单元里对旧名的 `Wants/Requires/ExecStart` 去掉 |
| `进程 PID` | `--apply` 会按绝对路径匹配后终止，不会误杀 `grep` / `vim` |

### 闸门 B 一直返回 31

`base --status` 会打印六项，`❌` 就是偏差项。最常见两种：

- **`/boot/fnEnv.txt  fdtfile=<行缺失>`**：fnEnv 里没有 `fdtfile=` 这行。base 的 `setkey` 会追加，但如果 `/boot` 是只读挂载，追加会失败——脚本会尝试 `remount,rw` 并在结束时恢复 `ro`，若 remount 失败会打 `⚠`。
- **`scsi-rescan.service 未 enable`**：`systemctl enable` 失败，通常是单元文件权限或 systemd 处于 degraded。手工 `systemctl enable scsi-rescan.service` 看真实报错。

### 开机白等约三分钟

`/run/s2-heal-installing` 有残标，且没有 pid（老版安装器 touch 出来的空标记），只能按 600 s 老化。2.0.2 起会先读 pid 判死，属主不在就即时清。临时处理：

```sh
ls -l /run/s2-heal-installing
rm -f /run/s2-heal-installing
```

### 重启后 dtb 又变回旧值

说明旧甲还有活入口，通常是这两处漏了：

```sh
grep -rn 'dtb-guard\|fix-fnenv\|boot-watch' /etc/rc.local /etc/crontab /etc/cron.d /etc/udev/rules.d 2>/dev/null
```

跑一次 `--verify-old-clean` 会直接列出来。

### 迁移后 HDMI 上没有开机信息流

S2 的开机自检信息流与 IP 显示走 HDMI，这条输出必须保持启用。若不见了：

1. 确认 `/boot/fnEnv.txt` 的 `fdtfile` 指向 `rk3568-wocyber-s2-r2.dtb`；
2. 确认 dtb 指纹与清单一致（`base --status`）；
3. 必要时回滚到迁移前快照再排查。

---

## 3. 回滚

```sh
sudo bash S2自愈-2.0.2.run --revert                  # 撤新自愈
sudo bash S2旧补丁清理-1.2.10.sh --rollback           # 旧甲按快照放回（默认最近一次）
sudo bash S2旧补丁清理-1.2.10.sh --rollback /var/lib/s2-migrate/20261212-101500
```

回滚只还原**清理脚本动过的部分**（单元、drop-in、被注释的配置行、enable/active 状态）。base 不提供回退。

---

## 4. 收集现场信息

报问题时带上这些：

```sh
cat /proc/device-tree/model
grep fdtfile /boot/fnEnv.txt
sha256sum /boot/dtb/rockchip/*.dtb
systemctl status s2-heal-base.service --no-pager
sudo bash S2旧补丁清理-1.2.10.sh --status
sudo bash s2-base-pkg-1.0.4.run --status
sudo bash S2自愈-2.0.2.run --status
journalctl -u s2-heal -u s2-heal-audit --no-pager -n 100
ls -l /var/log/s2-migrate-*.log | tail -3
```

---

## 5. 沙箱自测（开发者）

三个脚本都支持 `S2_ROOT` 重定向，可以在不碰真机的情况下跑：

```sh
# 造一个假的根
export S2_ROOT=/tmp/s2r

# systemctl 打桩：状态记在 /tmp/s2stub/state/<unit>.en|.ac
mkdir -p /tmp/s2stub/bin /tmp/s2stub/state
cat > /tmp/s2stub/bin/systemctl <<'EOF'
#!/bin/sh
# 极简桩：is-enabled / is-active / enable / disable / daemon-reload
EOF

PATH=/tmp/s2stub/bin:$PATH bash S2旧补丁清理-1.2.10.sh --status
```

注意：base 的 `setkey` 分支（`/boot/fnEnv.txt`）读的是绝对路径，不跟随 `S2_ROOT`，所以在沙箱里这一项会一直显示偏差——这是沙箱限制，不是逻辑问题。