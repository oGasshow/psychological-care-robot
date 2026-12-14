# 新服务器部署记录（2026-12-08）

按负责人要求在新服务器全新部署，未连接旧服务器，未恢复旧数据库、旧账号、旧对话或量表记录。已有用户需要重新注册。初始数据库只保留一个管理员账号。

## 服务与接入

- 服务器：8.134.12.11，Ubuntu 22.04；应用目录 `/opt/robot-care-central/app`。
- 服务源码版本：`fb3c95bdbb5dcc33db09b38db80686330c1f00c5`。
- PostgreSQL 14 数据库 `robot_care`，仅在本机回环地址监听 5432。
- 管理 API：`robot-care-central-api`，127.0.0.1:8011。
- 管理网页：`robot-care-central-web`，127.0.0.1:3011。
- 数据库和管理服务均已设置开机启动。服务器不运行语音或分析 worker。
- 终端使用受限 SSH 账号 `robotedge` 转发数据库；管理员使用 `robotreports` 转发管理网页。两者只允许对应端口转发。
- 新生成数据库凭据、应用签名密钥、设备及管理员转发密钥；配置保存在私有目录中。

本机 `D:\project01` 已切换到新服务器：

1. 用户端运行 `Open-NormalMode.cmd`，打开 `http://127.0.0.1:51078/login`。如直接调用 PowerShell，使用 `Open-ProjectMode.ps1 -Mode Normal`。
2. 管理员运行 `Open-ServerReports.cmd`，打开 `http://127.0.0.1:53111/login`。
3. 管理员应用账号为 `care_manager`。独立随机密码保存在本地私有文件 `runtime/server_migration_20261208/管理员登录信息.txt`，与服务器 SSH 账号无关。
4. 本地数据库隧道使用 127.0.0.1:55432。本地健康检查 `http://127.0.0.1:51077/health` 应显示 `role=edge`、`storage=server-postgresql`。

这些 localhost 地址是当前电脑的入口；管理员换电脑时需安装私有转发包。公网 IP 直接访问不提供管理页面。

## 私有交付与备份

本机私有配置：`runtime/edge-central/`。本次生成配置、原配置备份、主机密钥及交付包保存在 `runtime/server_migration_20261208/`，不包含服务器 SSH 密码。

新服务器对应安装包位于该目录下的 `bundles/`：

- `robot-care-raspberry-pi-private.zip`：树莓派源码、安装脚本和新服务器连接配置。
- `robot-care-administrator-windows-private.zip`：Windows 管理员转发工具及受限连接凭据。
- `package-manifest.json`：两个 ZIP 的大小和 SHA-256 校验值。

包内 `新服务器部署说明.md` 为本次接入说明。量表、语音、模型推理仍由终端承担；包不包含跨平台模型运行环境和模型权重，树莓派硬件上的音频及推理需另行验收。

服务器初始数据库备份：`/opt/robot-care-central/private/initial-fresh-20261208.dump`（仅 root 可读）。此备份是部署验证后产生的新库快照，包含新管理员，不包含旧服务器业务数据。后续业务数据仍需另行安排定期备份。

服务器检查记录：`/opt/robot-care-central/private/verification.json`、`final-checks.json`。服务配置：`/etc/xinyi/central.env`；私有部署参数：`/opt/robot-care-central/private/deployment.json`。

## 已验证的范围

注册及基础信息入库、普通用户登录、对话及消息保存、三个时间范围的报告接口、管理员登录并读取同一用户报告、安全提醒查询、中央服务禁止普通注册、终端禁止管理接口均已实测通过。受限 SSH 隧道和数据库角色权限已检查，服务健康检查及登录页面返回 200。

部署测试使用虚构账号，该账号及其关联数据已清理。清理后新库为用户 1、管理员 1、会话 0、消息 0、量表结果 0。未执行真人语音、短信、外呼或树莓派硬件测试。

本地启动工具增加了空用户列表的兼容处理，避免在全新数据库启动时读取不存在的演示用户；活动运行目录为 `runtime/normal_fresh_20261208`，不自动创建历史演示账号。

## 本次源码回归

使用隔离的本地测试数据库执行以下回归，20 项通过；不连接正式数据库，也不调用真实语音。覆盖空用户列表首次启动、注册及重启后登录、原演示生命周期、端口归属、记录保存、终端/中央角色隔离和交接下载参数校验。

```powershell
./.venv/Scripts/python.exe -m pytest backend/tests/test_care_deployment.py backend/tests/test_processes.py backend/tests/test_edge_storage.py backend/tests/test_private_handoff_fetch.py -q
./.venv/Scripts/python.exe tools/check-docs.py
```

文档检查覆盖本地文件链接与导航；不验证外部网址或标题锚点。上述检查均已通过。

## 本地后续回退

2026-12-08 开发电脑按负责人要求撤销12月7日的温和问法改写及当天的危机拒答替换，恢复两次修改前的本地语音逻辑。新服务器部署、数据库、账号、密钥、转发入口与空用户列表启动修复均保留；不删除业务记录。本次未改写GitHub或服务器已部署源码，前述版本号仍为服务器部署时的版本。
