# s2upcheck · 「在线更新」补丁模块 0.2.0

走的是硬件管家 **原生补丁模块通道**（和 SATA 兼容 / USB 兼容 同一条路）：装到 `/etc/s2hwctl/patches.d/s2upcheck/`，框架下一次扫描就在首页「自定义」卡片里生成一张「在线更新」卡，**不改代码、不重打包 fpk、不重启应用**。

> 上一版 0.1.x 走的是「卡片」通道（`/usr/local/share/s2-cards/`），装完不显示——`public/cards.js` 的 `sectionOf()` 只认 `fan / power-led / disk-led / beeper / schedule` 五个子类，新子类无处挂载。那条路已废弃，本版安装时会自动把旧卡片目录移出。

## 产物

| 文件 | 说明 |
|---|---|
| `s2upcheck-0.2.0.run` | 自解压包，`#S2PKG:type=patch ver=0.2.0 root=1`，拖进脚本窗口执行 |
| `module/s2upcheck/module.conf` | 模块注册：`ID=s2upcheck`、`ENABLE=upgrade`、`DISABLE=rollback`、`CONF=/var/lib/s2upcheck/applied` |
| `module/s2upcheck/s2upcheck.sh` | 框架调用入口：`SCRIPT <子命令>` |
| `module/s2upcheck/upcheck.py` | 全部逻辑：检查 / 验签 / 下载 / 校验 / 解包 / 预检 / 备份 / 覆盖 / 重启 / 探活 / 回滚 |
| `module/s2upcheck/ed25519.py` | 与 `app/server/ed25519.py` 同一份纯 Python 实现 |
| `module/installer.sh` | `.run` 的安装器（菜单 1/2/3/0） |
| `build_module_run.py` | 打 payload、写 sha256、注入版本 → 产出 `.run` |
| `selftest_module.py` | 本地自测：status / check / status-static / rollback 空转 / 篡改拒收 |
| `verify_run.py` | 产物结构校验（分界唯一、sha 一致、包内权限、无 CRLF） |

## 卡片上的四个按钮怎么落到这套逻辑

| 界面元素 | 后端行为 |
|---|---|
| 状态行（卡片标题下） | `SCRIPT status`（≤15s、不联网）：当前版本 / 最新版本 / 检查时间 / 任务进度（%） / 可回滚提示 |
| 「详情」里的状态文本 | `SCRIPT status` + `SCRIPT status-static`（上次升级记录、回滚点列表） |
| **启用** | `SCRIPT upgrade`：先检查（联网，双源各 4s 上限）→ 无更新则直接返回「已是最新」→ 有更新则派后台 worker，**1 秒内返回**「已派发」 |
| **停用** | `SCRIPT rollback`：只有「当前版本 == 上次升级结果」且有备份才真回滚，否则空转说明（幂等，防误伤） |
| **移除** | 框架的 `remove_module`：先跑 DISABLE（= rollback，带上行守卫）再摘卡片 |

`op_patch` 每个子命令有 **30 秒**硬超时，`patch_view` 有 **15 秒**——所以 upgrade 只负责派活，真正的下载/解包/重启/探活在 `upcheck.py worker` 里跑，进度写 `/var/lib/s2upcheck/state.json`，首页每 10 秒轮询一次 `/api/state` 自动刷新。

## 安全边界

- 清单必须 ed25519 验签（公钥指纹 `0b7bdbce…520f2be8`），缺签名或改一个字段整份拒收；包体还要 sha256 对上。
- 解包前逐条检查条目：绝对路径、`..`、链接/设备文件一律拒。
- 落地前 `tar` 备份 `server agent power ui scripts cards modules` 到 `/var/lib/s2upcheck/backup-<ts>.tar.gz`；覆盖后重启、25 秒探活失败就 `tar xzf` 还原并重起。
- 不碰 `etc/`、不碰 `/vol1` 数据盘、不碰自愈包与 dtb。
- 真升级会重启硬件管家（3~5 秒不可访问），设备本身不重启。

## 已验证（本机）

```
python selftest_module.py   # 6/6：未检查态、无回滚点、检出 2.0.5→2.0.6、
                            #      status 带出最新版、rollback 空转成功、篡改清单拒收
python verify_run.py s2upcheck-0.2.0.run   # 结构校验通过（4 文件 / 644 与 755 权限正确）
```
另外用管家自己的 `hwctl.scan_patch_modules()` 对着 `module/` 跑了一遍：**零告警**，`enable=['upgrade'] / disable=['rollback'] / conf=/var/lib/s2upcheck/applied` 解析正确。

## 真机三步

```bash
# 1) 硬件管家 → 脚本窗口 → 上传 s2upcheck-0.2.0.run
bash s2upcheck-0.2.0.run --check    # 只验包体，不需要 root
bash s2upcheck-0.2.0.run            # 菜单 1 安装
# 2) 等 10 秒（首页状态轮询），「自定义」出现「在线更新 / UPD」卡片，点「详情」看状态文本
# 3) 点「启用」= 真升级（需要 update/ 里的 2.0.6 已推到 Gitee）；点「停用」= 回滚
```

## 并入 2.0.6 的路径

这套逻辑本来就是正式通道的预演：`upcheck.py` 的 check / worker 两段与 `app/server/s2update.py`、`s2update_apply.py` 协议字段完全一致（同一份 `latest.json`、同一把公钥、同一种 `sig_payload`）。合并时把状态机搬进 `public/update.js` 的弹窗（已有骨架），模块本身可以退役，也可以在正式版里留作「诊断卡」。
