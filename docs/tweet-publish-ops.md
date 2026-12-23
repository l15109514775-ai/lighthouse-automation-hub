# 推文发布运维：上传失败、孤儿草稿与补发

本文说明推文自动发布在"图片上传失败"时的行为、如何识别孤儿草稿，以及三条运维工具的用法。所有示例使用占位 ID，真实账号与帖子不在仓库里。

## 发现与翻译故障

按原帖 ID 检查当前策略下的解析、素材、翻译、排版、发送和回执。只读监控纳入最近 24 小时的带来源版本后缀的解析及媒体异常。相同策略、相同来源的下游处理任务接管后，保留旧失败历史，避免重复告警。过期快照或没有告警不能证明已发布。

| 现象 | 核对方法 |
| --- | --- |
| `X_MEDIA_KEYS_INVALID` | 检查每个节点的标识格式、唯一性和数量。超过 8 张时保留完整源数据。 |
| `X_NESTED_REFERENCE_UNSUPPORTED` | 核对每条边和详情回执。只支持从被引用原帖再向下引用一次。 |
| `API_SERVER_ERROR` | 按任务 ID 查 `tweet_model_outage`、模型请求账本和回执，区分 translation 与 quality。机器翻译或校对遇到 5xx 时，默认四次尝试的等待间隔为 60、540、3600 秒，剩余时效较短时缩短等待。次数、授权期限和独立校对要求不变。 |
| 已有动态编号或发送结果未知 | 先对账，禁止将翻译重试用于发布。转发按钮可用只说明当时能打开转发窗口，不能证明所有用户均可见。 |

补发需分别核对编辑历史、撤销标记、原任务、发布账本和 B 站结果。过期内容必须有单独授权，限定来源、任务和失效时间。调整解析器不会自动补发历史积压。不要清零尝试次数或删除失败证据。

### 模型故障和发布前检查

只有明确可重试的模型服务端错误才使用上述间隔。已成功的步骤按原请求标识和回执复用。重试期间队列可接收新任务。重试不能赶在授权到期前执行时停止，记录失败。遇到网络结果未知、限流、凭据失效或已发送待核对，沿用各自的处理规则。

部署前后都要在推文容器中用只读数据库运行 `x_cost_ledger.assert_ready`，核对清单中的文件指纹。共享的 `adapters/http.py` 也在清单内。指纹漂移时先恢复匹配版本，禁止跳过校验或重置计费历史。检查下一轮 `x_discovery` 完成记录及游标，不能只看容器心跳。

### 姓名敬称和自称

在官方 API 回复链中，首次独立校对指出的原文片段必须包含「さん」，且能在当前节点的原文中找到，才使用敬称修订提示。提示要求保留自称的语气，同时避免重复祝福。仍使用每个节点原有的一次自动修订机会。独立校对只接收原文和候选译文，不提供修订提示、旧稿或前次校对意见。

原帖、回复和引用分别按节点保存回执。排查时先看父任务的 machine_quality_history 和 machine_model_resolution，再核对发送任务和平台回执。已有修订节点默认沿用其版本，历史校对未通过的记录不会自动重新发送。仅在人工运维已按原任务和失败节点准确登记、重新验证拒绝回执且没有未决请求后，才可对旧版修订进行定向恢复。仍须通过原有的独立校对、时效、素材和发布去重检查。

### 动图来源的有界译文修订

当画师的第二层动图配文在基础翻译和一次常规修订后仍被退回，系统保留两次失败证据，默认停止。只有仍在有效期内的任务级补发授权、明确指定的失败修订编号和通过验证的独立质检回执同时存在时，才允许使用单独的 V9 翻译版本。它补充动作描述的翻译提示，独立校对请求保持原有标准。该版本只有一个固定位置，不能继续生成下一次修订。其他节点沿用原有结果。操作授权、原帖内容和真实发布记录只保留在部署环境。

## 两个真实故障模式

1. **上传失败留下孤儿草稿**：浏览器先把译文说明输入 B 站动态编辑器，再上传译图；如果上传接口报错（例如大图或网络中断），正文已经留在编辑器里。任务失败重试后，草稿仍在；后续发布任务看到"不是本次帖子"的草稿，会按设计拒绝覆盖，报 `UNRELATED_DRAFT_REQUIRES_REVIEW`。
2. **超时掩盖真实错误**：协调端等待"草稿就绪"与浏览器等待"图片上传完成"都用 120 秒，但浏览器还要先导航、输入正文。协调端总是先超时，于是任务被记成可重试的 `WEB_DRAFT_PREPARATION_TIMEOUT`，精确错误被掩盖，还会多试几次。

## 现在的行为

- **上传前尺寸闸门**（`adapters/browser_publisher.mjs`）：译图超过 3 MB 或 4096px 时直接报 `IMAGE_TOO_LARGE_FOR_UPLOAD`，**不输入正文**，因此不会产生草稿。
- **上传失败快速失败**：页面出现"上传失败"后先点一次"重试"，仍失败立即写 `IMAGE_UPLOAD_NOT_COMPLETED`，不再等满 120 秒。
- **失败后清理自己的正文**：仅当编辑器文本**完全等于**本次 caption 且没有成功图片时，才清空自己的正文并写 `own-draft-cleared.json`；任何不匹配的草稿都不动。
- **渲染缩放**（`adapters/render_machine_official_relations.mjs`）：译图超限时用 sharp 等比缩到 ≤1600 宽 / ≤4096 高，报告写 `normalization` 并同步哈希。
- **owner 授权补发**：`config/owner-backfill-authorizations.json` 中逐条列出帖子 ID、`authorized_at`、`not_after` 与 `reference` 后，该帖子可以跨 2 小时窗口与 `OWNER_BACKLOG_CLEARED` 补发；默认规则不变。

## 三条运维工具

```bash
# 1) 健康检查：近 24 小时失败发布与不确定投稿（只读，异常退出码 1）
python scripts/ops/tweet_publish_health_v1.py --hours 24

# 2) 重排一条失败的发布子任务（默认 dry-run）
python scripts/ops/requeue_machine_tweet_publish_v1.py --list
python scripts/ops/requeue_machine_tweet_publish_v1.py --parent <tweet_process_job_id> --apply --reason "owner chat ..."

# 3) 清空一条孤儿草稿（默认 dry-run；哈希匹配且无图片才会清空）
node scripts/ops/clear_orphaned_bilibili_draft_v1.mjs \
  --expected-caption-sha256 <64位哈希> [--confirm-clear]
```

安全约束：

- 重排工具拒绝：已有投稿记录、子任务 attempts 耗尽、子任务处于 `publish_unknown`（结果未知）、未授权跨窗口或墓碑；
- 草稿工具只在文本哈希匹配且图片数为 0 时清空，前后截图，**永不点击发布**；
- 所有写操作都写 `audit`，保留原任务、attempts 与证据文件。

## 建议的处置顺序

1. `tweet_publish_health_v1.py` 确认失败清单（含 `source_url`、`caption_sha256`）；
2. 用哈希匹配的草稿工具清掉孤儿草稿；
3. 需要补发时，先确认该帖子在授权文件内（或仍在 2 小时窗口内），再 `requeue ... --apply`；
4. 观察下一次发布：`ready.json` 应在 60 秒内出现，结果为 `published_visible`；
5. 若译图过大，先让新渲染的缩放生效，旧任务需要重新渲染后再发布。


## 健康检查定时器

- 单元：`scripts/ops/lighthouse-tweet-publish-health.{service,timer}` 与 `…-alert.service`；
- 每 15 分钟运行一次只读检查，报告写入 `data/ops-maintenance/tweet-publish-health.json`；
- 非 0 退出触发 alert 单元（写 alert 文件 + `logger -p user.err`）；
- `OWNER_BACKLOG_CLEARED` 与已完成的父任务视为已解决，避免历史噪声。

## 渲染缩放重建工具

`scripts/ops/rescale_machine_tweet_render_v1.py` 用于"已渲染但超过 3 MB / 4096px"的旧任务：ffmpeg 缩放到字节预算内，新建 attempt 目录（原目录不动），重建 report 与 manifest，更新父任务与失败子任务的绑定，随后用 requeue 工具重排。默认 dry-run，`--apply` 需 `--reason`。
