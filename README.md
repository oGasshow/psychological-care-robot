# 心理疏导机器人系统

面向树莓派和开发电脑的心理陪伴平台，提供豆包实时语音、对话记录、PHQ-9／GAD-7 辅助采集、情绪趋势和评估报告。管理员可以远程查看报告、核实安全关注线索并记录人工跟进。

[使用手册](docs/USER_MANUAL.md) · [快速开始](docs/getting-started.md) · [评估报告说明](docs/features/user-report-template.md) · [微信小程序](wechat/README.md) · [全部文档](docs/README.md)

## Windows 完整运行包

[打开 2026-12-22 发行页](https://github.com/oGasshow/psychological-care-robot/releases/tag/windows-portable-20261222) · [下载 PowerShell 还原脚本](https://github.com/oGasshow/psychological-care-robot/releases/download/windows-portable-20261222/restore-windows-release.ps1) · [查看脚本源码](tools/restore-windows-release.ps1)

想在 Windows 64 位电脑上直接体验，请使用发行页的完整包。它包含 Python、Node.js 22、依赖、前端构建和 SEGA 推理模型。GitHub 的 Code → Download ZIP 仅含源码。模型可使用 CPU，也可在驱动兼容时使用 NVIDIA 显卡。

1. 将还原脚本保存到空目录，预留至少 18 GB 空间。在此目录打开 PowerShell 并执行以下命令。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\restore-windows-release.ps1 -Download
```

2. 脚本自动下载 61 个分卷和校验清单，验证后合并为 `project01-windows-complete-20261222.zip`。断网后可重跑命令。也可手动下载所有分卷和 `windows-complete-manifest.json`，放到脚本所在目录，运行时去掉 `-Download`。
3. 解压到新的短路径，例如 `D:\Project01`，阅读 `START-HERE.md`，双击 `Start-Project-Portable.cmd`。首次配置实时语音时输入自己的豆包语音 API Key，按回车跳过可先体验离线功能。`Check-SEGA-Portable.cmd` 可独立检查模型。
4. 量表引导默认开启。接入已部署的服务器需单独授权，用户端用 `Configure-Edge-Portable.cmd`，管理员端用 `Configure-Reports-Portable.cmd`。交付包不含生产密码、私钥或用户数据库。

**完整 ZIP 的 SHA-256**

`d126fca21c681b69279d4a6f3910ed8f02c7f267c3d2e47016ccd84ce0e08803`

## 2026-12-22 版本

- 语音陪伴页新增「量表评估」。点击后先自动保存，再从首题或下一道未答题继续，安全核查优先。
- 静默 20 秒或离开语音页时暂存。暂停会冻结倒计时，回到页面可继续原来的对话。选择「结束对话并查看报告」或「退出登录」后归档。
- 自动筛查在暂存与结段时检查累计负面发言。达到 9 条、具备 3 组有效语音问答且没有待采集任务或复测限制时，才进入 SEGA 评估。符合触发条件时可在本轮对话继续 PHQ-9。

## 访问入口

| 入口 | 使用方式 |
|---|---|
| 用户端 | 在已配置的 Windows 电脑运行 [Open-NormalMode.cmd](Open-NormalMode.cmd)，打开 [本机登录页](http://127.0.0.1:51078/login) |
| 管理员端 | 运行 [Open-ServerReports.cmd](Open-ServerReports.cmd)，通过受限 SSH 隧道打开 [管理员登录页](http://127.0.0.1:53111/login) |
| 微信小程序 | 使用微信开发者工具导入 [wechat/mini](wechat/mini)，参阅[联调说明](wechat/README.md) |
| 公开心理自评 | 访问 [独立心理自评站](http://8.134.12.11/psych-test/) 或扫描评估报告第 09 区的二维码 |

当前云服务器为 `8.134.12.11`。公网 HTTP 只提供独立自评站。管理员网页、报告 API 和 PostgreSQL 使用各自的受限入口。账号、连接配置和授权接入包按[新服务器部署记录](docs/operations/fresh-server-2026-12-08.md)交付。

## 微信小程序管理员端

当前为开发联调版，源码位于 [wechat](wechat/README.md)。请从仓库获取此模块，2026-12-22 的 Windows 发行包早于小程序提交。

使用已授权的报告管理员账号登录，选择「正式记录」或「测试记录」，按用户名搜索学生。可切换已归档会话，查看本次、近三天或近七天的报告并导出 PDF。待联系提醒需人工核实，确认跟进后会同步到网页管理员端。

### 电脑重启后如何恢复

1. 按[联调说明](wechat/README.md)恢复管理端和 PDF 服务的 SSH 转发，保持连接窗口打开。
2. 在仓库的 wechat 目录执行 `node live.cjs`，保持运行。微信开发者工具导入 [wechat/mini](wechat/mini)，点击「编译」。
3. 手机预览还需在同一 Wi-Fi 下启动手机联调服务。电脑或手机地址变化时，按联调说明更新地址、重新初始化并扫码。

| 现象 | 先检查 |
|---|---|
| 模拟器登录提示连接被拒绝 | 打开[本机报告服务状态页](http://127.0.0.1:51922/health)。打不开时先启动 live.cjs |
| 状态页正常，登录或学生列表返回 502 | 检查管理端转发端口 53111 和服务器连接 |
| 可以登录但云端 PDF 导出失败 | 检查 PDF 转发端口 53223 和云端渲染服务 |
| 模拟器可用，手机连接失败 | 检查手机联调服务 51924，以及 DEMO_PC 和 DEMO_PHONE 是否与当前地址一致 |

## 语音陪伴与量表

- 正常模式优先倾听和安抚。开始对话后点击“量表评估”，就地保存完成后助手会主动询问 PHQ-9 首题或下一道未答题。如需确认当前安全情况，助手会先做安全确认。手动推送无需等待 SEGA 分析，已完成或已拒绝后可立即重新开始。自动筛查仍按原有触发条件和复测间隔运行。
- 作答按确认的频率计分。用户主动提问、求助或换话题时，优先回应用户。未完成任务可在后续会话继续。
- 发现明确安全关注线索时优先提供安全关怀。管理员端定期检查已保存的记录，显示待联系提醒并支持记录人工跟进。联系人须经同意登记。系统不自动发送短信或拨打电话。
- 提出当下安全核查后，可识别「没有了」「我现在不会伤害自己了」「我想好好活着」等口语回应，包括逗号连接的组合回答。答复含糊或仍有危险表达时，继续保留安全关注。

SEGA 提供辅助筛查实验能力，支持 CPU 和 CUDA。通过源码安装时需另行准备模型及提取环境。目标设备表现与实际筛查效果仍需验证。详见[量表采集说明](docs/features/screening.md)和[模型权重交接](docs/operations/model-release.md)。

## 评估报告

- 支持本次对话、近三天和近七天。多日报告直接汇总范围内已结束且完整的会话，采用最新一次有有效作答的独立任务计分。“本次对话”的量表分数按同一轮任务累计到所选会话，已完成后的日常闲聊不沿用旧分。情绪趋势、风险信号与摘要仅取当次证据。完成量表后默认保留 14 天复测冷却期，下一轮从零开始。
- PHQ-9 和 GAD-7 合计 16 项，满分 48 分。未完成时按有效作答估算，0 项有效答案时不计分。“置信度”表示作答完成率。情绪趋势单独计算。
- 第 08 区「综合评估与后续关注建议」沿用第 06 区勾选的原标签。用户端可用脱敏主题摘要生成建议，超时或校验失败时采用规则文案。安全处置、完整度和免责声明由代码生成。管理员端只读取共享的建议缓存。
- 两端共用九区报告模板。已验证普通样本可打印为一页 A4，保密页脚和二维码完整。较长报告可以分页。

辅助评分、情绪分类和模型建议仅供关怀参考。使用方法、分数口径与接口见[评估报告说明](docs/features/user-report-template.md)。

## 独立心理自评

[独立静态源码](public-psych-test/)包含 PHQ-9、GAD-7、DASS-21、PSS-10、ISI、WHO-5 和 K10。无需登录，浏览器在当前页面完成作答、计分和分段展示。答案和结果不上传，也不进入项目内的用户报告。量表使用中文参考表述，结果不构成医学诊断。

自评站可独立托管，服务器 [Nginx 配置](deploy/public-psych-test.nginx.conf)仅允许公开静态文件。更换公开地址时，更新[二维码生成脚本](tools/generate_psych_test_qr.py)中的地址后重新生成 SVG。

## 安装与更新

```bash
git clone https://github.com/oGasshow/psychological-care-robot.git
cd psychological-care-robot
```

1. 按[快速开始](docs/getting-started.md)安装 Python 3.13 或以上版本、Node.js 22 和锁定依赖。Windows 可用 [Setup-Project.ps1](Setup-Project.ps1)。
2. 已配置的电脑用 [Open-NormalMode.cmd](Open-NormalMode.cmd)启动或更新普通模式。注册或登录后补齐紧急联系人，再开始语音。使用 [Stop-Project.cmd](Stop-Project.cmd)停止服务。
3. 仅演示采集流程时可用 [Open-CollectionDemo.cmd](Open-CollectionDemo.cmd)。演示使用[隔离数据](docs/operations/collection-demo.md)。
4. 升级已有中央 PostgreSQL 时，由数据库管理员按顺序检查并应用[建议缓存迁移](deploy/migrations/20261214-template-advice-cache.sql)和[语音连续性迁移](deploy/migrations/20261220-voice-continuity.sql)，再更新后端。现有生产连接请按[终端与中央部署指南](docs/operations/edge-central.md)配置。

发布仓库包含源码、依赖锁、测试、配置示例和使用手册。真实密钥、业务数据、`runtime/`、构建产物和模型权重由各环境独立管理。

## 目录

| 目录 | 内容 |
|---|---|
| `backend/` | FastAPI、语音与报告逻辑、分析 worker 和测试 |
| `frontend/` | Next.js 用户端、管理员端和打印模板 |
| [wechat/](wechat/README.md) | 微信管理员小程序、联调服务和 PDF 导出配置 |
| `public-psych-test/` | 独立静态心理自评站及计分测试 |
| `device/` | 终端适配 |
| `deploy/` | 服务配置、部署脚本和数据库迁移 |
| `tools/` | 发布、检查和二维码生成工具 |
| `docs/` | 使用手册、开发交接与部署记录 |

## 项目来源

基于 [Ethanwhh/xinyi](https://github.com/Ethanwhh/xinyi) 增量开发，保留 [MIT 协议及版权署名](LICENSE)。原始项目说明保存在[上游归档](docs/upstream/xinyi-original.md)。
