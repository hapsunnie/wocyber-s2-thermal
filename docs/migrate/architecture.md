# 技术实现原理

本文说明这套工具链为什么这样设计、每一步在文件层面做了什么、以及遇到异常时它会怎么停。

---

## 1. 设计目标与不变量

旧架构的问题不是「某个脚本写错了」，而是**每个脚本自带内容**：`fix-fnenv.sh` 知道 fdtfile 该是什么，`s2-dtb-guard.sh` 知道 dtb 该是什么，`s2-boot-watch.sh` 知道启动面该有什么。同一条事实被抄在三个地方，换一次 dtb 就要同步改三份，漏一份就出现「重启后又变回去」。

新架构只保留一条不变量：

> **「该是什么样」只在参考库的清单里出现一次；除安装器之外的任何组件都不许持有落点内容。**

由此派生出一条更硬的约束：

> **自愈引擎不含任何内容。** 它不认 dtb 名字、不认 fdtfile 的值、不认 board.json 的字节。它只做解析 + 调用。

这条约束的收益是：base 从 1.0.0 走到 1.0.4，加了 rtc 模块、加了 scsi-rescan、换了两次 dtb 指纹，**引擎 `s2-heal.sh` 一个字节没改**。

---

## 2. 分层

```
┌──────────────────────────────────────────────────────────┐
│ 编排层   S2迁移总控-1.0.8.sh                              │
│         只管顺序、闸门、失败即停；不碰任何落点             │
├──────────────────────────────────────────────────────────┤
│ 清理层   S2旧补丁清理-1.2.10.sh                            │
│         把旧族的「可执行入口」摘掉，可回滚                 │
├──────────────────────────────────────────────────────────┤
│ 触发层   s2-heal-base.service / -watch.path / -audit.timer │
│         决定「什么时候跑」                                │
├──────────────────────────────────────────────────────────┤
│ 引擎层   /usr/local/sbin/s2-heal.sh                       │
│         解析库与清单，再调安装器；不含任何落点内容         │
├──────────────────────────────────────────────────────────┤
│ 数据层   /var/lib/s2-ref/active/manifest.json             │
│         唯一真源：路径 + 动作 + 指纹                       │
├──────────────────────────────────────────────────────────┤
│ 执行层   /var/lib/s2-ref/s2-base-pkg-<ver>.run            │
│         唯一的写入者（幂等、可 --status 自检）             │
└──────────────────────────────────────────────────────────┘
```

调用链只有一条：**单元 → 引擎 → 安装器 → 落点**。中间没有第二条写入路径，所以不存在「两个组件同时改同一个文件」的竞态（安装窗口的由来见 §5）。

---

## 3. 参考库与清单

安装后参考库长这样：

```
/var/lib/s2-ref/
├── active/
│   ├── manifest.json     # 清单
│   └── files/            # 文件体（dtb、board.json、conf、service）
└── s2-base-pkg-1.0.4.run # 安装器（库内保留，供自愈随时调）
```

`manifest.json` 的每条是「路径 + 动作 + 期望指纹」，动作只有三类：

| 动作 | 语义 | 幂等性 |
|---|---|---|
| `file` | 把 `files/` 里的文件铺到目标路径，`chmod/chown` 后 `mv` 原子替换 | 同指纹则跳过，仅比对 |
| `setkey` | 只在目标文件里改一行 `key=value`（**绝不整文件覆盖**） | 已是目标值则跳过 |
| `enable` | `systemctl enable <unit>` | 已 enabled 则跳过 |

`setkey` 是为 `/boot/fnEnv.txt` 专门做的：这个文件是设备侧生成、还会被人手工加参数，整文件覆盖会吃掉用户自己的行。所以逻辑是「有这行就 `sed` 替换、没这行就追加」，并保留一份 `.ours` 副本。

当前 base 1.0.4 的清单落点共六项：

| 落点 | 动作 | 说明 |
|---|---|---|
| `/boot/dtb/rockchip/rk3568-wocyber-s2-r2.dtb` | file | 启动面 dtb（r2） |
| `/boot/board.json` | file | 板级描述 |
| `/boot/fnEnv.txt` | setkey | `fdtfile=rockchip/rk3568-wocyber-s2-r2.dtb` |
| `/etc/modules-load.d/s2-rtc-first.conf` | file | RTC 优先加载 |
| `/etc/systemd/system/scsi-rescan.service` | file | SATA 冷启动重扫 |
| `scsi-rescan.service` | enable | 开机自启 |

`--status` 就是把清单逐条比对一遍，六项全一致返回 0，任一不一致返回非 0 并打印 `❌` 行。总控的闸门 B / 闸门 C 直接吃这个返回值，不自己另写一套判据。

---

## 4. 引擎：不含内容，只做三件事

`/usr/local/sbin/s2-heal.sh` 全文只有三件事：

1. **找库**：`/var/lib/s2-ref` 下取版本号最大的 `s2-base-pkg-*.run`（`sort -V | tail -1`），所以 base 从 1.0.4 升到 1.1.0 乃至 2.x，引擎不需要知道。
2. **找清单**：`active/manifest.json`，缺了就直接报错退出，不猜。
3. **调安装器**：默认 `--apply`（自愈），`--audit` 走 `--status` 并把结论写 journal，`--where` 是只读探针。

它连「哪些文件该存在」都不知道。这就是为什么 base 换代时引擎可以不动。

一个实现细节值得记下来：调用安装器时**不能直接管道给 logger**，否则 `$?` 拿到的是 logger 的退出码：

```sh
out="$(sh "$RUN" --apply 2>&1)"; rc=$?
printf '%s\n' "$out" | logger -t s2-heal
```

---

## 5. 三档模式与安装窗口

三档不是三份代码，是同一套单元的不同启用组合：

| 档 | 单元 | 时机 | 覆盖的场景 |
|---|---|---|---|
| **A** 最小 | `s2-heal-base.service` | 开机一次 | 静态镜像，装完不动 |
| **B** 中间 | A + `shutdown.target` 前再跑一次 | 开机 + 关机前 | 运行期被改坏，下次启动前必被复原 |
| **C** 实时 | A + B + `s2-heal-watch.path` + `s2-heal-audit.timer` | 再加运行期变更与每日巡检 | 无人值守、现场被随手改 |

关键设计：

- **`Before=trim_init.service`**：厂商的 `trim_init` 会读 `fnEnv`。自愈必须先把差异抹平，否则 `trim_init` 读到的是旧值。
- **watch 只盯目录，不盯文件**：`PathChanged=/boot`、`/etc/modules-load.d`、`/etc/systemd/system`、`/var/lib/s2-ref/active`。目录是版本无关的，base 加落点不用改单元。
- **防抖**：`StartLimitIntervalSec=60` / `StartLimitBurst=12`。一轮改动可能连发多次 inotify 事件，限频避免反复回写。

### 安装窗口标记（marker）

C 档每轮巡检都可能与「正在装 base」撞上：一边在 `mv` 新 dtb，另一边读到半套状态就判「不一致」，然后回写——两边同时写同一批落点。

解法是安装窗口：

1. 安装器开始写落点时落 `/run/s2-heal-installing`，收尾删掉。
2. 引擎动作前若看到标记，先让路等待，上限 `90 × 2s = 180s`；超时则**本次放弃、退出 0**，标记保留（那是别人的窗口，不能删），等下一次事件再来。
3. `run/` 是 tmpfs，重启即清空，不会留下跨重启的残标。

### 标记的身份：pid 与陈旧判定

早期标记是空文件，引擎只能靠 mtime 老化（600 秒）判断陈旧。问题是安装器被 `kill -9` 时 trap 抓不到、标记留在原地，之后每次开机都要白等三分钟。

现在标记第一行写安装器 pid，引擎先探活：

| 标记状态 | 引擎行为 |
|---|---|
| 有 pid，`kill -0` 成功 | 属主活着，让路等待 |
| 有 pid，进程已不在 | 属主已死（被 `kill -9` 或崩溃），**直接删标记继续** |
| 空标记（老版安装器 / 清理脚本 touch 出来的） | 按 mtime 判定，超过 600 s 视为陈旧 |

等待过程中还会每轮复查一次，属主中途消失就提前结束等待，不用撑满 180 秒。

---

## 6. 摘旧甲：为什么是「摘入口」而不是「删文件」

清理脚本的动作边界来自两个妥协：

1. **用户装过的补丁落点不能删**。`install-1014`、`patches.d`、`/usr/local/sbin/*.sh`、`/boot` 里的备份，都可能还要用来回滚或对照，删了不可逆。
2. **但旧甲之所以危险，是因为它有「能自己跑起来」的入口**，不是因为它占了磁盘。

所以清理只摘入口，四类动作：

| 对象 | 动作 |
|---|---|
| 单元文件 | `mv` 进隔离区，不删 |
| 单元软链、drop-in | 记录后删除 / 移入隔离区 |
| 配置文件里的活引用 | 原地注释成 `#S2CLEANUP-DISABLED# 原行`，不留可执行入口 |
| 脚本本体 | 一个字节都不动 |

### 旧族清单

```
PRIMARY: fix-fnenv.service  s2-boot-watch.{service,path}
         s2-dtb-guard.{service,path}  s2-dtb-guard-realize.service
EXTRA  : s2-guard.{service,timer}  selfheal.{service,hourly.service,hourly.timer}
         s2-fix-on-shutdown.service  dtb-check.service
```

判定配置文件里的引用时用名字特征 `fix-fnenv|s2-boot-watch|s2-dtb-guard|s2-guard|selfheal|s2-fix-on-shutdown|dtb-check`；判定进程时只认绝对路径 `/usr/local/sbin/<name>`，避免误杀用户的 `grep` / `vim`。

### 入口面：除了单元，还有 8 类地方能拉起旧自愈

| 面 | 扫什么 |
|---|---|
| cron | `/etc/crontab`、`/etc/cron.d/*`、`/var/spool/cron/crontabs/*` |
| rc.local | `/etc/rc.local` |
| rc*.d | `/etc/rc*.d/`、`/etc/init.d/` |
| udev | `/etc/udev/rules.d/*` |
| profile.d | `/etc/profile.d/*` |
| at | `atq` 作业 |
| 其它单元 | `Wants/Requires/ExecStart` 里引用旧名 |
| 进程 | 正在跑的旧脚本 |

### 受保护落点

扫描时最容易踩的坑：base 新装的 `scsi-rescan.service` 注释里可能写着旧名（历史遗留），如果按字面匹配就会被当入口摘掉。

所以先把「新架构的资产」列成保护表：`/etc/systemd/system/scsi-rescan.service`、`scsi-rescan.service`、`/etc/modules-load.d/s2-rtc-first.conf`、`/boot/board.json`、`/boot/dtb`，再加上 `/var/lib/s2-ref/active/manifest.json` 里出现的所有路径——命中保护表的一律跳过。

### 快照与回滚

每次 `--apply` 前先建快照：

```
/var/lib/s2-migrate/<YYYYmmdd-HHMMSS>/
├── units/        # 被移走的单元原文件
├── dropins/      # drop-in 目录
├── conf/         # 被改的配置文件（含 .orig）
├── files/        # 其它被改动的文件
└── state.env     # 每个单元的 enabled / active 原状态
```

`--rollback` 按 `state.env` 把单元放回去、把注释掉的原文还原，再 `daemon-reload` 并恢复原来的 enable/active 状态。

### 判定口径

「旧甲复核」只看两件事：**旧族单元是否为 0、旧族入口是否为 0**。

- 新族 `s2-heal-*` 在位**不影响**这个判定，返回 0。
- 因此这个判定**不等于**「这台机器没有任何自愈」。本仓库统一用词：旧甲 = 旧自愈（1.0.x / 1.1.17-r*），新族 = 自愈 2.x 及以上，裸态只指「无任何自愈」。

参数名 `--verify-old-clean`，旧名 `--verify-bare` 保留为隐藏别名（老调用不断）。返回 0 = 旧甲已净，返回 2 = 仍有旧族残留。

---

## 7. 编排：七步、三道闸门、fail-fast

总控本身**不写任何落点**，它只做三件事：发现组件、按顺序调、用闸门拦住半套状态。

### 组件发现

清理脚本和 base 按文件名取最大版本；自愈不能这么简单，因为同一版本可能有 `.run` 与 `.sh` 两种形态，而且目录里可能同时躺着旧族：

```sh
pick_heal() {                 # .run 和 .sh 一起进候选，按版本比，同版本 .run 优先
  for f in "$1"/S2自愈-*.run "$1"/S2自愈-*.sh; do
    [ -f "$f" ] || continue
    case "$f" in *-img-*|*窗口版*) continue ;; esac
    k="$(heal_ver "$f")|$(case "$f" in *.run) printf 1 ;; *) printf 0 ;; esac)"
    # sort -V 取最大
  done
}
```

两个坑值得记：

- **不能「先找 .run，找不到再找 .sh」**。目录里同时有 `S2自愈-1.1.17-r14.run` 和 `S2自愈-2.0.2.sh` 时，第一级会先命中旧族，把旧甲装回去。
- **不能写死 `2.0*`**。升级到 2.1、3.x 就失配。改为通配 + `sort -V`，版本号优先读包头 `#S2PKG ... ver=`，读不到退回文件名。

版本闸门：自动发现只接受主版本 ≥ 2；目录里只剩旧族时忽略并提示「属旧族 1.x，已忽略」；`--heal=路径` 显式指定不拦（那是人工确认过的）。

### 参数探测

清理脚本 1.2.9 把复核参数改名为 `--verify-old-clean`。总控不按版本号猜，直接看脚本里有没有这个字串：

```sh
VCHK='--verify-old-clean'
[ -f "$CLEANUP" ] && ! grep -q -- '--verify-old-clean' "$CLEANUP" && VCHK='--verify-bare'
```

这样新总控配老清理脚本也不会因为参数不存在而失败。

### 闸门与退出码

| 退出码 | 含义 |
|---|---|
| 0 | 全链通过 |
| 10 | 前置检查失败（非 root / 机型不对 / 缺件） |
| 11 | 已是终态，无需迁移（幂等短路） |
| 20 | 清理没跑干净 |
| 21 | 闸门 A 未过：旧族入口仍在 |
| 30 | base 安装/修复失败 |
| 31 | 闸门 B 未过：落点与清单不一致 |
| 40 | 自愈收敛失败 |
| 41/42 | 闸门 C 未过：`--status` / `--audit` 不一致 |
| 50 | 终验未过：新族落完但仍有旧入口 |

失败时打印「停在哪一步、现在机器处于什么状态、三条退路各怎么走」，而不是只丢一个码。

---

## 8. 并发与幂等

| 场景 | 机制 |
|---|---|
| 装 base 与 C 档巡检撞车 | 安装窗口标记 + pid 探活 + 180 s 上限 |
| 一轮 inotify 连发多次事件 | `StartLimitIntervalSec=60` / `StartLimitBurst=12` |
| 重复执行总控 | `migrated()` 三件齐备即短路返回 11 |
| 重复执行 base | 每条落点先比对指纹，相同则跳过，输出「没有任何改动」 |
| 重复执行清理 | 旧族单元已 0、入口已 0 时无动作可做 |

---

## 9. 为什么不做「一键全自动」

故意留了三个不自动的地方：

1. **不自动重启**。dtb 与 fdtfile 属启动面，刷完必须重启验收；自动重启会把「起不来」变成「看不到」。
2. **不自动回滚**。失败时打印三条退路，由人判断退到哪一层。半自动回滚最容易把「旧甲没清干净」变成「新旧混合」。
3. **不改 `/boot/fnEnv.txt` 之外的设备侧配置**。fnEnv 用 `setkey` 只动一行，其余行原样保留。

---

## 10. 失败模式速查

| 现象 | 根因 | 处理 |
|---|---|---|
| 闸门 A 一直 21 | 某个入口面没清掉（cron / rc.local / udev 规则） | 看 `--verify-old-clean` 打出的 `✘` 行，按行处理后再跑 |
| 闸门 B 一直 31 | 落点被其它东西改回（旧甲没摘净，或 fnEnv 无写权限） | 先确认 `--verify-old-clean` 为 0，再看 `base --status` 的 `❌` 行 |
| 自愈显示「未找到」 | 目录里只有旧族，或缺包 | 看总控提示；`--heal=路径` 可显式指定 |
| 开机白等三分钟 | 残标无 pid 且未过 600 s 老化 | 2.0.2 起 pid 判死可即时清；老标记可手工 `rm /run/s2-heal-installing` |
| 重启后 dtb 又变回旧值 | 旧甲仍在岗（通常是 rc.local 或 cron 那条） | 复核入口面 |