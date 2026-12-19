# wocyber-s2-thermal

Wocyber 智小惠 S2（`Rockchip RK3568 WITXIAOHUI S2 Board NAS`）的 CPU 温控 DTB 重做与配套工具。

这块板子不在 fnOS 官方支持清单里，原厂 DTB 直接吃了 SoC 默认温度阈值，没有做板级覆写。本仓库提供一份重做过的 DTB，以及配套的硬件管家应用包，让风扇、降频、关机的节点符合这块被动散热板子的实际。

> **镜像内嵌版**：想让刷完机就自带 DTB + 风扇 SoC/HDD 双路温控（不装管家也有），见 [wocyber-s2-fnos-img](https://github.com/hapsunnie/wocyber-s2-fnos-img)。那边配套 base 1.0.6（引擎 1.2.1）+ 自愈 2.0.2（B 档）+ 管家 2.0.5；底图请到 <https://fnnas.com/download-arm> 自行下载最新的**「友善 NanoPi R5S」**镜像。

## 为什么不能直接替换 /boot 里的 dtb

这套系统带自愈脚本（`s2-dtb-guard`）：开机与运行中都会比对 `/boot/dtb/rockchip/*.dtb` 与 `/var/lib/s2-dtb-guard/dtb.ref` 的 SHA256，不一致就从 ref 回填。

所以裸拷 dtb 会被几秒内改回去，而且 `fdtfile` 指向的副本也要一起换。**必须走自愈包自己的通道**，让白名单和 dtb 二进制同时更新——本仓库的 `pkg/S2自愈最小包-1.1.17-合规版-r12.run` 就是做这件事的。

## DTB 改了什么（r1）

| 触发 | 温度 | 动作 |
|---|---|---|
| cpu_alert0 | 70 ℃ | 风扇 cooling 0~2 档（0~50%），滞回 3 ℃ |
| cpu_alert1 | 75 ℃ | 风扇 cooling 3~5 档（70~100%），滞回 3 ℃ |
| cpu_alert2 | 85 ℃ | 降频（降到最低 OPP 408 MHz），滞回 2 ℃ |
| cpu_crit | 95 ℃ | 有序关机 |
| `rockchip,hw-tshut-temp` | 105 ℃ | PMIC 硬断电 |

保持不动的部分：

- `pwm-fan` 的 `cooling-levels = <0 76 128 178 224 255>`（六档：0/30/50/70/88/100%）
- PWM 周期 40000 ns（25 kHz），与 4-wire PWM 风扇规范推荐值一致
- GPU 温控区、所有 OPP 电压表

原厂 DTB 的问题：75 ℃ passive 有 cooling-map，85 ℃ passive 是空壳没有 map，115 ℃ critical 高于 105 ℃ 的硬件断电点，等于永远走不到。结果是 75 ℃ 一步到位拉满，中间没有过渡，且软件关机形同虚设。

改动明细见 `dtb/Previous_Versions/r1.patch.diff`，只有 3 个 hunk、8 处改动；节点数 563 → 565（新增 `cpu_alert2` 与 `map2`），属性 2331 → 2338。

### r2 做了什么

r2 相对 r1 只多一行：在 `aliases` 里补 `rtc0 = "/i2c@fdd40000/rtc@51";`。`rtc@51` 节点（`haoyu,hym8563`，i2c0 地址 0x51，`wakeup-source`）在 r1 里本来就在，r2 没动它。

这行别名的实际作用有限：**它不决定 `rtc0` 归属。** 两颗 RTC 的驱动（`rtc_hym8563` 与 `rk808-rtc`）都是 `=m` 模块，由 udev 并行探测加载，谁先注册成功谁拿 `rtc0`。同一台机器两种结果都出现过：8563 早 40 ms 时拿到 `rtc0`，晚 39 ms 时就收到 `/aliases ID 0 not available` 退到 `rtc1`；历史日志里 PMIC 拿到 `rtc0` 44 次、8563 只有 7 次，纯看运气。拿不到 `rtc0` 时，内核从 rk808 PMIC RTC 取时——RS 振荡、不挂电池、掉电停走、实测偏慢约 6.6%，于是每次断电再开机系统时间都错。

真正的修复在用户态：`/etc/modules-load.d/s2-rtc-first.conf` 里一行 `rtc_hym8563`，把带电池的那颗提前到 modules-load 阶段加载，彻底退出 udev 竞态。装好后 `rtc0` 稳定落在 HYM8563，两颗芯片的注册间隔从"毫秒级随机"变成"秒级固定量"（三次实测 3.49 / 3.49 / 3.54 s）。冷启动（断电 10 min+）复验：`rtc0 = rtc-hym8563 0-0051`，8563 首读即准；809 读回 `2017-08-05`，从零计时，证明它确实无电池。

`aliases rtc0` 那行的价值是诊断信号：抢号失败时内核会打 `/aliases ID 0 not available`，比闷着用错时钟好查。

改动见 `dtb/r2.patch.diff`（r1 → r2，仅 1 行），二进制 `dtb/rk3568-wocyber-s2-r2.dtb`（74788 B，比 r1 多 41 B）。

### 部署时钟修复（`etc/s2-rtc-first.conf`）

```bash
sudo install -D -m 644 etc/s2-rtc-first.conf /etc/modules-load.d/s2-rtc-first.conf
sudo reboot   # 重启后生效
```

验证（重启后）：

```bash
cat /sys/class/rtc/rtc0/name            # 期望 rtc-hym8563
sudo dmesg | grep -E 'registered as rtc|aliases ID|setting system clock'
sudo hwclock -f /dev/rtc1 --show       # PMIC 那颗会从零计时，证明它无电池
```

回滚：`sudo rm /etc/modules-load.d/s2-rtc-first.conf` 后重启。该文件不受文件级增量 OTA 影响（`/etc` 下本包自带的散文件无包归属），但整根重铺类 OTA 会带走它，重装一次即可。

## 安装顺序

先 DTB，再应用。顺序反了，应用卡片上写的新分档和内核实际行为会对不上。

### 两个自愈包怎么选

| 包 | 装了什么 | 什么时候用 |
| --- | --- | --- |
| `S2自愈最小包-1.0.1.run` | 只写 dtb（`rk3568-witxiaohui-s2.dtb` 与 `rk3568-nanopi-r5s.dtb` 各一份）、锁 `/boot/fnEnv.txt` 的 `fdtfile`、开机立刻扫盘 | 只要新温控、不想在系统里多装守卫 |
| `S2自愈最小包-1.1.17-合规版-r12.run` | 1.0.1 的全部 + `s2-dtb-guard` 白名单守卫，OTA 覆盖后自动回填 r1 | 已经跑 1.1.17 体系、担心 OTA 把 dtb 冲掉 |

两个包里的 dtb 是同一份（`22c42fe1…`），先装哪个都行；即使都装上也不冲突，守卫比对的正是这份，不会来回刷。

从 Release 下载的包文件名是英文（如 `S2-dtb-selfheal-1.0.1.run`），直接执行即可，自愈包与 fpk 都不校验自身文件名。

```bash
# 方案 A：最小自愈包（不含守卫，只落 dtb + 锁 fdtfile + 开机扫盘）
sudo bash S2自愈最小包-1.0.1.run --check
sudo bash S2自愈最小包-1.0.1.run
sudo reboot

# 方案 B：合规版（上面全部 + s2-dtb-guard 白名单）
sudo bash S2自愈最小包-1.1.17-合规版-r12.run --check
sudo bash S2自愈最小包-1.1.17-合规版-r12.run --install
sudo reboot

# 重启后在 fnOS 应用中心装 s2hwctl-2.0.6.fpk
```

装完可用下面的命令确认落盘的是 r1：

```bash
sha256sum /boot/dtb/rockchip/rk3568-witxiaohui-s2.dtb
# r1 应为 22c42fe1fef16c6d451d967bdec073de0dc0308b5b03db3672c134f39c667475
sha256sum /boot/dtb/rockchip/rk3568-wocyber-s2-r2.dtb
# r2 应为 db5c54bdd74c5ab02ff39d886b537846a91f3fe2241d4e7302e678f83e40a785
```

## 自愈版本检测脚本

`tool/S2自愈版本检测.sh` 是一个只读体检脚本：不写任何文件、不动任何服务、不向盘发命令。

```bash
sudo bash S2-Heal-Check.sh                 # 常规检测
sudo bash S2-Heal-Check.sh --detail        # sha256 打全 64 位
sudo bash S2-Heal-Check.sh --pack <包>     # 与某个 .run / .fpk 比对版本
```

输出 6 段，最后一段一定给结论：

| 段 | 内容 |
| --- | --- |
| [1] | 版本：线号（1.1.17-r14）、内嵌标记（组件自带的 1.0.3 不计入冲突）、痕迹（`.prev-pkg`）、档位 |
| [2] | 文件完整度：动态推导应有清单 + 包体 MANIFEST 核心清单，每行标 `[类N]` |
| [3] | 服务态：`is-active` / `is-enabled` |
| [4] | 运行中的 DTB：从 `/boot/fnEnv.txt` 取 `fdtfile` 定位文件，再看指纹判 base / r1 |
| [5] | 三类分层与运行形态：① 开机自愈 ② 实时自愈 ③ 查杀守护，逐级连通取最高级 |
| [6] | 结论：档位、运行形态、DTB、多版本、齐全判定 + 退出码 |

除 dtb 本体外，文件归三类：① 开机自愈（`fix-fnenv.sh` / `fix-fnenv.service` / `scsi-rescan.service` / `dtb.ref`）、② 实时自愈（`s2-boot-watch.sh` / `.service` / `.path`）、③ 查杀守护（`s2-dtb-guard.sh` / `.service` / `.path` / `-realize.service`）。判定结果只会是 `开机自愈`、`实时自愈`、`查杀一体全能` 三者之一（或 `地基不全`）。

退出码：`0` 齐全 / `1` 未检出可识别版本 / `2` 多版本共存 / `3` 文件不齐。

`patches.d`、`install-1014` 这些旧落点属于历史痕迹，脚本只报告不删；rN 版本的 `.run` 里本来就没有 `patches.d`，缺它不算不齐。

## NPU 修复（可选，只针对应用层）

r1 的 DTB 里 NPU 链路已经是通的，不需要再改 dtb：`npu@fde40000` status `okay`、`reg = 0xa000`（已收窄，避开与 iommu 的 `-EBUSY`）、`iommu@fde4b000` status `okay`、`bus-npu` status `okay`、`vdd_npu`（DCDC_REG4）`always-on` + `boot-on`。开机后 `/dev/dri/renderD128` 就绪，`dmesg` 里能看到 `rknpu iommu is enabled`。

剩下两个是软件层问题，DTB 修不到：

1. fnOS 监控面板有 NPU 栏，但一直显示 0%
2. 相册点「使用人脸识别」时回退到 CPU/ONNX，根本没调用 NPU

原因是 RK3568 是 **RKNPU lite**，不支持 `--rknn_core_mask`；而 `ai_manager` 把首次启动失败写进了 `failedBootCmdCache`，之后即使 `core_mask` 问题消失也会永久走 ONNX，重启服务都清不掉。

`pkg/fnos_s2_npu_fix.sh` 就是修这两点，全部幂等、可回退：

- `txt2vec` / `img2vec` 换成剥掉 `--rknn_core_mask` 的包装器，原程序备份为 `*.real`
- `face_det` 换成把 `ai_manager` 下发的 ONNX 启动命令改写为 RKNN 的包装器，绕过失败记忆
- 重启 `ai_manager`、`sysinfo_service`、`resmon_service`

```bash
# 安装 / 重装
sudo bash fnos_s2_npu_fix.sh

# 回退到修复前（还原 *.real、libhwinfo.so.0 指回 0.8）
sudo bash fnos_s2_npu_fix.sh rollback
```

装完去相册重新点一次「使用人脸识别」，再确认真的走了 NPU：

```bash
# 有输出即说明 NPU 在工作（空闲时为 0）
cat /proc/rknpu/load

# 看到 model_format:RKNN 和 RKNN pools loaded 即为成功
grep -aE 'model_format:|RKNN pools' /usr/trim/logs/ai_manager/com.trim.face_det/stdout.log | tail -5
```

两点说明：脚本只碰 `/usr/trim/lib/ai_manager` 下的三个可执行文件和 `libhwinfo.so.0` 的软链，不写 dtb、不改内核参数；`ai_manager` 若随 OTA 升级被整体替换，包装器会被覆盖，重跑一次脚本即可。

## 文件说明

**源码在 `app-src/`**：硬件管家 `s2hwctl` 2.0.6 的打包前工程——`app/`（`server/` 服务端与 `public/` 前端、`agent/` 守护、`cards/` 卡片、`cmd/` 生命周期脚本）、`publish/`（fpk 与在线更新包的构建、manifest 签名）、`tools/s2upcheck/`。`app-src` 内相对路径与打包脚本假定一致，在该目录下即可重新出包；`install/*.run` 与 `*.key` 由 `app-src/.gitignore` 挡住——包走本表，签名私钥只留在本机。

| 仓内路径 | Release 资产名 | 说明 |
| --- | --- | --- |
| `dtb/Previous_Versions/rk3568-witxiaohui-s2.dtb.orig` | — | 原厂 DTB（74587 B） |
| `dtb/Previous_Versions/rk3568-witxiaohui-s2-r1.dtb` | — | r1（74747 B） |
| `dtb/Previous_Versions/rk3568-witxiaohui-s2-r1.dts` | — | r1 反编译文本，带中文注释 |
| `dtb/Previous_Versions/r1.patch.diff` | — | orig → r1 的完整补丁 |
| `dtb/rk3568-wocyber-s2-r2.dtb` | — | r2（74788 B）：r1 + `aliases rtc0`（别名仅作诊断，rtc0 归属由驱动加载顺序决定，靠 `etc/s2-rtc-first.conf` 提前加载 `rtc_hym8563` 拿到） |
| `dtb/rk3568-wocyber-s2-r2.dts` | — | r2 反编译文本 |
| `dtb/r2.patch.diff` | — | r1 → r2 的补丁（单行） |
| `pkg/S2自愈最小包-1.1.17-合规版-r12.run` | `S2-dtb-selfheal-1.1.17-r12.run` | 含 r1 DTB 的自愈包，带 `s2-dtb-guard` 白名单（86383 B） |
| `pkg/S2自愈最小包-1.0.1.run` | `S2-dtb-selfheal-1.0.1.run` | 真正最小版：只落 dtb + 锁 `fdtfile` + 开机扫盘（23416 B） |
| `etc/s2-rtc-first.conf` | — | 6.6% 慢钟的定论修复：`/etc/modules-load.d/` 下放一行 `rtc_hym8563`，把带电池的 RTC 提前到 modules-load 阶段，退出 udev 抢号（306 B，sha `072d5531…2f3d`） |
| `pkg/Previous_Versions/S2硬件管家-2.0.1.fpk` | `S2-HW-Manager-2.0.1.fpk` | 硬件管家 2.0.1（242883 B） |
| `pkg/Previous_Versions/S2硬件管家-2.0.4.fpk` | `S2-HW-Manager-2.0.4.fpk` | 硬件管家 2.0.4：休眠盘不读温 + 风扇快照优先（249209 B，已归档） |
| `pkg/s2hwctl-2.0.6.fpk` | `S2-HW-Manager-2.0.6.fpk` | 硬件管家 2.0.6（当前）：卸载时移除随包卡片，只按 fpk 内嵌 `cards/` 的目录名精确删（303439 B） |
| `pkg/S2硬件管家修复包-2.0.4-窗口版.sh` | — | 2.0.4 前端补丁：逐帧比对重绘 + 单调时钟推秒（117752 B，终端可跑，带回滚） |
| `pkg/fnos_s2_npu_fix.sh` | `fnos_s2_npu_fix.sh` | NPU 应用层修复脚本，安装 / rollback（8494 B） |
| `tool/S2自愈版本检测.sh` | `S2-Heal-Check.sh` | 只读体检：版本 / 文件完整度 / 服务 / 运行中 DTB / 三类分层运行形态（20928 B） |
| `tool/S2自愈自检-窗口版.sh` | — | 只读自检：19 项硬件清单核对 + 当前 DTB 与 fnEnv 指向比对（14444 B） |
| `SHA256SUMS.txt` | — | 仓内 `dtb/ pkg/ tool/ docs/ etc/ update/` 与根下四份文件的校验值；`app-src/` 源码不进清单，由 git 追溯 |

Release 资产名只支持 ASCII，上传到 [Releases](https://github.com/hapsunnie/wocyber-s2-thermal/releases/tag/r1) 时中文被剥掉，所以改用了英文名。**资产文件与仓内 `pkg/` 下同名中文文件字节完全一致**，SHA256 也相同（1.0.1 `3ef9d95f…4f71e2`、1.1.17-r12 `a80f31d1…66e78e`、管家 `ebee106d…8ce4a03d`、NPU 脚本 `2cf6f777…a683c2`）。从 Release 下载后想按中文名安装，改回原名即可，fpk 与 run 都不检查文件名。

> 2.0.1 有一次同版本重打包：安装说明页加了本仓库与 Release 链接，`manifest` 补上 `maintainer_url` / `distributor_url`。功能代码与页脚指纹未变，只有这两个说明性改动，SHA256 因此从 `da9529e2…` 变为 `ebee106d…`。

文件名带中文，`git status` 里显示为转义码的话执行一次：

```bash
git config --global core.quotepath false
```

## 更新记录

### r2 DTB + 2.0.4 窗口版补丁 + 自愈自检（2026-12-10）

- **DTB r2**：只加一行 `aliases rtc0 = "/i2c@fdd40000/rtc@51";`。别名本身不决定 `rtc0` 归属（两颗驱动都是 `=m`、udev 并行探测，谁先注册谁拿号，实测 44:7 靠运气），真正定论的是新增的 `etc/s2-rtc-first.conf`（提前到 modules-load 阶段加载 `rtc_hym8563`）。`dtb/rk3568-wocyber-s2-r2.dtb` 74788 B，sha `db5c54bd…40a785`。
- **2.0.4 窗口版补丁**（`pkg/S2硬件管家修复包-2.0.4-窗口版.sh`）：以 2.0.4 的 `app.js` 为基线，把逐帧比对重绘 + `performance.now` 单调时钟推秒移植进来，`fmtUptime` 任意量级都保留到秒；安装前备份、校验失败自动回滚，`index.html` 推到 `v=141`。载荷 82255 B，sha `a61b8e96…b3a7fa`。
- **自愈自检**（`tool/S2自愈自检-窗口版.sh`）：只读脚本，核对 19 项硬件节点（RTC、风扇、温控区、NPU、HDMI、网口、SATA 等）在 DTB 里是存在还是多余，并直接指出当前运行的 DTB 与 `fnEnv` 指向的 DTB 是否一致。

### S2-Heal-Check 1.0（同步发布）

- 新增只读体检脚本 `tool/S2自愈版本检测.sh`：6 段输出，末段必给"该版本文件是否齐全"的结论，并按三层模型判定运行形态是`开机自愈` / `实时自愈` / `查杀一体全能`。
- 修掉两处早期误判：组件自带的 `1.0.3` 内嵌标记不再被当成第二套包；`patches.d` 不再被当作 rN 包体的必要项（实测 r10~r14 与 1.0.1 的 `.run` 命中均为 0）。

### 2.0.6（2026-12-19）

- **卸载收尾：随包卡片一并移除**。温控曲线卡与在线升级卡是应用自己的代码，随 `cards/` 装进应用数据目录；应用都卸了目录还在，重装旧版时会显示成一张「幽灵卡」。卸载回调只按 fpk 内嵌 `cards/` 的目录名精确删这几张，用户自装的第三方卡片不受影响。
- SHA256 `beb416287775fe3718d245f55813ffab6f771c1404a074cf17f73412ee25308e`（303439 B，`app/server/VERSION` 与 `manifest` 同为 2.0.6）。

### 2.0.5（2026-12-19）

- **内置在线升级**：升级不再覆盖文件、不再改数据库——卡片把新版整包 fpk 下载下来，核对 SHA-256 与清单 ed25519 签名后交给应用中心安装；应用中心里那份版本号、应用介绍与更新说明都由它自己写，装完刷新应用中心即可看到。
- 卡片分三块显示「基础包 / 自愈包 / 硬件管家」的当前与最新版本，可分别升级；「启用自动检查」后每 24 小时后台查一次，有新版本时卡片与页面提示条都会亮。
- **温控侧与镜像内嵌引擎协同**：基础包 1.0.6 起镜像自带 `s2-fan-hdd`（SoC + HDD 两路，当前 1.0.7 / 引擎 1.2.2）。此前 2.0.4 的「系统默认」每 4 秒把 `thermal_zone/mode` 写回 `enabled`，内嵌引擎每 5 秒写 `disabled`，两个写者交替写同一个 `cur_state`——实测档位 1→0→2→0 抖动、硬盘温度实际不参与调速。本版 tick 与 release 都先探「引擎可执行 + timer 已 enable」，命中则一律不碰 governor，把控制权留给引擎，快照 `source=engine`、卡片显示「内嵌引擎」；没有内嵌引擎的机器与 2.0.4 行为逐字节一致。
- 一次性安装器 `install/install-online-update.sh`（`--dry-run` / `--yes` / `--restore`）把更新能力与在线更新卡片铺到已装的 2.0.5。
- 2.0.5 的包只随镜像仓 [wocyber-s2-fnos-img](https://github.com/hapsunnie/wocyber-s2-fnos-img) 发布（251083 B，sha `d4d7796d…2cb7495a`），本仓库从 2.0.6 起收录。

### 2.0.4

- **休眠盘不再被“测温”叫醒**：`hdd_temps()` 先判电源状态（`hdparm -C`），`standby` / `sleeping` 直接跳过，不读 `temp1_input`、不发 SMART READ；`server/hwctl.py` 同步补了 `disk_power`（此前守护有、控制台没有）。
- **面板刷新不再补读一轮**：`hwctl.read_fan_status()` 改为快照优先，守护快照新鲜时不再每次刷新都把所有盘读一遍。
- 守护快照的 `hdd_pwr` 由 `active / unknown` 改为三态，全盘休眠时如实报 `standby`，不再假装 `active`。
- 背景：2.0.0 的 noWake 分支之后，2.0.1 / 2.0.2 / 2.0.3 主线都没有这条守卫（逐包 `grep no-wake` 命中为 0），2.0.4 把它并回主线。

SHA256 `23423b6d47e325df6566215295af34d8162f81c3ab9b21321540f50527fa3788`（249209 B）。与 2.0.3 的 29 个文件逐字节比对，只有 `app/agent/s2hw-daemon.py` 与 `app/server/hwctl.py` 两个文件不同；`app.tgz` 的 md5 与 `manifest` 里 `checksum` 一致。

## 关于应用包

`S2硬件管家` 是 `wocyber_S2` 控制台的衍生版，`appname` 改成 `s2hwctl`、版本 2.0.0 起独立，避免和原作者仍在更新的同名应用互相覆盖。

- 不刷 DTB、不装私有驱动、不做自愈，只走 `/sys/class/leds`、`hwmon`、`thermal`、`RTC` 这些标准接口
- 与内核 thermal 的互斥：接管前把 `thermal_zone/mode` 写成 `disabled` 并每拍回读，关不掉就完全不写 `cur_state`
- 停用或卸载时把 governor 恢复 `enabled`；交不回去就把 `cur_state` 抬到满档保底

原版 `wocyber_S2` 由 Ben 维护（<https://github.com/zm51432/wocyber.fpk>），本仓库只做温控相关的改动，不包含原版的完整功能说明。

## 免责

改 DTB 有变砖风险。`hw-tshut` 的 105 ℃ 是 PMIC 直接断电，一旦触发，文件系统没有卸载机会。确认你的硬件与 `board.json` 里 `model.id` 一致再刷。

动手前先备份 `/boot`：

```bash
sudo tar -czPf /root/boot-backup-$(date +%Y%m%d).tar.gz /boot
```

## 许可

MIT License，见 [LICENSE](LICENSE)。版权归 hapsunnie。

本仓库中衍生自上游 `wocyber_S2`（作者 Ben，<https://github.com/zm51432/wocyber.fpk>）的部分，其版权仍归原作者，按其原有许可使用；MIT 仅覆盖本仓库新增与修改的温控相关代码与文档。
