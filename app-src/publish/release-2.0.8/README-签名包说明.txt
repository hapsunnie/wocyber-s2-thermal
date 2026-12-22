s2hwctl-2.0.8 包说明（发布版 = 签名版）
==========================================

发布用包：s2hwctl-2.0.8.fpk  329,070 B
sha256：2bf411369e519562ce47207f6d2634ff380763448a32c931cf1f07681cfae2ce

同目录三份文件：
  s2hwctl-2.0.8.fpk            签名版（与 update-v2、pkg 同一字节，发布用）
  s2hwctl-2.0.8-unsigned.fpk   未签名版 319,750 B（备件，本地调试用，不发布）
  README-签名包说明.txt         本文件

一、签名版怎么来的
------------------
NAS（192.168.1.251）上用 fnpack 1.3.3 出包：
  sudo fnpack build -d /vol1/s2-work/s2hwctl-fnpack-trial
源码由 2.0.8 发布包还原（manifest + app/ + cmd/ + config/ + wizard/），
8 个关键文件（hwctl.py、server.py、s2update_apply.py、s2hw-daemon.py、
app.js、style.css、index.html、card.js）与 D 盘源码 sha256 逐字节相同。
manifest.checksum 由 fnpack 重算为 4b00f083…（= 新 app.tgz 的 md5）。

证书：/root/.config/fnpack/certificates/developer.crt
      SHA256 指纹 e80b8ebd…2a53，签发者 CN=fnOS App Center CA，有效期至 2027-12-22
签名：META-INF/signature.json，RSA-SHA256；包内 21 个文件在 checksums.json 中 sha256 全部自洽，无缺项无多项

二、清单已重签
--------------
update-v2\latest.json 用 build_update.py --app-fpk 重新生成：
  size 329070、sha256 2bf41136…e2ce、sig ed25519 d/kQlHAocksB9N3/…
系统补丁 1.0.10 与自愈包 2.0.2 的条目未变。

三、已知现象（保留备查）
------------------------
1) fnOS 1.2.1202 的 trim_app_center 对 fnpack 1.3.3 签名的包，曾弹出「安装文件校验失败／可能已被篡改」。
   官方论坛已有复现：换官方签发证书、fnpack build --key/--cert 显式指定，结果一致，镜像内 fnpack 与系统自带 md5 相同。
   同一台机器随后重装已正常安装，判断为应用中心校验结果刷新存在时延，而非包本身异常。
2) 手机飞牛 App 1.38.4 手动安装不提交 signatureConfirmation 字段，对未验证包必然失败；请用网页端应用中心。
3) fnpack 对 cmd/* 的权限位是 0707，自研打包器是 0755，实测安装与执行均无影响。

四、商店上架（暂不做）
----------------------
本应用绑定 wocyber S2 的 DTB 节点，不适合作为通用应用上架；开发者中心的 s2print 条目另行处理。
上架链路与本机安装校验是两条不同的链：上架由平台服务端验签，本机由应用中心本地校验器判定。
