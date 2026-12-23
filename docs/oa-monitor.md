# 上海工作台低频健康检查

`scripts/ops/oa_health.py` 只计算当前观察结果。它不调用 CloudBase、模型或 QQ，不接触密钥、登录会话、业务数据库、任务目录和配置文件，不发送告警或执行修复。脚本写出一行 JSON，适用于 Python 3.10 及以上。仅安装脚本不会注册定时任务或把数据送到 Dot。

## 在上海主机检查

```sh
python3 -I -B scripts/ops/oa_health.py --journal
```

固定读取 `subtitle-poller.service` 最近 48 小时内最多 300 条相关本机日志，超时 8 秒。需要现有的 journal 读取权限。不会以缺少权限为由申请额外权限。只看字幕轮询、拉取返回码和失败事件。没有清理结果时，清理通道明确显示证据不足，整个摘要不显示为全部正常。

已有只读采集器可将自己的脱敏结果通过标准输入传入。每行一份带采集时间的 JSON，可以分两行传入上海的字幕轮询摘要和清理错误摘要。没有默认文件路径。禁止把完整日志、业务表、配置、登录资料或原始响应当成采集输入。以下是标准化事件示例，时间为固定演示值，过期后运行会显示样本已过期。

```sh
python3 -I -B scripts/ops/oa_health.py --stdin <<'EOF'
{"clock":"2026-12-24T02:33:18+08:00","cycles":[1798041610],"events":{"cycle":1},"service":"ActiveState=active"}
{"clock":"2026-12-24T02:36:00+08:00","records":[{"at":"2026-12-24T00:01:13+08:00","event":"cleanup_failed"}]}
EOF
```

两种模式可合用，例如只由已有采集器传入清理证明，字幕从本机 journal 取得。每个输入源上限 2 MiB、2,048 行。解析失败时只给稳定错误码，不返回原文。

## 数据和判断

- `clock` 是原始采集时间。支持 Unix 秒和带时区的 ISO 时间。省略时区时采用北京时间。不得把旧文件的读取时间当采集时间。
- `cycles` 为已观察到的轮询时间数组。只有失败总数、没有失败时间的旧样本不能认定连续失败或已经恢复。也支持 `journal` 数组，包含 `MESSAGE` 和 `__REALTIME_TIMESTAMP` 微秒字段，事件时间取日志系统时钟。
- `records` 中每条须有 `at` 和 `event`。支持 `cycle`、`cycle_failed`、带整数 `code` 的 `fetch_done`、`cleanup_succeeded` 和 `cleanup_failed`。轮询成功不证明字幕交付、队列清空或模型可用。额度已满或审批停用属于业务条件，不等同于采集器故障。
- 兼容上海原有 JSON 摘要的 `matches["Subtitle retention cleanup incomplete"]` 和 `subtitle_cleanup_last_error.json` 数组字段。前者为 Docker 截断时间，未标时区时按 UTC 解析。后者只取文件时间，既不打开文件，也不展示错误原文。普通 cleanup 行数和旧错误消失均不作为成功证明。
- 清理成功必须由原有程序在确认本次操作完成之后额外给出 `cleanup_succeeded`。不接受“本轮没看到新错误”作为恢复证据。旧失败记录保留在 `last_failure_at`，收到后续成功时不计为当前故障。
- 本版使用上海现役四小时轮询节奏，每日北京时间 00、04、08、12、16、20 时的第 10 秒。清理在每日 00、12 时的第 60 秒。按计划窗口去重，同一窗口多条失败或重复输入算一次。相邻两个以上失败窗口才算连续失败。若实际部署时间表不同，需要一起复核判据，本工具不改时间表。
- 样本有效期与业务周期分开。即使轮询每 4 小时执行一次，监控采样仍需在查询时重新读取本机证据。超过 15 分钟的采样显示 `sample_stale`，不能用它证明健康或发出新的业务故障。新采样可确认上次观察后的正常休眠 `sleeping`。下次执行有 15 分钟宽限 `due`。字幕轮询到期仍没新记录显示 `overdue`，需区分进程停止、日志缺失和长任务占用。
- `checks.subtitle` 和 `checks.cleanup` 分开判断。`last_observed_at` 是上次正向信号，`last_failure_at` 是最近失败信号，`next_expected_at` 是该信号后的首次到期时刻，允许其位于过去。时间统一输出 Unix 秒。时间矛盾、日志无法读取或未知格式不会返回全绿结果。

| 返回码 | status | 处置 |
| --- | --- | --- |
| 0 | ok | 两个通道均有足够的当前证据 |
| 1 | attention | failures 含当前故障通道，仍需检查 incomplete |
| 2 | unknown | 无已确认的当前故障，但缺少证据、样本过期或采集失败 |

## Dot 只读交接

仓库内的东京采集器支持一个可选的本机交接文件 `/var/lib/lighthouse-oa-health/shanghai.json`。文件内容为上述上海程序输出的单份 `oa-health-v1` JSON。此变更未启用定时器、传输或新的工具；也没有通过 MCP 传入路径或命令的入口。线上是否实际接通以文件和实测快照为准。

1. 上海侧保留原始采集时间、通道结果和各自的观察时间。文件结构包含 `version`、`as_of`、`read_only` 和 `checks.subtitle`、`checks.cleanup`。每个通道传入 `state`、`period_seconds`、`sampled_at`、`last_observed_at`、`last_failure_at` 与 `failed_slots`。采集器只提取这份白名单中的固定枚举、有限数字和空值，不接受原始错误、任务内容和凭据作为输出。可重算的结论以查询时的时间为准。
2. 若已有获准的受信交接链路，可由独立运维程序在东京专用目录原子替换该文件。目录建议 root 管理，模式 0750，所有祖先均须归 root 所有且不可被组或其他用户写入。文件须为 root 所有的单链接普通文件，模式 0400、0440、0600 或 0640，上限 16 KiB。采集账号只需读取受控副本。MCP 进程仅访问原有脱敏快照，不能访问交接文件。没有传输授权时保持未接入，不能开放公网接口或给业务容器新增挂载权限。
3. `get_system_status` 与 `list_failures` 均返回 `oa_health`。无文件时旧快照字段保持不变，查询结果为 `availability=not_integrated`、`status=unknown`。权限或格式异常为 `unavailable`。整体样本超过 900 秒为 `stale`，通道独立过期则显示 `sample_stale`。这些状态不触发 OA 业务失败或自动恢复。原有主快照超过 120 秒时继续按总快照规则拒绝返回过时明细。主机 `health.status=ready` 不能替代 OA 的独立证据。
4. 线上真实的采集频率以已有运维计划为准。只读投影按通道生成最多一条 `scope=oa_health` 的观察项。去重键为 `oa_health:subtitle` 或 `oa_health:cleanup`，同一持续问题在多次查询中使用同一键；跨次通知与落盘去重需由既有订阅方另行处理，MCP 不写告警账本。样本变旧或信号缺失不能用来关闭故障，恢复应由后续成功证据确认。
5. `overdue` 在 Dot 只表示应检查，投影的 `current_failure=false`。长任务占用、采集延迟或日志丢失都可能导致逾期。只报告上海字幕轮询与清理证据，无法据此判断东京投稿、草稿、处理中的音频、单次对象删除或业务交付结果。不得自动重跑、重发或删除。回退接入时先撤销独立交接，再切回旧采集器和读取端，不修改任务与发布记录。

隔离复测命令为 `python -B -m pytest -q tests/test_oa_health.py tests/test_oa_monitor_observer.py`。这些测试不访问真实 journal 或生产文件。
