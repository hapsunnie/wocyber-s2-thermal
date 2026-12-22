# s2hwctl（s2hwctl）

> **项目主页（含下载与校验值）**：<https://github.com/hapsunnie/wocyber-s2-thermal>
>
> 智小惠 S2（RK3568）的机身 DTB 补丁、自愈包（最小版 / 带守卫版）、NPU 修复脚本都在这个仓库里；本应用包与在线升级清单在 `update-v2/` 目录（应用自己的在线更新读的就是这里），SHA256 见 `SHA256SUMS.txt`。各包的具体版本号以该目录与校验值清单为准，本文不逐一标注。

面向 RK3568 / NanoPi R5S 飞牛定制固件的 **fpk 应用**：把电源灯、硬盘灯、风扇转速（百分比）、
蜂鸣器时长做成可视化调节，并提供「脚本拖放修复窗口」。应用访问端口可自定义。

**fpk 内嵌全部硬件定制脚本**（`app/firmware/`：灯/风扇/电源键/蜂鸣/随机 MAC/
主机名/自愈/DTB）。**安装即自动部署**到系统并启用服务，因此本 fpk 可作为单一交付物，
装到任意 fnOS 固件（无需事先刷定制镜像）即可获得完整 S2 硬件行为；卸载时保留已部署的
硬件行为（只移除应用自身文件）。

## 界面（HUD 科技风）

12 栅格控制台：顶部 HUD 状态栏（权限 / 设备名 / 端口 / 实时时钟 + 底部扫描流光），全宽
「运行总览」含四枚发光环形仪表（CPU 温度、硬盘温度、风扇转速百分比、硬盘数，带刻度环与
温度分级变色）、CPU / 硬盘实时温度趋势曲线、服务状态矩阵；灯光阵列（电源灯 / 硬盘灯
带虚拟状态灯泡、蜂鸣器带波形指示）；风扇控制带按实际转速百分比旋转的可视化扇叶；终端风
脚本修复窗。卡片为玻璃拟态 + 双层背景渐变描边 + 鼠标跟光，背景为粒子星座画布。
纯本地资源，无外链字体与 CDN，适配离线环境与手机；file:// 离线打开自动渲染演示数据。
功能与后端接口保持不变。

## 功能

| 模块 | 可调节项 | 落地点 |
|---|---|---|
| 电源灯 | 自动=网络状态指示（默认路由链路 up → 绿灯亮；down → 红灯亮）；可一键「全灭」手动覆盖（优先级最高） | `s2hw-daemon` 按 `/sys/class/leds` 的 `power:*` 标签驱动；覆盖配置 `/etc/s2hwctl/led-override.conf` |
| 硬盘灯 | 休眠绿心跳（默认）：盘 standby / sleeping 时绿灯亮 2 秒、灭 2 秒（缓慢明灭，不像读写灯快闪），醒着照旧交内核 `ata` 读写闪；点亮由管家在自己的巡检拍里完成，只多两次写节点，不占内存、CPU 开销可忽略。另可选「休眠橙常亮」（红常亮 + 绿半亮，用户态高频翻转，仅盘睡下时约 4% 单核）、「系统原生」、「全灭」 | `s2hw-daemon` 按 `/sys/class/leds` 的 `sataN:*` 标签驱动；覆盖配置 `/etc/s2hwctl/led-override.conf` |
| 风扇 | 三档策略（节能 / 性能 / 自定义）自动温控，CPU 与硬盘曲线各 4 锚点（温度 + 转速百分比） | 曲线写 `/etc/s2hwctl/fan.conf`，`s2hw-daemon` 读它算百分比并写 hwmon 的 `pwm1`；升降档是恒定速率限速器——升档 1.30 %/s、降档 0.45 %/s（`fan.conf` 的 `FAN_RISE_RATE` / `FAN_FALL_RATE` 可调），速率与档宽无关，所以跨锚点没有换挡突变、没有平台段，`pwm1`（256 级）连续变化，`cur_state` 只跟到最近的量化档作内核接手兜底；目标为最高档立即满速，目标为 0 时先降到 30% 起转门槛再连守 3 拍才停（启动保护约 25%，更低起不了转）；CPU 到内核 passive trip（`trip_point_*_temp`，本机 85℃）时守护自己给 100%；SSD / NVMe 温度不参与调速；守护每 4 秒一拍只为界面刷新，机械盘温度按 15 秒取样一次（`fan.conf` 的 `HDD_SAMPLE_S` 可调），窗口内复用同一读数，不重复为查盘电源状态 fork `hdparm` |
| 蜂鸣器 | 一个总开关（开机一声、关机一声两处提示音一起开关）+ 鸣叫时长 30-600ms，可立即试听 | `/etc/s2hwctl/beep.conf`（`beep_ms` / `BEEP_PROMPT`）；作用于 `/sys/class/leds` 里 label 含 `buzzer`/`beeper` 的 LED；报警蜂鸣不受该开关影响 |
| 定时开关机 | 每日定时关机 + RTC 唤醒开机 | `/etc/s2-power-schedule.conf`；`/usr/local/sbin/s2-power-schedule.sh` 生成 systemd timer 并写 `/sys/class/rtc/rtc*/wakealarm` |
| 脚本修复 | 拖入 `.sh` 上传并执行，实时输出日志；内置只读诊断脚本 | `${TRIM_PKGVAR}/scripts` |
| 访问端口 | 安装向导 / 应用设置 / 页面内均可改 | `${TRIM_PKGETC}/settings.conf` |

内置只读诊断脚本：`00-硬件自检.sh`（核对 LED / pwm-fan / thermal / RTC / 网卡是否被内核接管）、
`10-收集诊断信息.sh`。两者都不写任何 sysfs、不装驱动、不刷 DTB、不做自愈。

## 与 DTB 的分工（不再有任何补丁）

DTB 已把 `gpio-leds`（含 buzzer）、`pwm-fan` 做成标准节点，所以本应用只做用户态策略：

- LED / 蜂鸣器：`/sys/class/leds`，按 **label** 发现（`power:green`、`sata1:green`、`buzzer`…），不认 GPIO 号；
- 风扇：`/sys/class/hwmon/hwmon*/pwm1`（0-255）+ `thermal_zone*/temp`；每拍回读 pwm1 纠偏，CPU 到 `trip_point_*_temp`（passive）时自己满转，**不写 `cooling_device`、不以 `cur_state>0` 判接管**（真机上 pwm-fan 的 cur_state 会跟着 pwm1 走）；
- 硬盘温度：`drivetemp` 暴露的 `temp1_input`，不调 smartctl（避免唤醒休眠盘）；
- 网络：`/sys/class/net/*/carrier`，按默认路由网卡，不写死 `eth0`；
- RTC：`/sys/class/rtc/rtc*/wakealarm`。

不再包含：DTB 刷写、`install_all.sh` / `deploy.sh`、`selfheal`、`boot-version-guard`、
fan-control v4/v7 私有驱动、GPIO 直控、`chattr +i`、setmac 守卫。旧补丁文件一律保留在盘上（用户资产），
安装/升级回调只把会抢硬件的 unit **停用禁用**；SATA 兼容 / USB 兼容模块仍走 `patches.d` 框架，由用户自己装。

## 目录结构（fpk 标准）

```
s2hwctl/
├── manifest                 # 应用身份（platform=arm / service_port=18899）
├── ICON.PNG ICON_256.PNG    # 应用中心图标 64 / 256
├── config/privilege         # run-as: root（写 /sys 与 systemd 需要）
├── config/resource          # data-share（脚本共享目录）
├── wizard/                  # install / config / upgrade / uninstall 向导
├── cmd/                     # 生命周期脚本（install / upgrade / uninstall / main …）
└── app/                     # → 安装后 target (TRIM_APPDEST)
    ├── ui/config            # 桌面入口（port 用 ${wizard_port}）
    ├── ui/images/           # icon-64.png / icon-256.png
    ├── bin/s2hwctl-cli      # 命令行入口
    ├── server/server.py     # HTTP 服务（Python 标准库，无第三方依赖）
    ├── server/hwctl.py      # 硬件控制层（op 分发表，只读标准 sysfs）
    ├── agent/s2hw-daemon.py # 唯一硬件守护：LED / 风扇 / 温度
    ├── power/               # 标准 RTC 定时开关机
    ├── scripts/             # 内置只读诊断脚本
    ├── cards/fan-curve/     # 温控曲线卡片（只写 fan.conf）
    └── modules/             # 可选兼容模块（SATA / USB，patches.d 框架）
```

## 打包

不需要 fnpack，工程自带一个零依赖脚本（Python 3，Windows / Linux 都能跑）：

```bash
python _tool/build_fpk.py          # 读 manifest 的 version，产出 s2hwctl-<version>.fpk
python _tool/build_fpk.py --check  # 只校验目录结构，不打包
```

产物结构与官方 fpk 一致：外层是 `gzip(tar)`，成员为 `app.tgz` + `LICENSE` + `ICON*.PNG` +
`manifest` + `config/{privilege,resource}` + `cmd/`（9 个生命周期脚本）+ `wizard/`；
`app.tgz` 内层是 `app/` 下的裸目录树（`agent/ bin/ cards/ cards-pending/ modules/ power/ scripts/ server/ ui/`）。
权限按类型自动给：`cmd/*`、`wizard/*` 与 `app/` 内的 `*.sh`、`*.py`、`*.run`、`bin/s2hwctl-cli` 为 0755，
其余 0644，uid/gid 归 0。

打完先自检一次：`tar tzf s2hwctl-<version>.fpk` 应能看到 24 个成员，
`tar xzOf ... app.tgz | tar tz` 应能看到 45 项且不含 `firmware/`、`install-1014/`、`fan-v4/`。

## 安装

**下载地址**：<https://github.com/hapsunnie/wocyber-s2-thermal> → 仓库 `update-v2/` 目录里的 `s2hwctl-<版本>.fpk`（取最新的一份）
（与仓库内 `pkg/` 下的同名包字节一致，SHA256 见 `SHA256SUMS.txt`；仓库同样可从源码页打包：
`python _tool/build_fpk.py`）。

> **与美化包统一**：开机 / 关机声光只保留内置脚本 `20-开关机声光特效.sh` 这一套，
> 「S2 电源灯美化包」已作废、不再单独发布。两套并存会抢同一对电源灯与蜂鸣器，**别同时装**；
> 已装美化包的机器先 `--revert` 卸掉，再到脚本区执行一次 20 脚本即可平滑接上（`beep.conf` 不动）。
> 本版还补了 `/lib/systemd/system-shutdown/s2-beep-off.sh` 关机末段兜底静音，
> 并把 `beep.conf` 的读取扩成 JSON 与 `KEY=value` 都认。

> **硬盘温度通道由应用自己保证**：安装/升级回调和会检查 `/etc/modules-load.d/drivetemp.conf`
> ——不存在就写、模块没加载就 `modprobe drivetemp`，写完自检一次 `hwmon` 里有没有
> `drivetemp|nvme|sata`，没有就往 `server.log` 记一条 `!!`。所以刷机只装最小自愈包
> 也不会再出现「硬盘温度显示 —、盘热风扇不加速」的静默降级；已存在的同文件一字不改，卸载也不动它。

应用中心 → 设置 → **手动安装应用** → 选择 `s2hwctl.fpk`；或在设备上：

```bash
appcenter-cli install-fpk s2hwctl.fpk
appcenter-cli start s2hwctl
```

安装向导可设置端口（默认 18899）、是否安装开机灯光服务。**不再设置访问口令**：
脚本窗口默认关闭（`->`），要开窗就在页面最下面那个输入栏输这台设备的系统账号密码 ——
管理员账号密码 → `#>` root，普通账号密码 → `$>` 普通权限；`$>` 遇到要 root 的脚本会再要管理员密码。

> **ARM 说明**：manifest 里 `platform=arm`（R5S 是 arm64）。若应用中心提示架构不匹配，
> 把 manifest 改成 `platform=all` 重新打包即可。

## 端口为什么用三级优先级

`service_port` 只在打包时固定，`TRIM_SERVICE_PORT` 首次安装后就不再变化，用户在向导里
改的 `wizard_port` 不会自动回灌。因此：

1. `install_callback` / `config_callback` 把端口写进 `${TRIM_PKGETC}/settings.conf`
2. `cmd/main` 启动时按 `settings.conf → TRIM_SERVICE_PORT → 18899` 取端口
3. 桌面入口 `app/ui/config` 用 `"port": "${wizard_port}"` 跟随变化

页面里改端口会写 `settings.conf` 并自重启（后台执行 `cmd/main stop → start`）。

## 权限：root 与非 root 两条路

- **root 模式**（默认声明 `"run-as": "root"`）：直接写 sysfs / conf、重启服务。
  第三方 root 应用只能在应用中心「手动安装」，不能上架应用商店 —— 自用无影响。
- **应用用户模式**：页面只读。把 `app/agent/s2hw-agent.py` 以 root 部署为服务后，
  页面会把 `{op, params}` 转发到 `http://127.0.0.1:8899` 代为执行：

```bash
install -m 755 app/agent/s2hw-agent.py /usr/local/sbin/s2hw-agent.py
install -m 644 app/agent/s2hw-agent.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now s2hw-agent
```

页面右上角徽章会显示当前是「root 直控」还是「应用用户（需代理）」。

## 与既有定制组件的关系（零补丁）

`cmd/install_callback` 不再调用 `deploy.sh`、不再跑 `install_all.sh`、不再刷 DTB。它只做三件事：

1. 把 `app/scripts/*.sh` 拷进应用脚本区（**只读诊断**，不改任何东西）；
2. 安装 `s2hw-daemon`（灯 / 风扇 / 温度）与 `s2-power-schedule.sh`（RTC 定时开关机）；
3. 铺卡片（`app/cards`）与可选兼容模块（`app/modules`，只铺不跑）。

旧补丁服务（`fan-control` / `fan-policy` / `fan-api` / `sata-led-manager` / `power-led-net` /
`power-key-daemon` / `random-mac` / `set-hostname` / `selfheal` / `boot-version-guard` /
`s2-setmac-guard` 及其 timer）会被 **停用 + disable**，文件原样保留在盘上 —— 这些是用户资产，
一律不删；不清 DTB、不动 `/boot`、不解锁/不加锁任何 `chattr +i` 文件。

| 本应用安装的东西 | 落点 |
|---|---|
| `s2hw-daemon.py` + unit | `/usr/local/bin/s2hw-daemon.py`、`/etc/systemd/system/s2hw-daemon.service` |
| `s2-power-schedule.sh` | `/usr/local/sbin`（生成 `s2-power-shutdown.timer` / `s2-power-wake.service`） |
| 只读诊断脚本 | `${TRIM_PKGVAR}/scripts`（`00-硬件自检.sh`、`10-收集诊断信息.sh`、`_common.sh`） |
| 配置 | `/etc/s2hwctl/fan.conf`、`led-override.conf`、`beep.conf`；运行时快照 `/run/s2hwctl/fan-status`（tmpfs，不占 eMMC） |
| 卡片 | `/usr/local/share/s2-cards/fan-curve` |
| 兼容模块 | 只铺到外置脚本区，由用户自己装；落点仍是 `/etc/s2hwctl/patches.d/<id>/` |

卸载只移除本应用自己的守护、unit 与 CLI，并解锁历史上被 `chattr +i` 过的文件（只解不锁）；
旧补丁文件与 `patches.d` 原样保留，只有卸载时选「清空数据」才会按 `module.conf` 反安装 patches.d 里的模块。

**运行时状态一律走 tmpfs**：凡是"下一拍就作废、掉电没有保留价值"的东西（实时快照、去抖时间戳）都写
`/run/s2hwctl`，由 unit 的 `RuntimeDirectory` 建目录、退服即清；`/var/lib`、`/var/apps` 只放需要跨重启
保留的少量状态（升级缓存、任务日志、卡片选中态）。eMMC 上的 btrfs 对"每几秒重写小文件"最敏感，
这类写入一律不进系统盘。

内嵌温控引擎（基础包 `s2-fan-hdd`）判断"守护是否在跑"时，第一判据是读 `/var/lib/s2hwctl/fan-status`
并看 25 秒内的 mtime。本版起该文件搬到 `/run/s2hwctl/fan-status`，旧引擎读不到会落到第 2、3 判据
（`systemctl is-active s2hw-daemon`、`pgrep -f s2hw-daemon.py`），仍然判定为在跑、照样让位；基础包把
`HWCTL_STATUS` 指到新路径后第一判据即恢复。
