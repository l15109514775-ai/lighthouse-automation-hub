# ④ X 推文自动翻译与 B 站动态

推文从采集到 B 站动态，经过来源核验、去重、翻译、独立质检、排版、发布授权与结果核对。普通人工审核流程和已授权的机器审核流程各自保留证据。机器处理不会填写人工审核字段。

## 官方 API 关系帖

启用 `machine-tweet-v4-api-relations` 的任务由 `x_api_discovery.py` 显式开启引用展开。采集器先保留带哈希的实际 HTTP 回执，再在独立的媒体步骤校验静态图片。主帖、回复原帖、引用帖和第二层来源各自生成译文和质检回执。译图由 `render_machine_official_relations.mjs` 复用原排版器生成。发布前重新核对来源、译文、目标账号和文件，发布后保留平台动态编号。

- 每个节点最多支持 8 张静态照片。原排版器仍按每组最多 4 张检查素材。最终按原顺序一次排版，校验图片字节、数量、宽高比、文字、字体和画布边界。超过限制会拦截整条，不截取前几张。
- 主帖可以同时回复和引用。被引用帖还可再引用一条原帖，整张图最多显示四个节点。额外详情沿用同轮请求缓存、请求上限与预算。循环、身份不符、缺失回执和超出层级的关系停止处理。
- 如果直接引用帖有完整静态图，第二层又是同一作者的单个动图，译图保留静态图和第二层正文，并明确标注未附动图。该规则要求动图标识、类型和作者均可从回执核实，不适用于主帖或直接引用的动图。
- 旧版来源与人工模板的上限不变。旧调用方未开启引用展开时不会额外查询第二层。

## 其他发布路径

| 阶段 | 代码 | 产物 |
| --- | --- | --- |
| 发现 | `services/hub/x_api_discovery.py`（官方 API 轮询） | 新帖写入候选 |
| 去重 | 同上：`known` 集合来自 `jobs` + `source_tombstones` + `publications` + capture queue | 已处理/已发布的帖子不再建任务 |
| 建任务 | `services/hub/pipelines.py`（`TweetPipeline`） | `tweet_process` job |
| 翻译 | `machine_service(...).process(job, self.model)` → `adapters/model.py`（按 phase 调模型） | 中文译文 + 模型收据 |
| 独立质检 | 模型独立 phase + `machine_tweets.py` 的 `machine_evidence` | `machine_checks_passed`、模型收据完整性 |
| 排版 | `adapters/compositor.py` → `node adapters/render_bridge.mjs`（`compositor/` 子模块） | PNG + 排版报告 |
| 人工审核 | `services/hub/tweet_reviews.py`（签名审核包，6 项检查） | `publication_reviews` 记录 |
| 发布 | `services/hub/publishing.py` + `adapters/bilibili.py` | 动态 ID / 链接 |
| 回写 | `publications` 表的 `external_id` | 任务结果里的链接 |

## 不同推文类型能读到什么

| 类型 | 官方 API 能拿到 | 排版时保留的上下文 |
| --- | --- | --- |
| 普通推文 | 全文、时间、作者、静态图 | 原文 + 译文 + 时间 |
| 回复 | 全文 + 被回复帖 ID/正文（`official_reply_parent`） | 原帖 + 主播回复两段，避免断章取义 |
| 引用 | 全文 + 被引用帖（`official_quoted_post`） | 两段并排或上下排 |
| 纯转推 | 无新增正文的第三方转推 | 按运营规则排除在自动发布范围外 |

关系能力由 `machine_tweets_api.py` 的 `SCOPE` / `REFERENCE_SCOPE` 控制；v4 关系策略（`machine-tweet-v4-api-relations`）才包含引用与"回复+引用"。

## 费用与预算

- 所有 X 调用受 `budgets.x` 约束（日/月金额与次数、单次上限）；
- 只有 `paid_authorized=true` 才允许产生费用；
- 每次调用写 `x_cost_ledger`，超额直接拒绝，不会"先花后补"。

## 来源或媒体无法核实时

- 官方 API 收据缺失/过期 → `source_check` 拒绝，任务停下；
- 图片下载失败或尺寸不符 → 排版不启动，保留失败记录；
- 模型输出未通过质检 → 不进入审核队列；
- 发布结果未知 → `PublishUnknown`，只允许查询核对，**不重发**（`publications` 的幂等键 + 状态机）。

## 排版器 vs B 站适配器

| 组件 | 负责 | 不负责 |
| --- | --- | --- |
| `compositor/`（Node） | 读取结构化输入，渲染中文译图 PNG，产出布局报告与哈希 | 不登录、不发布、不翻译 |
| `adapters/bilibili.py` + `publishing.py` | 人工审核证据校验、账号校验、幂等提交、动态/视频发布、结果核对 | 不做图像渲染 |

## 运行入口

```bash
cp config/hub.example.toml config/hub.toml
cp .env.example .env
docker compose build
docker compose run --rm api python -m services.hub.cli init
docker compose run --rm api python -m services.hub.cli worker --queue tweet --once
```

公开版默认 `DRY_RUN=true`、`x_api_enabled=false`、`auto_publish=false`；真实采集需要 X API 凭据，真实发布还需要 `authorized_bilibili_accounts` 与人工审核包。

## 离线示例与预期结果

```bash
docker compose run --rm api python -m pytest \
  tests/test_tweet.py tests/test_manual_openai.py tests/test_qa_benchmark.py -q
```

预期：全部通过（合成帖子、假模型、假平台，不发真实请求）。

## 常见故障与恢复

| 现象 | 含义 | 处理 |
| --- | --- | --- |
| `X_API_BUDGET_EXCEEDED` | 超出预算 | 调整 `budgets.x` 或等下一个周期；不要绕过预算 |
| `SOURCE_RECEIPT_...` | 来源收据缺失/过期 | 重新采集该帖；不要用缓存冒充新证据 |
| 排版失败 | 输入缺字段或字体缺失 | 检查 `compositor/` 的 `npm run doctor` 与字体安装 |
| `PUBLISH_REVIEW_EVIDENCE_REQUIRED` | 没有人工审核或证据不匹配 | 重新走审核，不要改库跳过 |
| 发布停在 `unknown` | B 站结果未知 | 只查询核对；确认未发出才允许重新提交 |
| 中文显示成方块 | 容器缺中文字体 | 安装 `fonts-noto-cjk` 后重建镜像 |


## 发布失败、孤儿草稿与补发

见 [推文发布运维](tweet-publish-ops.md)：上传失败如何快速失败、如何识别与清理孤儿草稿、如何在 owner 授权下安全补发。
