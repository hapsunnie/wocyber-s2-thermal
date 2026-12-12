# 旧自愈迁移工具链（wocyber-s2-thermal / docs/migrate）

面向 **WOCYBER / 智小惠 S2（RK3568）** 的 FNOS 定制工具链：把一台装着旧自愈（1.0.x、1.1.17-r10…r14）的机器，安全搬到 **base 参考库 + 自愈 2.x** 的新架构上，并让新架构自己保持收敛。

> 全部脚本只动 eMMC 的 `/` 与 `/boot`。数据盘（如 `/vol1`）与 eMMC 之外的任何盘、任何分区一律不碰。

---

## 这套东西解决什么问题

旧自愈是「脚本各自带内容」：`fix-fnenv.sh` 改 fnEnv、`s2-dtb-guard.sh` 守 dtb、`s2-boot-watch.sh` 盯启动面，各自写各自的落点，谁也不知道别人写了什么。换 dtb、换 fdtfile、加落点，就得挨个改脚本，改漏一处就出现「重启后 dtb 又变回去」。

新架构把「该是什么样」抽出来放进参考库，剩下的全部由一份清单驱动：

```
/var/lib/s2-ref/
├── active/manifest.json          # 唯一真源：每个落点的路径、动作、指纹
└── s2-base-pkg-<ver>.run         # 唯一的写入者（安装器）
/usr/local/sbin/s2-heal.sh        # 引擎：不含任何内容，只调安装器
/etc/systemd/system/s2-heal-*.{service,path,timer}
```

因此 **base 换代（换 dtb、改 fdtfile、加新落点）时，自愈引擎一行都不用改**。

---

## 适用与前置

| 项目 | 要求 |
|---|---|
| 硬件 | WOCYBER / 智小惠 S2（RK3568），有 HDMI 口 |
| 系统 | FNOS（`fnos_Mainland-PE_arm_1.2.0701_S2` 及同系） |
| 权限 | root（脚本内会自检 `id -u`） |
| 机型识别 | `/proc/device-tree/model` 应为 `WOCYBER S2` |

迁移后启动面为 `rk3568-wocyber-s2-r2.dtb`，温控基线取 dtb-r2 现值：`70 / 75 / 85 ℃` 三档、`critical 95 ℃`、硬件 ts‑shutdown `105 ℃`、风扇档位 `0-2 / 3-5`。HDMI 上的开机自检信息流与 IP 显示保持启用。

---

## 适用范围与安装方式

本工具链适用于**已经打过早期 dtb 补丁、且能正常安装 fpk 应用**的智小惠 S2。

推荐装法不需要终端：先安装最新版 `S2硬件管家-2.0.4.fpk`（见 [wocyber-s2-thermal](https://github.com/hapsunnie/wocyber-s2-thermal)），打开该应用，拉到最下方的**「脚本修复」窗口**，把本仓库 `scripts/` 下的包逐个放进去执行即可。

这些脚本同样兼容 SSH：`sudo bash <包名>`。两种入口跑的是同一份脚本，行为一致。

---

## 快速开始

### 一、老用户首次迁移（旧自愈 → base + 自愈 2.x）

把四个包放到**同一个目录**，然后只跑总控：

```sh
# 1) 把包放好（文件名保持原样，别改名）
#    S2旧补丁清理-1.2.10.sh
#    s2-base-pkg-1.0.4.run
#    S2自愈-2.0.2.run
#    S2迁移总控-1.0.8.sh

sudo bash S2迁移总控-1.0.8.sh          # 数字菜单
sudo bash S2迁移总控-1.0.8.sh --plan   # 只看要做什么
sudo bash S2迁移总控-1.0.8.sh --apply --yes
```

总控按固定七步走，任一步失败立即停，并打印「停在哪一步 + 怎么退」：

| 步骤 | 动作 | 闸门 |
|---|---|---|
| ① | 摘旧甲（清理脚本 `--apply --yes`） | 退出码 0 |
| ② | 闸门 A：旧甲复核 | `--verify-old-clean` 必须 0（旧族单元 0 / 旧族入口 0） |
| ③ | 铺底（base `--apply`） | 退出码 0 |
| ④ | 闸门 B：base `--status` | 6 项落点全一致 |
| ⑤ | 装自愈（`--mode=c`） | 退出码 0 |
| ⑥ | 闸门 C：自愈 `--status` / `--audit` | 全一致 |
| ⑦ | 终验：旧甲复核再来一次 | 仍为 0 |

### 二、已迁移机器的升级

- **A / B 档**：先 base 后自愈，或先自愈后 base，顺序自由。
- **C 档（实时自愈）**：必须 **先自愈、后 base**。因为 C 档每 60 秒一轮巡检，若 base 先换完而引擎还停在旧版，可能在新落点还没落齐时被旧引擎判成「不一致」并回写。

### 三、只想看看现状（只读）

```sh
sudo bash S2旧补丁清理-1.2.10.sh --status      # 旧甲 + 入口面
sudo bash s2-base-pkg-1.0.4.run --status      # base 六项落点
sudo bash S2自愈-2.0.2.run --status           # 自愈单元 + 与库比对
```

---

## 包谱系

| 名称 | 版本线 | 作用 | 是否带自愈 |
|---|---|---|---|
| `s2-base-pkg-<ver>.run` | 1.0.x（独立线） | 换 r2 dtb、board.json、fnEnv 的 fdtfile、rtc-first.conf、scsi-rescan.service | 无 |
| `S2自愈-2.0.x` | 2.0.x 起 | 自愈引擎 + 单元（A/B/C 三档） | 有 |
| `S2旧补丁清理-<ver>.sh` | 1.2.x | 摘除旧甲、清入口面、可回滚 | 无 |
| `S2迁移总控-<ver>.sh` | 1.0.x | 编排上面三件，带闸门与 fail-fast | 无 |

**旧族**（本工具链的清理对象）：`1.0.0 – 1.0.4`、`1.1.17 合规版 r10 – r14`。
其中 `1.0.5` 与「洁版」命名已废弃，不参与任何判定。

---

## 目录结构

```
.
├── README.md
├── CHANGELOG.md
├── docs/
│   ├── architecture.md      # 技术实现原理
│   ├── usage.md             # 使用手册（菜单/参数/回滚/验收）
│   └── troubleshooting.md   # 排障与退出码
└── pkg/
    ├── S2旧补丁清理-1.2.10.sh
    ├── S2迁移总控-1.0.8.sh
    ├── s2-base-pkg-1.0.4.run
    ├── s2-base-pkg-1.0.4-窗口版.sh
    ├── S2自愈-2.0.2.run
    ├── S2自愈-2.0.2.sh
    └── SHA256SUMS.txt
```

---

## 校验

下载后先对指纹，再跑：

```sh
cd pkg && sha256sum -c SHA256SUMS.txt
```

每个包头部都带一行自描述，可单独核对：

```sh
sed -n '2p' S2旧补丁清理-1.2.10.sh
# #S2PKG:type=cleanup ver=1.2.9 root=1 form=single-sh
```

---

## 安全边界

1. **不删任何旧补丁落点**：`install-1014`、`patches.d`、`/usr/local/sbin/*.sh`、`/boot` 里的备份一律保留。清理只把**可执行入口**摘掉（单元移入隔离区、配置里的活引用注释成 `#S2CLEANUP-DISABLED# 原行`）。
2. **只动 eMMC 的 `/` 与 `/boot`**，其他盘与分区不进入任何写入路径。
3. **每次改动先进快照** `/var/lib/s2-migrate/<时间戳>/`，`--rollback` 可原样还原（含被注释前的原文）。
4. **不自动重启**：dtb 与 fdtfile 属启动面，脚本只提示，重启由人决定。

---

## 版本

| 组件 | 版本 | 大小 | SHA-256（前 16 位） |
|---|---|---|---|
| 旧补丁清理 | 1.2.10 | 41,553 B | `2c97e2bb2374d9df` |
| 迁移总控 | 1.0.8 | 22,566 B | `21487c36a3851536` |
| base 参考库 | 1.0.4 | 39,073 B | `c03251d2205b24bb` |
| 自愈（合一包） | 2.0.2 | 13,455 B | `1e67a59fb8dec785` |

完整指纹与逐项说明见 [`CHANGELOG.md`](CHANGELOG.md)。

---

## 免责

迁移会改启动面（dtb 与 `fdtfile`），写错就开不了机。动手前先备份 `/boot`：

```bash
sudo tar -czPf /root/boot-backup-$(date +%Y%m%d).tar.gz /boot
```

确认 `/proc/device-tree/model` 为 `WOCYBER S2` 再动。base 不提供回退，回退只靠清理脚本与总控在 `/var/lib/s2-migrate/<时间戳>/` 下留的快照。