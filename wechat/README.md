# 微信管理员端联调版

使用原生小程序选择学生、查看单次和多日评估报告、导出 PDF、查看提醒和确认人工跟进。仅供开发联调。跟进操作会写回服务器，演示时请仅使用获授权的测试记录。

## 电脑模拟器

1. 在仓库 frontend 目录执行 npm ci。使用仓库配套的 Node.js 和 Microsoft Edge。
2. 将授权服务器的网页服务与 PDF 服务分别转发到本机回环端口 53111 和 53223。服务器默认回环端口为 3011 和 51923。示例命令如下。

        ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:53111:127.0.0.1:3011 -L 127.0.0.1:53223:127.0.0.1:51923 USER@HOST

3. 在 wechat 目录执行 node live.cjs，保持窗口开启。模拟器使用 127.0.0.1:51922。
4. 微信开发者工具导入 wechat/mini，选用自己的开发 AppID。本机 HTTP 联调时在本地设置中允许调试地址。使用已授权报告管理员账号登录。

## Windows 手机联调

手机与电脑位于同一可互通的 Wi-Fi。保留上述服务，在 wechat 目录打开 PowerShell，将以下占位符替换成两台设备实际的内网 IPv4。

    $env:DEMO_PC = "电脑地址"
    $env:DEMO_PHONE = "手机地址"
    node phone-live.cjs --init
    node phone-live.cjs

初始化会写入本机公钥与地址到 mini/phone-config.js。请在独立工作副本中联调，提交前恢复该文件的空配置与默认 AppID。私钥仅保存在本机 LOCALAPPDATA 下。监听端口 51924，仅允许指定手机。重新编译并使用有预览权限的微信扫码。

## 云端报告

server 目录提供内网 Nginx 和 systemd 示例。部署前按实际目录调整路径，在服务目录安装微信官方 jweixin-1.6.0.js 为 sdk.js，安装匹配 playwright-core 的 Chromium 与中文字体。导出优先使用云端管理网页，print.css 用于保持曲线和二维码分页完整。本地转发端口拒绝连接时尝试使用 Edge 和本仓库模板。

此版本依赖本机转发。正式发布前需配置 HTTPS、域名校验和服务端权限，移除联调依赖。请勿公开转发端口或提交账号、报告、密钥与终端配置。
