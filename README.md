# wocyber-s2-thermal
Wocyber 智小惠 S2（`Rockchip RK3568 WITXIAOHUI S2 Board NAS`）的 CPU 温控 DTB 重做与配套工具。
这块板子不在 fnOS 官方支持清单里，原厂 DTB 直接吃了 SoC 默认温度阈值，没有做板级覆写。本仓库提供一份重做过的 DTB，以及配套的硬件管家应用包，让风扇、降频、关机的节点符合这块被动散热板子的实际。
## 为什么不能直接替换 /boot 里的 dtb
这套系统带自愈脚本（`s2-dtb-guard`）：开机与运行中都会比对 `/boot/dtb/rockchip/*.dtb` 与 `/var/lib/s2-dtb-guard/dtb.ref` 的 SHA256，不一致就从 ref 回填。
所以裸拷 dtb 会被几秒内改回去，而且 `fdtfile` 指向的副本也要一起换。**必须走自愈包自己的通道**，让白名单和 dtb 二进制同时更新——本仓库 Release 里的 `S2-dtb-selfheal-1.1.17-r13.run` 就是做这件事的。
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
改动明细见 `dtb/r1.patch.diff`，只有 3 个 hunk、8 处改动；节点数 563 → 565（新增 `cpu_alert2` 与 `map2`），属性 2331 → 2338。
## 安装顺序
先 DTB，再应用。顺序反了，应用卡片上写的新分档和内核实际行为会对不上。
### 自愈包怎么选
| 包 | 装了什么 | 什么时候用 |
| --- | --- | --- |
| `S2-dtb-selfheal-1.0.2.run` | 落 dtb（`rk3568-witxiaohui-s2.dtb` 与 `rk3568-nanopi-r5s.dtb` 各一份）、锁 `/boot/fnEnv.txt` 的 `fdtfile`、开机立刻扫盘、补一份 `/var/lib/s2-dtb-guard/dtb.ref`；并带 `fix-fnenv` **开机自检修复**——每次开机按 sha256 核对 dtb 与 fdtfile，不符就回填，需要时排期重启 | 只要新温控，不需要运行期实时盯守 |
| `S2-dtb-selfheal-1.0.4.run` | 1.0.2 的全部 + 运行期实时监测（只盯 `/boot/fnEnv.txt` 与 `/boot/dtb/rockchip`，不做对手压制），且**装完立刻 start `.path`**，不用重启、不用手敲命令 | 想要 OTA 覆盖后几秒内就被纠正，又不想引入 r13 的白名单体系 |
| `S2-dtb-selfheal-1.1.17-r13.run` | 1.0.2 的全部 + `s2-dtb-guard` 白名单守卫，OTA 覆盖后自动回填 r1；卸载时保留公共底座（`fix-fnenv` / `drivetemp.conf` 等），不再连根拔 | 已经跑 1.1.17 体系、担心 OTA 把 dtb 冲掉 |
| `S2-dtb-selfheal-1.1.17-r14.run` | r13 的全部 + 内嵌 `s2-boot-watch` 三件套（只盯 `/boot/fnEnv.txt` 与 `/boot/dtb/rockchip`），装完当场 start；卸载时一并保留，所以**装它再卸载 = 退到 1.0.4 档位**（开机自检 + 运行期监测） | r13 的完整超集：既要守卫、又要卸载后仍留实时监测 |
两个包里的 dtb 是同一份（`22c42fe1…`），先装哪个都行；即使都装上也不冲突，守卫比对的正是这份，不会来回刷。
从 Release 下载的包文件名是英文（如 `S2-dtb-selfheal-1.0.2.run`），直接执行即可，自愈包与 fpk 都不校验自身文件名。
```bash
# 方案 A：最小自愈包（落 dtb + 锁 fdtfile + 开机扫盘 + 开机自检回填，无实时监测）
sudo bash S2-dtb-selfheal-1.0.2.run --check
sudo bash S2-dtb-selfheal-1.0.2.run
sudo reboot
# 方案 B：合规版（上面全部 + s2-dtb-guard 白名单）
sudo bash S2-dtb-selfheal-1.1.17-r13.run --check
sudo bash S2-dtb-selfheal-1.1.17-r13.run --install
sudo reboot
# 重启后在 fnOS 应用中心装 S2-HW-Manager-2.0.3.fpk
```
装完可用下面的命令确认落盘的是 r1：
```bash
sha256sum /boot/dtb/rockchip/rk3568-witxiaohui-s2.dtb
# 应为 22c42fe1fef16c6d451d967bdec073de0dc0308b5b03db3672c134f39c667475
```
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
## r2 发布（2026-12-08）
[r2](https://github.com/hapsunnie/wocyber-s2-thermal/releases/tag/r2) 换了三件套，dtb 本身没动（仍 `22c42fe1…`）：

| Release 资产 | 版本 | SHA256（前 8 位） | 说明 |
| --- | --- | --- | --- |
| `S2-HW-Manager-2.0.3.fpk` | 2.0.3 | `593ff02d` | 与「S2 电源灯美化包」统一为同一套实现，美化包 1.1.3 起作废；开机提示音落在 web 就绪后响一声；新增关机末段兜底静音 |
| `S2-dtb-selfheal-1.1.17-r13.run` | 1.1.17-r13 | `791213a5` | 安装逻辑与 r12 逐字节一致，只改卸载：保留公共底座 |
| `S2-dtb-selfheal-1.0.2.run` | 1.0.2 | `3bccaa61` | 能力对齐 r13，新增 `/var/lib/s2-dtb-guard/dtb.ref` |

r1 与其资产保持冻结，不做替换，便于追溯。三个资产的完整 SHA256 见 `SHA256SUMS.txt`。
升级方式：应用中心覆盖装 2.0.3 即可；如果之前装过美化包 1.1.3，先 `sudo bash S2电源灯美化包-1.1.3.run --revert`，再到脚本区执行一次 `20-开关机声光特效.sh`。
## 1.0.4 发布（heal-104）
[heal-104](https://github.com/hapsunnie/wocyber-s2-thermal/releases/tag/heal-104) 是 1.0.3 的补丁版，只修一处：**装完立刻启动实时监测**。

| Release 资产 | 版本 | SHA256（前 8 位） | 说明 |
| --- | --- | --- | --- |
| `S2-dtb-selfheal-1.0.4.run` | 1.0.4 | `866675e1` | 1.0.3 + 装机当场 `systemctl start s2-boot-watch.path`（已在跑则 `restart`） |

1.0.3 只建了 `multi-user.target.wants` 链接并 `daemon-reload`，`.path` 要等下次开机才进 waiting。不重启的机器上「装完就有实时监测」并不成立：`systemctl is-active s2-boot-watch.path` 显示 inactive，体检脚本会报「未在监视 —— 尝试：systemctl start s2-boot-watch.path」，只能手动补一脚。1.0.4 把这一脚写进安装流程，`--status` 增加【立即生效的单元】，安装自检增加「运行中」一项，`--revert` 则先 `stop` 再拆。

dtb（`22c42fe1…`）、`fix-fnenv.sh`（`3c639d89…`）、watcher 三件套、`scsi-rescan.service` 与 1.0.3 **逐字节相同**；`fix-fnenv.service` 是 oneshot，未加 start。1.0.3 未单独发布，能力已被 1.0.4 覆盖。

```bash
sudo bash S2-dtb-selfheal-1.0.4.run              # 安装，或直接覆盖 1.0.3
sudo bash S2-dtb-selfheal-1.0.4.run --status    # 只看现状
sudo bash S2-dtb-selfheal-1.0.4.run --revert    # 还原（先 stop 再拆）
```
## r14 发布（heal-r14）
[r14](https://github.com/hapsunnie/wocyber-s2-thermal/releases/tag/heal-r14) 把 1.0.4 的实时监测三件套并进合规版，解决一个不对称：r13 卸载后落在 1.0.2 档（有开机自检、没有运行期盯守），而想要运行期监测就得再装一遍 1.0.4。

| Release 资产 | 版本 | SHA256（前 8 位） | 说明 |
| --- | --- | --- | --- |
| `S2-dtb-selfheal-1.1.17-r14.run` | 1.1.17-r14 | `50a7e21a` | r13 + `s2-boot-watch.sh/.service/.path`（与 1.0.4 逐字节相同），装完 `[8.1]` 当场启动并验收；卸载保留三件套并把 `.path` 起回来 |

卸载后的档位对比：装 r12 卸完剩残骸；装 r13 卸完 = 1.0.2；**装 r14 卸完 = 1.0.4**（`fix-fnenv` + `s2-boot-watch` 都在跑）。盘上本来没有 watcher 的机器（从未装过 1.0.3/1.0.4），装 r14 再卸仍是 1.0.2，卸载流程会明确 ⚠ 提示。

实现要点（守卫脚本 `s2-dtb-guard.sh` 一字未动，改动全在头部编排与 conf）：
1. 安装期先停 watcher，`[7]` 守卫 `--boot` 写完 fnEnv 之后才在 `[8.1]` 起来，避免自家 watcher 与守卫 `enforce` 抢同一个 fnEnv；
2. `s2-dtb-guard.conf` 的 `SELF_UNITS` / `SELF_SCRIPTS` 显式收进 watcher，从「靠 `has_write` 判否侥幸放过」变成明确豁免；
3. 卸载 `step7` 增两条校验（保留的 `s2-boot-watch.sh` 语法通过、`.path` 在位且已启用，链接缺失当场补建），收尾起回 watcher 并验 `is-active`。

```bash
sudo bash S2-dtb-selfheal-1.1.17-r14.run              # 全新安装（守卫 + 实时监测）
sudo bash S2-dtb-selfheal-1.1.17-r14.run --uninstall --yes   # 退回最小档，卸完是 1.0.4
sudo bash S2-dtb-selfheal-1.1.17-r14.run --status
bash S2-dtb-selfheal-1.1.17-r14.run --check           # 免 root，清单 15 项
```

## 刷机镜像（img-1011）
[img-1011](https://github.com/hapsunnie/wocyber-s2-thermal/releases/tag/img-1011) 是基于 fnOS `1.2.1011`（wocyber-s2 / 3132）底图、离线嵌入 1.0.2 后的整机镜像，刷完即带 r1 DTB 与自愈底座，不需要再敲命令。
| Release 资产 | 大小 | 内容 |
| --- | --- | --- |
| `fnos_1.2.1011_wocyber-s2_3132.zip` | 1.82 GB | 内含 `fnos_1.2.1011_wocyber-s2_3132.img`（3 879 731 200 B） |

镜像内已落位：

- boot 分区：`dtb/rockchip/rk3568-witxiaohui-s2.dtb`（74747 B，`22c42fe1…`）、`rk3568-nanopi-r5s.dtb`（同内容兼容名）、`fnEnv.txt` 里 `fdtfile=rockchip/rk3568-witxiaohui-s2.dtb`
- root 分区：`fix-fnenv.sh` + `fix-fnenv.service`、`scsi-rescan.service`、`/var/lib/s2-dtb-guard/dtb.ref`

校验：zip `6e550fc7cca23e9f44fef6538c87ba2c8790505398cb5250aba9562574691fce`，解压后 img 的 zip CRC32 为 `cdbdbb18`。
该镜像**自带 1.0.2 的开机自检修复**，不是「装完就撒手」：每次开机都会用 sha256 判据核对 `rk3568-witxiaohui-s2.dtb` 与 `fnEnv.txt` 里的 `fdtfile`，不符就从 `/var/lib/s2-dtb-guard/dtb.ref` 回填并把 `fdtfile` 对齐，必要时排期一次重启生效（连续 2 次开机都异常则停手改为告警，防重启循环）。

它**不含 `s2-dtb-guard` 的实时监测**：OTA 在运行期间改动引导配置，1.0.2 要等下次重启才纠正；要运行期就盯住的，刷完再覆盖装 `S2-dtb-selfheal-1.1.17-r13.run`（同源同落位，不冲突）。
## 文件说明
| 仓内路径 | Release 资产名 | 说明 |
| --- | --- | --- |
| `dtb/rk3568-witxiaohui-s2.dtb.orig` | — | 原厂 DTB（74587 B） |
| `dtb/rk3568-witxiaohui-s2-r1.dtb` | — | r1（74747 B） |
| `dtb/rk3568-witxiaohui-s2-r1.dts` | — | r1 反编译文本，带中文注释 |
| `dtb/r1.patch.diff` | — | orig → r1 的完整补丁 |
| `pkg/S2自愈最小包-1.1.17-合规版-r12.run` | `S2-dtb-selfheal-1.1.17-r12.run` | 含 r1 DTB 的自愈包，带 `s2-dtb-guard` 白名单（86383 B，r1 时代产物） |
| `pkg/S2自愈最小包-1.0.1.run` | `S2-dtb-selfheal-1.0.1.run` | 真正最小版：只落 dtb + 锁 `fdtfile` + 开机扫盘（23416 B，r1 时代产物） |
| `pkg/S2硬件管家-2.0.1.fpk` | `S2-HW-Manager-2.0.1.fpk` | 硬件管家 2.0.1（242883 B，r1 时代产物） |
| `pkg/fnos_s2_npu_fix.sh` | `fnos_s2_npu_fix.sh` | NPU 应用层修复脚本，安装 / rollback（8494 B） |
| `SHA256SUMS.txt` | — | 上述文件与历次 Release 资产的校验值 |
r2 的 2.0.3 / r13 / 1.0.2 目前只作为 Release 资产提供，仓内 `pkg/` 仍是 r1 时代的三个文件，两者不冲突（文件名不同）。Release 资产名只支持 ASCII，所以改用了英文名；**资产文件与本地成品字节完全一致**，从 Release 下载后想按中文名安装，改回原名即可，fpk 与 run 都不检查文件名。
文件名带中文，`git status` 里显示为转义码的话执行一次：
```bash
git config --global core.quotepath false
```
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
