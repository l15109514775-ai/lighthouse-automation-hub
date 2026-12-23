# Lighthouse · 灯塔字幕工作台与自动化中心

咕噜咕噜灯塔字幕组把日常协作和内容发布放在同一套项目里。组员在网页认领任务、交付字幕和成品，审核员核对版本，发布人员看过 B 站投稿截图后再确认。服务器负责执行耗时任务，也能独立跟踪获授权的 X 推文和 YouTube 回放。

[使用工作台](subtitle-platform/README.md) · [查看部署边界](docs/workbench-overview.md) · [运行离线测试](#在本地验证) · [日常运维](docs/operations.md)

## 一条视频怎样完成

1. **申请字幕。** 组员上传原视频，填写标题和时段。符合白名单及额度的申请进入自动审批流程，其余留给组长处理。
2. **生成初稿。** 执行器领取任务、提取音频、识别语音、翻译和校对，回传字幕与处理报告。人工听校和最终审核由成员完成。
3. **协作交付。** 项目负责人分配翻译、校对、时间轴、压制和封面任务。每次提交保留版本，审核结果与贡献记录相互关联。
4. **确认投稿。** 有权限的发布人员在项目内上传成品，填写标题、简介、转载来源、标签和封面。服务器准备草稿并回传截图。复核通过后才允许正式提交，平台接收、审核和公开是不同状态。

## 按工作内容找入口

| 想做什么 | 入口 | 关键约定 |
| --- | --- | --- |
| 管理成员、项目、审核和积分 | [工作台前端](subtitle-platform/site/) · [数据库](subtitle-platform/database/) | 每次审核绑定项目、任务和交付版本。各类白名单分别授权 |
| 申请和处理云字幕 | [调度与音频交接](subtitle-platform/runner/) · [字幕执行器](subtitle-platform/worker/) | 限额按成员和全组分别计算。保留识别证据与人工听校环节 |
| 在 QQ 查进度、接收提醒 | [机器人插件](subtitle-platform/bot/plugins/) · [配置指南](docs/qq-bot.md) | 绑定成员身份，按收件人核对通知状态 |
| 发布成品和图文动态 | [发布流程](docs/workbench-overview.md) · [消费者](services/hub/oa_private_draft.py) | 成品沿用项目内复核。手动图文动态使用独立白名单 |
| 制作中文译图 | [推文流程](docs/tweet-translation.md) · [排版器](compositor/) | X API 发现、翻译与独立校对、回复和引用排版、发布回执与编辑版本防重 |
| 处理直播回放 | [回放流程](docs/youtube-replay.md) · [获取条件](docs/youtube-download-access-policy.md) | RSS 发现，核验回放和音视频轨道，依队列采集、校验、分段和核对稿件 |
| 查看运行情况 | [只读监控](docs/oa-monitor.md) · [备份预算](docs/backup-headroom.md) · [发布清单](docs/release-inventory.md) | 标明采集时间、未决结果和缺失的监控来源 |

## 服务怎样配合

```mermaid
flowchart LR
    Member[字幕组成员] --> Site[字幕工作台]
    Site <--> DB[(CloudBase PostgreSQL)]
    Site <--> Store[私有素材存储]
    QQ[QQ 机器人] <--> DB
    DB <--> Worker[字幕执行器]
    Store --> Worker
    DB <--> OA[成品与动态发布队列]
    OA --> B[B 站]
    X[X API] --> Tweet[翻译与译图]
    Y[YouTube RSS] --> Replay[回放采集与校验]
    Tweet <--> Ledger[(中枢 SQLite)]
    Replay <--> Ledger
    Ledger <--> Pub[发布与对账]
    Pub --> B
    Ledger --> Monitor[只读状态与告警]
```

CloudBase 保存团队协作记录、授权和业务结果。自动化服务用 SQLite 记录任务、租约和平台回执。两端通过受控接口交接，独立进程可在对话窗口和本地电脑关闭后继续运行。上图表示业务关系，实际网络连接、存储及计算节点可分开部署。

## 在本地验证

需要 Node.js 22 或兼容版本、Python 3.12 和 npm。以下命令从仓库根目录运行。安装依赖需要访问软件源，测试使用合成数据，不需要真实云账号或 B 站登录。

```bash
cd subtitle-platform
npm ci --ignore-scripts
python -B tools/workbench_modules.py --check --through 079
npm test
python -B tools/check_release.py
```

- **新建环境**　先读[工作台安装指南](subtitle-platform/docs/workbench-install.md)，选择基础安装或完整安装。完整模式包含项目投稿、动态、自动审批和后续保护。
- **已有工作台**　先看[独立版兼容说明](subtitle-platform/legacy/README.md)。核对现有函数和权限，禁止对已有数据库执行首装包。
- **中枢维护者**　从[核心离线检查](docs/core-offline.md)和[服务编排](compose.yaml)开始。示例采用 `DRY_RUN`，采集和回放发布由独立配置启用。根目录 Compose 不会创建 CloudBase 环境、网站或 QQ 账号。

## 运行边界

- 只处理拥有相应权限的内容。遇到登录、人机验证、访问限制或投稿结果不明确时，保留现场并先核对结果。
- API、模型、存储和服务器需自行配置并承担相应费用。无需向仓库提交密码、会话文件、真实视频或生产数据库。
- 源码合并后，网站和服务仍可独立升级。不要用默认配置替换正在工作的服务。测试通过、上线和平台公开需要分别核实。

本项目自有代码采用 [GNU AGPL-3.0](LICENSE)。字幕工作台保留[原许可证](subtitle-platform/LICENSE)、[第三方说明](subtitle-platform/THIRD_PARTY_NOTICES.md)及[安全说明](subtitle-platform/SECURITY.md)。排版器与历史字幕组件按 [.gitmodules](.gitmodules) 固定来源，遵循各自许可。
