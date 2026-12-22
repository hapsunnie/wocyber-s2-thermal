# S2 硬件管家（s2hwctl）· 工程根

自 2026-12-19 起，本目录是 S2 硬件管家的唯一源码起点。基线取自 S2 真机 `/vol1/@appcenter/s2hwctl`（2.0.5），已并入应用内在线更新能力；不再参照此前 `XXNAS工具箱\s2hw-update` 下的零散副本。

## 结构

| 路径 | 内容 |
|---|---|
| `app/` | 应用根（与真机 `/vol1/@appcenter/s2hwctl` 同构）：`server/ agent/ power/ ui/ scripts/ cards/ modules/ bin/ config/` + `manifest`、`LICENSE`、`wizard/`（后三项取自 `/var/apps/s2hwctl`）。**`cmd/` 不在其下**，唯一真源是工程根的 `cmd/` |
| `app/server/s2update.py` | 检查更新：多源拉 `latest.json`（Gitee 优先、GitHub 兜底）、ed25519 验签、三线版本比对、6 小时缓存 |
| `app/server/s2update_apply.py` | 升级执行器：应用段（解包/预检/备份/rsync/重启/回滚）+ 基础包段 + 自愈段 |
| `app/server/ed25519.py` | 纯 Python ed25519（只依赖 hashlib），RFC 8032 官方向量逐字节通过 |
| `app/server/s2update_pubkey.txt` | 更新清单验签公钥，随应用包发布 |
| `app/server/public/update.js` | 前端提示条：**只提示「有新版本」并定位到卡片**，不做安装动作（安装入口统一在卡片里） |
| `app/server/s2update_card.py` | 「在线升级」卡片后端：三线版本视图、启用/停用每日检查（systemd timer）、立即检查、按段派发更新 |
| `app/cards/update/` | 「在线升级」卡片（`card.json/html/js/run.sh`，`auto_update: true` 随包自动装到卡片目录） |
| `publish/build_update.py` | 打包器：产出 `s2hw-update-<ver>.tar.gz` + 已签名的 `latest.json` |
| `publish/sign_manifest.py` | 密钥生成（`--keygen`）/ 清单签名 / 验签复核 |
| `publish/keys/s2update.key` | **私钥，绝不提交**（同目录 `.gitignore` 已排除 `*.key`） |
| `publish/update.conf.example` | 设备端更新源样例（`UPDATE_URLS / UPDATE_TIMEOUT / AUTO_CHECK`） |
| `install/install-online-update.sh` | 一次性安装器（把更新能力 + 在线更新卡片铺到已装的 2.0.5；`--dry-run/--yes/--restore`）。载荷默认取 `app/` |
| `install/s2update-install-1.2.14.run` | 上面安装器的自解压单文件版：拖进「脚本修复窗口」即可。**文件清单只从安装器的 `FILES=` 解析**，不另抄一份 |
| `publish/build_install_run.py` | 生成 `.run`：解析 `FILES=`（`cmd/*` 取工程根 `cmd/`，其余取 `app/`）→ 打包 `install/` + `app/` → 拼自解压壳；壳必须在 `#__S2_PAYLOAD_BELOW__` 之前 `exit`，否则 bash 会继续解析二进制载荷 |

**`.run` 必须满足脚本网关（`s2gate`）的硬要求**，否则窗口直接拒收：

- 前 5 行内有 `#S2PKG:type=patch ver=x.y.z root=1`（`type ∈ patch/diag/module/install`）；
- 含逐字节等于 `#__S2_PAYLOAD_BELOW__` 的分界行（`s2gate.RUN_MARK`），之后是 tar.gz 原始字节（**不要 base64**，`is_run` 会跳 `bash -n`，二进制段不会被当成命令）；
- 壳里自校验 payload 的 sha256，装前先 `--check` 可免 root 验包体。
| `update/` | 发布物目录：`latest.json` + 包（提交进 Git 仓，Gitee 镜像自动同步） |
| `docs/` | 设计与验证文档 |

## 发版（只维护 GitHub 一处）

```bash
# 只有应用层
python publish/build_update.py --src app --version 2.0.7 \
  --notes "本次更新说明（纯文本）" --out update

# 应用层 + 系统补丁（基础包，承载 dtb / fdtfile）一起推
python publish/build_update.py --src app --version 2.0.7 \
  --notes "..." --out update \
  --system-pkg D:\path\s2-base-pkg-1.0.9.run --system-min-from 1.0.6 --system-reboot

# 再加/单推自愈包（模式收敛，不含 dtb；mode 留空=沿用设备当前档位）
python publish/build_update.py --src app --version 2.0.7 --notes "..." --out update \
  --heal-pkg D:\path\s2-heal-2.0.3.run

git add update/
git commit -m "release: 2.0.7" && git push
```

**未指定的段会沿用上次发布**：`latest.json` 是每次整份重写的，所以 `build_update.py` 开头会读 `--out/latest.json`，本次没传 `--system-pkg` / `--heal-pkg` 的段按旧清单原样带上（含 `version / url / size / sha256 / min_from / mode`），并核对对应文件仍在 `update/` 里、sha256 与旧清单一致 —— 对不上就报错退出，不静默继承。所以：

- 想推新基础包/自愈包 → 显式传该段参数，覆盖旧段；
- 只想推应用本体 → 什么都不用带，两段自动保留；
- 删掉包文件后又忘记重传 → 会直接报错，不会发出一份指向空文件的清单。

`--base-url` 给了值时会同时把继承段的 `url` 前置成该绝对地址（默认留空，仍用相对文件名）。

**设备首次装（2.0.5 → 具备在线更新 + 卡片）**

```bash
python publish\build_install_run.py 1.2.14      # 产出 install\s2update-install-1.2.14.run
```

把 `.run` 拖进管家「脚本修复窗口」执行即可（窗口内自动免 y/N）；也可在 NAS 上 `bash s2update-install-1.2.14.run --dry-run` 先看会改哪些文件。装完应用版本不变，卡片会提示当前最新版可更新——点一次「更新」就完成全链路验证。

**清单签名（一次性配置，之后自动）**

```bash
python publish\sign_manifest.py --keygen      # 生成 publish/keys/s2update.key 与 app/server/s2update_pubkey.txt
```

私钥存在时 `build_update.py` 自动签名；没有私钥会提示「清单未签名 —— 设备端会拒绝系统载荷，只能推应用层」。当前公钥指纹 `0b7bdbce68b168b2…520f2be8`。

- 有公钥 + 签名有效：三线都可推；
- 有公钥 + 清单被改/缺签名：**整份清单不采用**，跳下一个源；
- 公钥缺失：只允许应用层更新，基础包与自愈包一律拒绝（执行器里还有第二道 `job["signed"]` 拦截）；
- `type` 白名单只有 `s2-base-pkg` 与 `s2-heal`，写别的直接丢弃。

**三个载荷走同一条通道、同一次点击**，按 app → 基础包 → 自愈包 顺序执行。基线包与自愈包都**不打进应用包、不进 fpk**，只是 `update/` 目录里的独立文件，由 `latest.json` 引用：基础包负责 dtb 与 `fnEnv.txt` 的 `fdtfile`，自愈包负责 a/b/c 档位收敛，两者互不绑定。

- 基础包：`--check` 自验 → `--status` 装前 → `--apply` → `--status` 必须为 0；失败用参考库上一版安装器还原；装完要重启则界面给「立即重启设备」。
- 自愈包：`--check` → 备份引擎与 `/etc/systemd/system/s2-heal-*` → `--mode=<当前档位>` 收敛 → `--status` 解析档位必须一致且无缺件；失败解回落点备份并按原档位重新 enable。纯 systemd 收敛，不需要重启。

**早期机器与纯净镜像同样走这条路**（不需要额外开关）：

| 机器现状 | 版本探测结果 | 卡片 |
|---|---|---|
| 基础包只有早期的 dtb 版（如 1.0.1） | `1.0.1` | 「有更新 1.0.1 → 1.1.0」，点「更新」 |
| 参考库里没有任何基础包记录 | 空 | 「可安装 · 未安装，将安装全功能基础包」，按钮是「安装」 |
| 纯净镜像，完全没装自愈 | `heal_mode=none`、版本空 | 「可安装 · 未安装，将安装到 B 档」（档位取清单 `mode`，发布时写 `--heal-mode b`） |
| 已装同版本 | 版本相同 | 「无更新」 |

老包的 CLI 契约与新包一致（`--check / --status / --apply`，参考库都是 `/var/lib/s2-ref` + `active/manifest.json`），所以升级器调用方式不用按版本分叉；自愈包的 `--mode=a|b|c` 在未安装的机器上是幂等收敛，能直接落点。历史安装器在仓库 `pkg/Previous_Versions/`（注意那里是 `.sh` 源码，直接回退需要 `.run`），装前日志会记一份只读快照（`fdtfile` 行与 `/boot` 下 dtb 名字/mtime），参考库里没有更低版本时也会明确写「无法自动回退」。

**升级收尾一律交给新代码执行（`server/s2post.py`）**，这是「跨版本不跳步」的根本办法：

升级器进程在启动时就把**升级前**那份代码读进了内存。升级过程中新加的任何步骤，在老进程里根本不存在 —— 2.0.5 一步直升 2.0.8 时，`update_cmd()` 与 `update_manifest()` 是 2.0.7/2.0.8 才加的，所以那次回调没同步、清单没盖章，全部代码换好了却没做收尾。

现在 `s2update_apply.py` 在重启并探活通过后，只做一件事：调 `python3 <新装目录>/server/s2post.py`。这个脚本随每个包一起发布，执行它的一定是**新版本自己**，于是：

- 从任何老版本跳过来，回调同步、清单盖章、卡片对齐都会用最新逻辑补齐；
- 以后新增收尾动作只改 `s2post.py`，**不需要**再靠“必须经过某个中间版本”；
- 每一步各自 `try`，失败只记日志，不把已经成功的升级判成失败（可手工补跑：`python3 s2post.py --job …/job.json --stage …/stage`）。

`min_from` 仍然保留，但只用于「低于某版本必须先手工升级」的硬门槛，不再承担“补做中间步骤”的职责。

**上线前的缺口已关掉**：清单 ed25519 签名 + 载荷白名单已实现并实测（篡改即整份拒绝、无公钥只能推应用层、未知 type 丢弃）。剩下的是流程性动作，不是代码缺口。

Gitee（`hapsunnie/wocyber-s2-thermal`，Pull 镜像）5 分钟内自动同步。清单按版本线分级、文件名均为 `latest.json`：旧版升级器读 `update/`，2.0.7 起的新升级器读 `update-v2/`；新包内置默认源：
`https://gitee.com/hapsunnie/wocyber-s2-thermal/raw/main/update-v2/latest.json` → 失败再走 GitHub Release。

## 边界（升级器只做这些）

- 覆盖 `server/ agent/ power/ ui/`（`rsync --delete`）与 `scripts/ cards/ modules/`（增量）；
- 硬件守护：`agent/s2hw-daemon.py` 与 `/usr/local/bin/s2hw-daemon.py` 不同才动手 → `py_compile` 预检 → 备份旧二进制 → 替换 + `daemon-reload` → 原本 active 才重启 → 8 秒内须回 active 且 3 秒后仍 active，否则换回旧版重起（C 方案）；
- 不碰 `etc/`（配置）、`var/`（用户脚本/日志/备份）、`cmd/`、`manifest`、`/vol1` 其它目录、eMMC 引导；
- 覆盖前备份到 `var/update/backup-*.tar.gz`（保留 2 份），失败自动回滚并重启；
- 版本真源是 `app/server/VERSION`，打包时由 `--version` 写入包内。

## 当前状态

- 版本线：应用发布线 2.0.7（旧线 fpk 兜底整包）→ 2.0.7.1（新线 tar.gz 就地覆盖）；源码树 `app/server/VERSION` 保留 2.0.6.3，打包时由 `--version` 覆盖包内。载荷（基础包 1.0.8 / 自愈包 2.0.2）各自独立版本，互不绑定。
- **2.0.7 的内容**：新增「在线升级」章节 + 卡片（页面 `main.grid` 里 `col-12`、`data-s2c-anchor="update"`，卡片没装整块隐藏）。
  - 卡片上的 **启用 / 停用只管这张卡的驻留服务**：启用 = 写 `s2hw-update-check.timer`（开机 5 分钟后 + 每 24 小时检查一次）并写 `var/update/auto.enabled`；停用 = 停掉 timer。与升级/回滚无关，不会因为停用而丢掉已下载的更新或降版本。
  - 启用后卡片展开三块：**基础包（含 DTB）/ 自愈包 / S2 硬件管家**，各自显示当前版本、最新版本、是否有更新，并各有独立「更新」按钮（点一次只装那一段；`start_update` 用 `only` 限定）。
  - 三块的状态只有四个词：**检查中 / 有更新 / 无更新 / 检查失败**；当前版本为空写「未安装」，最新版本为空写「—」。打开卡片时若本地无缓存（且已启用）会在后台真查一次，前端显示「检查中」并轮询；检查失败会把结果连同原因（HTTP 4xx/超时等）落进缓存，10 分钟后才允许自动重试；点「重试」可立即再查。停用状态下卡片只读缓存、不联网。
  - 页面顶部提示条（`update.js`）读 `/api/update/check?cached=1`（只读缓存），点「去更新」滚到卡片；安装动作只有卡片一处。
  - 卡片随包走：`card.json` 里 `auto_update: true` 的卡片由 `server.py:sync_bundled_cards()`（启动时）与 `s2update_apply.sync_cards()`（升级应用层后）幂等对齐到 `/usr/local/share/s2-cards/<id>`，用户自己写的卡不动。
- 三线判定 + 签名链路本地实测通过：app 2.0.5→2.0.7、基础包 1.0.8→1.0.9、自愈 2.0.2→2.0.3；篡改清单整份拒绝；无公钥只放应用层；`type` 白名单生效；单次验签约 6 ms。
- 分级发布物（双目录清单均 ed25519 签名、`--verify` 通过，清单-包体 size/sha 复核吻合）：旧线 `update/` 放 2.0.7 fpk（**304291 B / sha256 `bb61d51c…7ef0e78`**，应用中心整包安装，内嵌修复版 apply.py 与 v2 派生升级器）；新线 `update-v2/` 放 2.0.7.1 tar.gz（**40 文件 / 256048 B / sha256 `df16fbd3…06169c`**，就地覆盖代码，不写应用中心数据库）。
- **生命周期回调随升级同步**：`cmd/install_callback` 与 `cmd/uninstall_callback` 不在 `@appcenter` 里（在 `/var/apps/s2hwctl/cmd/`），由**随包发布的 `server/s2post.py`** 在升级用新代码跑完之后同步：白名单两个文件、内容相同跳过、`bash -n` 预检、`tar` 备份到 `cmd-prev-<ts>.tar.gz`、失败只记日志不判升级失败。注意 `S2_APP_CMD` 的值是 `cmd/main` 这个**文件**路径（`cmd/main` 注入给子进程的就是它），任何把它当目录用的代码都会在 `/var/apps/<app>/cmd/main` 上 `mkdir` 失败，必须先 `dirname` 再校验 basename 为 `cmd`。新版卸载回调会`disable --now` 并删除 `s2hw-update-check.{service,timer}`、清掉 `/usr/local/share/s2-cards/update`；新版安装回调只在 `var/update/auto.enabled` 存在时把 timer 接回来，绝不主动开启。
- 卡片 `card.json` 增加 `control: false`：不控制硬件的卡（如「在线升级」）不再在标签条上戴「生效中」徽标；`server.py` 的 `_cards_scan()` 把该字段透传进 members，`cards.js` 的 `live` 态与 `mark()` 只对 `control !== false` 的卡生效。`active` 语义未变，`cards_guard` 仍按 active 放行本卡写操作。
- 徽标三级来源（`cards.js` 的 `paint()`）：`live` → 「生效中」；否则看卡片自报的 `s2card:badge`（`detail {subclass,id,text,tone}`）→ 按文本渲染（`.s2c-lk.off` 为灰底「已停止」）；两者都没有就不挂徽标。「在线升级」卡在 `paint()` 里按 `enabled` 自报「已开启 / 已停止」。
- 待办：① 提交 `update/` 验证 Gitee 源可取；② 真机跑 `install/install-online-update.sh`（可拖进脚本窗口，非交互自动跳过 y/N），装完打开管家应看到「在线升级」卡片与三块版本；③ 真机实升一次（app 段最安全，基础包/自愈段要确认档位）。
