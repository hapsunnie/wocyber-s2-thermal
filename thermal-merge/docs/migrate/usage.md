# 使用手册

---

## 0. 四个包里该跑哪一个

| 你的情况 | 跑什么 |
|---|---|
| 老机器，装着旧自愈（1.0.x / 1.1.17-r*），要换新 dtb + 新自愈 | `S2迁移总控-1.0.8.sh --apply --yes` |
| 已在 base + 自愈 2.x 上，只想升包 | 按 §5 的顺序单独跑 base / 自愈 |
| 只想确认「旧自愈清干净了没」 | `S2旧补丁清理-1.2.10.sh --verify-old-clean` |
| 只想看现状，不改 | 四个包各自 `--status` |

---

## 1. 准备

> 适用范围：已经打过早期 dtb 补丁、能正常安装 fpk 应用的智小惠 S2。
>
> 推荐入口：先装最新版 `S2硬件管家-2.0.4.fpk`，用该应用最下方的**「脚本修复」窗口**逐个运行这些包，全程不需要 SSH。也兼容 SSH 终端 `sudo bash <包名>`，两种入口是同一份脚本。

1. 四个包放同一目录（文件名不要改，总控靠名字识别）：

```
S2旧补丁清理-1.2.10.sh
s2-base-pkg-1.0.4.run
S2自愈-2.0.2.run
S2迁移总控-1.0.8.sh
```

2. 校验指纹：

```sh
cd pkg && sha256sum -c SHA256SUMS.txt
```

3. 确认机型：

```sh
cat /proc/device-tree/model        # 应为 WOCYBER S2
```

---

## 2. 总控：一条链走完

```sh
sudo bash S2迁移总控-1.0.8.sh
```

```
 S2 迁移总控 1.0.8       mode=c
 清理：S2旧补丁清理-1.2.10.sh   base：s2-base-pkg-1.0.4.run   自愈：S2自愈-2.0.2.run
──────────────────────────────────────────────────────────────
   1) 现状        三件套各自判定，只读
   2) 计划        打印整条链，不做
   3) 执行        摘旧甲 → 闸门 → 铺底 → 闸门 → 装自愈 → 闸门 → 终验
   4) 回退        撤新自愈 + 旧甲按快照放回
   0) 退出
```

- **菜单键**：`1`–`4` 选择，`m` 重绘，`0` 结束。
- **先跑 1 再跑 3**：现状会把三件事分别判一遍，能提前发现「旧甲还有入口」「base 落点偏差」这类会在闸门处停住的问题。

### 非交互用法

```sh
sudo bash S2迁移总控-1.0.8.sh --plan                    # 只打印计划
sudo bash S2迁移总控-1.0.8.sh --check                   # 只校验三组件包体
sudo bash S2迁移总控-1.0.8.sh --status                  # 只读现状
sudo bash S2迁移总控-1.0.8.sh --apply --yes             # 完整链，不问
sudo bash S2迁移总控-1.0.8.sh --apply --mode=c --no-reboot
sudo bash S2迁移总控-1.0.8.sh --rollback                # 尽力回退
```

### 参数

| 参数 | 说明 |
|---|---|
| `--mode=a\|b\|c` | 自愈档位，默认 `c` |
| `--cleanup=PATH` / `--base=PATH` / `--heal=PATH` | 显式指定组件，跳过自动发现 |
| `--no-reboot` | 结尾只提示重启，不询问 |
| `--force-migrate` | 已是新架构也照样重跑（慎用） |
| `--yes` | 所有交互确认按「是」 |
| `--verbose` | 打印每一步的完整输出 |

`--heal=` 显式指定的包不受版本闸门限制（这是人工确认过的路径）。

### 档位选择

| 档 | 适用 | 代价 |
|---|---|---|
| `a` | 装完就不动，追求最省资源 | 运行期被改坏要等下次开机才修 |
| `b` | 常规使用 | 多一次关机前动作 |
| `c` | 无人值守、现场可能被随手改 | 每 60 s 一轮巡检 + 每日巡检 |

---

## 3. 清理脚本

```sh
sudo bash S2旧补丁清理-1.2.10.sh              # 数字菜单
sudo bash S2旧补丁清理-1.2.10.sh --status     # 只读：识别档位、旧族单元、入口面、判据与实物、新架构
sudo bash S2旧补丁清理-1.2.10.sh --dry-run    # 预演，打印将要做的动作，不改
sudo bash S2旧补丁清理-1.2.10.sh --apply --yes
sudo bash S2旧补丁清理-1.2.10.sh --rollback [目录]
sudo bash S2旧补丁清理-1.2.10.sh --verify-old-clean     # 0 = 旧甲已净；2 = 仍有旧族残留
sudo bash S2旧补丁清理-1.2.10.sh --check                # 只校验脚本自身
```

菜单：

```
   1) 现状        识别档位、旧族单元、入口面、判据与实物（只读）
   2) 预演        打印将要做的每一个动作，不改
   3) 执行        摘旧甲（单元进隔离区、活引用注释、入口面清理）
   4) 回滚        按快照还原
   5) 旧甲复核    旧族单元、入口、进程都为 0 才算旧甲已净
   0) 退出
```

### 读 `--status` 的输出

| 段 | 看什么 |
|---|---|
| 识别档位 | 旧甲版本（1.0.x / 1.1.17-r*）或「新族」 |
| 旧族单元 | 还挂着的旧单元；`（无）` 表示已撤 |
| 守卫痕迹 | `claim`、`drop-in 50-s2-dtb-guard.conf` 是否还在 |
| 判据与实物 | conf 里的 PIN / DTB_SHA 与 fnEnv 的 fdtfile、`/boot/dtb/rockchip` 下自家 dtb 的指纹 |
| 入口面 | cron / rc.local / rc*.d / udev / profile.d / at / 进程 有没有命中 |
| 新架构 | `active` 清单目录、`s2-heal.sh`、`s2-heal-base.service` 三样在不在，各是干什么的 |

「判据与实物」里的 dtb 列表**只列名字含 `wocyber` / `witxiaohui` 的**，库里其余几十个 fnOS / 第三方 dtb 不列出。若一个都没命中，会直接提示「这台的定制 dtb 还没装，需要先装 base」。

---

## 4. base 包

```sh
sudo bash s2-base-pkg-1.0.4.run --status    # 六项落点比对
sudo bash s2-base-pkg-1.0.4.run --apply     # 铺底/修复（幂等）
sudo bash s2-base-pkg-1.0.4.run --check     # 校验包体
```

`--apply` 之后**必须重启**才生效（dtb 与 fdtfile 属启动面）。脚本只提示，不自动重启。

落点与期望值：

| 落点 | 期望 |
|---|---|
| `/boot/dtb/rockchip/rk3568-wocyber-s2-r2.dtb` | 指纹一致 |
| `/boot/board.json` | 指纹一致 |
| `/boot/fnEnv.txt` | `fdtfile=rockchip/rk3568-wocyber-s2-r2.dtb` |
| `/etc/modules-load.d/s2-rtc-first.conf` | 指纹一致 |
| `/etc/systemd/system/scsi-rescan.service` | 指纹一致 |
| `scsi-rescan.service` | 已 enable |

`fnEnv.txt` 走的是 `setkey`：**只改 `fdtfile=` 那一行**，其余行原样保留；文件不存在时拒绝凭空创建。

---

## 5. 自愈包与升级顺序

```sh
sudo bash S2自愈-2.0.2.run --mode=c         # 安装并收敛到 C 档
sudo bash S2自愈-2.0.2.run --status         # 单元状态 + 与库比对
sudo bash S2自愈-2.0.2.run --audit          # 只读巡检，写 journal
sudo bash S2自愈-2.0.2.run --revert         # 撤掉新自愈
```

### 升级顺序（重要）

| 档位 | 顺序 | 原因 |
|---|---|---|
| **C** | **先自愈，后 base** | C 档每 60 s 巡检。若 base 先换完而引擎还停旧版，新落点没齐时可能被判「不一致」并回写 |
| A / B | 先 base 或先自愈都行 | 没有运行期巡检，不会并发 |

---

## 6. 回退

```sh
# 1) 撤掉新自愈
sudo bash S2自愈-2.0.2.run --revert
# 2) 旧甲按快照放回
sudo bash S2旧补丁清理-1.2.10.sh --rollback
```

base **不提供回退**：它是基石，回退等于回到旧 r1 dtb，没有必要；确实要回 r1 只能重刷镜像。

总控菜单第 4 项就是把上面两步串起来。

---

## 7. 重启后验收

按顺序看，任何一条不对就回退：

```sh
1) cat /proc/device-tree/model                  # 应为 WOCYBER S2
2) grep fdtfile /boot/fnEnv.txt                 # 应为 rockchip/rk3568-wocyber-s2-r2.dtb
3) sha256sum /boot/dtb/rockchip/rk3568-wocyber-s2-r2.dtb
4) systemctl status s2-heal-base.service --no-pager
5) sudo bash S2自愈-2.0.2.run --audit
```

另外**看 HDMI**：S2 的开机自检信息流与 IP 显示走 HDMI 口，这条输出必须保持启用——迁移后若看不到信息流，说明启动面有问题，不要急着继续操作。

---

## 8. 目录与文件

| 路径 | 作用 |
|---|---|
| `/var/lib/s2-ref/active/manifest.json` | 唯一真源（清单） |
| `/var/lib/s2-ref/active/files/` | 清单指向的文件体 |
| `/var/lib/s2-ref/s2-base-pkg-<ver>.run` | 安装器（自愈随时调用） |
| `/usr/local/sbin/s2-heal.sh` | 自愈引擎 |
| `/etc/systemd/system/s2-heal-*` | 触发单元 |
| `/run/s2-heal-installing` | 安装窗口标记（tmpfs，重启即清） |
| `/var/lib/s2-migrate/<时间戳>/` | 清理快照与隔离区 |
| `/var/log/s2-migrate-<时间戳>.log` | 总控日志 |

---

## 9. 常见问题

**Q：菜单里「旧甲判定：旧自愈零残留」，下面又说「A 模式在位」，矛盾吗？**

不矛盾。旧甲判定只看**旧族单元与旧族入口**是否都为 0，新族自愈在位不影响它。因此这条只回答「旧的东西清干净了没」，不回答「这台机器有没有自愈」。判断有没有自愈看下面「自愈」那一段。

**Q：`--verify-bare` 还能用吗？**

能。它是 `--verify-old-clean` 的隐藏别名，行为完全一致，只是不再出现在菜单和帮助里。

**Q：目录里同时有 `S2自愈-2.0.2.run` 和 `S2自愈-2.1.0.sh`，会选哪个？**

选 2.1.0。总控把 `.run` 与 `.sh` 放进同一组候选按版本比，同版本才 `.run` 优先。

**Q：目录里还留着 `S2自愈-1.1.17-r14.run` 会怎样？**

自动发现直接忽略并提示「属旧族 1.x，已忽略」。只有 `--heal=路径` 显式指定才会用它。

**Q：装 base 时会不会和 C 档巡检打架？**

不会。安装期间安装器落 `/run/s2-heal-installing`，引擎看到就先让路（上限 180 s）；属主被 `kill -9` 时 pid 探活会判死并即时清标，不会空等。

**Q：清理会不会删掉我装过的补丁？**

不会。清理只摘「能自己跑起来的入口」：单元移入隔离区、配置里的活引用注释成 `#S2CLEANUP-DISABLED# 原行`。`/usr/local/sbin/*.sh`、`patches.d`、`install-1014`、`/boot` 里的备份一个字节都不动。