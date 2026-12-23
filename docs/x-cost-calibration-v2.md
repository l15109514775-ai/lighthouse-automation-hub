# X 计费账本离线校准

## 适用范围

`scripts/ops/calibrate_x_utc_cost_v2.py` 是迁移 017 之后的独立维护入口。日常轮询和计费规则不变。它不发 HTTP 请求，不需要平台凭据，不改预算，不重置 X 调用、用量或来源回执，不切换容器，也不触发发帖。估算金额不能用作发票。

保留 `scripts/ops/calibrate_x_utc_cost_v1.py` 和 `scripts/ops/deploy_tweet_capture_cost_v1.py` 仅供查阅旧部署。后者内嵌旧校准入口并依赖旧容器组合。不要把两者当作升级路径。旧计划总量超过 20,000 条、256 MiB 或序列化计划超过 10,000,000 字节时会受旧限制阻挡。达到上述规模不代表日常计费自动停止。若修改 017 迁移、`x_cost_ledger.py`、`budget.py` 或 `adapters/http.py`，必须重新校准或恢复匹配的完整版本。

## 只读预检与演练

先在目标镜像中以应用用户执行。代码目录必须是与实际运行一致的有效版本，包括所有挂载的补丁。示例假设将独立脚本以只读方式挂载到 `/tools`，将一致性测试副本挂载到 `/isolated/hub`。不要把活跃 WAL 数据库文件单独复制出来。用 SQLite 的备份 API 生成副本并验证完整性。副本应包含原媒体目录对应结构，以便核对留存回执。只挂数据库可以验证历史归属，但无法证明所有原文件还在。

```sh
export PYTHONPATH=/opt/lighthouse-hub
TOOL=/tools/calibrate_x_utc_cost_v2.py
ROOT=/isolated/hub
python -B "$TOOL" --root "$ROOT" --preflight
python -B "$TOOL" --root "$ROOT" --output /isolated/private/plan.json
```

预检仅检查当前指纹、X 累计调用、近七天调用和旧版剩余行数，无媒体访问。计划使用 SQLite 只读快照，要求已有 `data/hub.sqlite3`。输出目录应仅限应用用户，计划文件以 0600 独占创建，不覆盖已有文件。应用之前保存输出中的 `plan_sha256`，这是规范 JSON 的摘要，并非含末尾换行的文件哈希。

逐项核实 `source_files` 与发布清单、`snapshot.history.rows`、`checked_files`、`checked_bytes`、`unavailable_files`、`retained_verified`、`new_observations` 和 `periods`。数据库有记录而媒体已归档时，如果已有正式核验事件，则保留既有核算；未被验证的调用保持毛额。可见但读错、内容改变或不安全路径会终止校准。不要将缺少原文件写成已回读验证。

## 受控应用

日常巡检不使用 `--apply`。只有确实升级受保护文件，且在副本上演练通过后，才在无在途 X 请求的窗口使用。先暂停接收新的 X 调用，确认没有并发写入，保留旧代码及数据库一致性快照。生产计划要在目标数据根和目标代码上重新生成，并重新核对摘要。

```sh
python -B "$TOOL" --root "$ROOT" --apply \
  --plan /isolated/private/plan.json --plan-sha256 "$PLAN_SHA256"
python -B "$TOOL" --root "$ROOT" --preflight
```

应用限定 POSIX UID 10001。计划限一小时，跨 UTC 日界或上海日界需重做。每次 256 行游标批读，按完整 UTC 日聚合，上海日/月独立筛选。保留 5 MiB 单个回执限制和原验证逻辑。计划仅存聚合信息及摘要，内存主要随最繁忙 UTC 日的投影和单份回执增长。校准仍须扫描历史，避免高峰期执行。此工具也未改变日常请求在写事务里计算费用的既有路径。

应用在进入写事务前重新生成计划，仅将新增观察暂存在私有临时文件。进入写事务后再次比对 X 调用、资源用量、来源回执、校准控制、事件与观察摘要，拒绝未经允许的表写入。出现漂移立即中止并回滚，按原因重新预检。校准写入与审计记录同事务提交，成功结果应满足 `history_before == history_after`。同一有效计划重放仅返回 `already_applied`，不会追加第二份记录。若结果未知，先按计划编号只读查询 `x_cost_calibrations`、`x_cost_control` 和 `x_cost_events`，不要直接重放。

切换后要求预检 `calibration_ready=true`，核对日/月估算和新一轮自然轮询。回退时冻结新的 X 请求，恢复受保护文件的旧组合，用新的 v2 计划将当前保留的账本绑定至旧组合，再核对摘要和预算。不要直接覆盖生产数据库，不要清空历史、手工改指纹或给旧事件补造证据。若旧组合无法解释当前账本，保留现场待人工核对。

## 本地回归

```sh
python -B -m pytest -q tests/test_calibrate_x_utc_cost_v2.py tests/test_x_cost_ledger.py tests/test_x_budget_http.py
```

用合成 SQLite 数据、模拟回执和真实摘要校验覆盖容量边界、跨日归属、缺失与篡改、并发漂移、越权写入回滚、重复应用及只读预检。没有真实网络或真实账单验证。