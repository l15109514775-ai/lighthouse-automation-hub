# 上海与东京工作台低频健康检查

## 上海轮询与清理

`scripts/ops/oa_health.py` 只计算当前观察结果。它不调用 CloudBase、模型或 QQ，不接触密钥、登录会话、业务数据库、任务目录和配置文件，不发送告警或执行修复。脚本写出一行 JSON，适用于 Python 3.10 及以上。仅安装脚本不会注册定时任务或把数据送到 Dot。

## 在上海主机检查

```sh
python3 -I -B scripts/ops/oa_health.py --journal
```

固定读取 `subtitle-poller.service` 最近 48 小时内最多 300 条相关本机日志，超时 8 秒。需要现有的 journal 读取权限。另读 QQ 插件最近一次清理结果 `/opt/subtitlebot/data/subtitle_cleanup_last_result.json`。没有结果时，清理通道显示证据不足。某一来源不可读时，另一来源仍能报告已确认的故障。

插件在容器的 `/AstrBot/data` 内原子替换这一份结果，文件只含 Unix 秒、事件名和两阶段状态。若宿主挂载位置不同，本机命令可通过 `--cleanup-result /绝对路径/文件名` 指定实际标志文件。只接受 POSIX、root 所有、单链接普通文件，模式为 0400 或 0600，大小不超过 4 KiB。所有上级目录须为 root 所有且不可被组或其他用户写入。拒绝符号链接、重复字段、额外字段、时间戳冲突、未来事件及与文件修改时间相差超过 60 秒的事件。不要向该选项传入归档或离线副本。

现场读取以本次检查时间作为 `sampled_at`，执行时间取原始 `at`。重复读取不会推进 `last_observed_at`。若超过下一次计划时间和 15 分钟宽限期仍无新结果，清理通道转为 `unverified`。结果文件只覆盖最近一轮。分析连续失败时需合并不同窗口的原始记录或保留的脱敏错误摘要。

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
- `records` 中每条须有 `at` 和 `event`。支持 `cycle`、`cycle_failed`、带整数 `code` 的 `fetch_done`、`cleanup_succeeded`、`cleanup_failed` 和 `cleanup_incomplete`。轮询成功不证明字幕交付、队列清空或模型可用。额度已满或审批停用属于业务条件，不等同于采集器故障。
- 兼容上海原有 JSON 摘要的 `matches["Subtitle retention cleanup incomplete"]` 和 `subtitle_cleanup_last_error.json` 数组字段。前者为 Docker 截断时间，未标时区时按 UTC 解析。后者只取文件时间，既不打开文件，也不展示错误原文。普通 cleanup 行数和旧错误消失均不作为成功证明。
- 清理成功需要 30 天保留 RPC 返回合法计数、本轮每个发出删除请求的任务均收到同一 `job_id` 的核空回执，随后在期限内收到仅含 `idle=true` 的对象 RPC 响应。无待处理对象时允许直接收到该响应。此信号只证明本轮检查完成，无法证明全库无锁定记录。合并旧失败记录时，`last_failure_at` 保留原时间，后续明确成功才计为恢复。
- `checks.cleanup.last_pass` 仅显示本轮执行时间、保留 RPC 状态 `retention` 和对象阶段状态 `objects`。例外退出记为 `cleanup_failed`，沿用旧错误标志和告警。达到时限、100 批耗尽、缺少同任务回执、受保护延期或阻塞分别记为 `deadline`、`batch_limit`、`unconfirmed`、`deferred` 或 `blocked`。它们都属于 `cleanup_incomplete`，显示 `unverified`，不增加失败次数，也不证明恢复。禁用、无组长授权或任务取消时不产生新结果。
- 本版使用上海现役四小时轮询节奏，每日北京时间 00、04、08、12、16、20 时的第 10 秒。清理在每日 00、12 时的第 60 秒。按计划窗口去重，同一窗口多条失败或重复输入算一次。相邻两个以上失败窗口才算连续失败。若实际部署时间表不同，需要一起复核判据，本工具不改时间表。
- 样本有效期与业务周期分开。即使轮询每 4 小时执行一次，监控采样仍需在查询时重新读取本机证据。超过 15 分钟的采样显示 `sample_stale`，不能用它证明健康或发出新的业务故障。新采样可确认上次观察后的正常休眠 `sleeping`。下次执行有 15 分钟宽限 `due`。字幕轮询到期仍没新记录显示 `overdue`，需区分进程停止、日志缺失和长任务占用。
- `checks.subtitle` 和 `checks.cleanup` 分开判断。`last_observed_at` 是上次正向信号，`last_failure_at` 是最近失败信号，`next_expected_at` 是该信号后的首次到期时刻，允许其位于过去。时间统一输出 Unix 秒。时间矛盾、日志无法读取或未知格式不会返回全绿结果。

| 返回码 | status | 处置 |
| --- | --- | --- |
| 0 | ok | 两个通道均有足够的当前证据 |
| 1 | attention | failures 含当前故障通道，仍需检查 incomplete |
| 2 | unknown | 无已确认的当前故障，但缺少证据、样本过期或采集失败 |

## Dot 只读交接

仓库内的东京采集器支持一个可选的本机交接文件 `/var/lib/lighthouse-oa-health/shanghai.json`。文件内容为上述上海程序输出的单份 `oa-health-v1` JSON。安装读取端不会启用传输。只有在单独授权并安装下述事件投递组件后，上海才会自动投递摘要。MCP 不接受用户传入的路径、命令和目的地址。

1. 上海侧保留原始采集时间、通道结果和各自的观察时间。文件结构包含 `version`、`as_of`、`read_only` 和 `checks.subtitle`、`checks.cleanup`。每个通道传入 `state`、`period_seconds`、`sampled_at`、`last_observed_at`、`last_failure_at` 与 `failed_slots`。采集器只提取这份白名单中的固定枚举、有限数字和空值，不接受原始错误、任务内容和凭据作为输出。可重算的结论以查询时的时间为准。
2. 若已有获准的受信交接链路，可由独立运维程序在东京专用目录原子替换该文件。目录建议 root 管理，模式 0750，所有祖先均须归 root 所有且不可被组或其他用户写入。文件须为 root 所有的单链接普通文件，模式 0400、0440、0600 或 0640，上限 16 KiB。采集账号只需读取受控副本。MCP 进程仅访问原有脱敏快照，不能访问交接文件。没有传输授权时保持未接入，不能开放公网接口或给业务容器新增挂载权限。
3. `get_system_status` 与 `list_failures` 均返回 `oa_health`。无文件时旧快照字段保持不变，查询结果为 `availability=not_integrated`、`status=unknown`。权限或格式异常为 `unavailable`。整体样本超过 900 秒为 `stale`，通道独立过期则显示 `sample_stale`。这些状态不触发 OA 业务失败或自动恢复。原有主快照超过 120 秒时继续按总快照规则拒绝返回过时明细。主机 `health.status=ready` 不能替代 OA 的独立证据。
4. 线上真实的采集频率以已有运维计划为准。只读投影按通道生成最多一条 `scope=oa_health` 的观察项。去重键为 `oa_health:subtitle` 或 `oa_health:cleanup`，同一持续问题在多次查询中使用同一键；跨次通知与落盘去重需由既有订阅方另行处理，MCP 不写告警账本。样本变旧或信号缺失不能用来关闭故障，恢复应由后续成功证据确认。
5. `overdue` 在 Dot 只表示应检查，投影的 `current_failure=false`。长任务占用、采集延迟或日志丢失都可能导致逾期。只报告上海字幕轮询与清理证据，无法据此判断东京投稿、草稿、处理中的音频、单次对象删除或业务交付结果。不得自动重跑、重发或删除。回退接入时先撤销独立交接，再切回旧采集器和读取端，不修改任务与发布记录。

## 上海已有插件的受控移植

1. 先核对现役 `subtitle_notify/main.py`、`cleanup_worker.py` 和本机检查脚本的文件哈希、目录权限、挂载和服务身份。将这三个代码文件的原版留在受保护备份目录。宿主路径、服务身份或 RPC 响应契约不匹配时先复核差异。
2. 在现役副本上移植 `CleanupProgress`、`validate` 和 `cleanup_pass`，保留原有服务地址。主模块增加导入和 `cleanup_tick`，只替换 `run` 原清理分支。逐项对比 AST，确认其余调度、授权、通知、回执、时间预算和网络请求未变。公开源码里的示例地址不能覆盖宿主配置。用模拟数据验证候选文件，禁止手动调用清理 RPC 做探测。
3. 在已获准的空闲维护窗口，确认无发送中的回执或活动任务并完成备份后，先更新只读检查脚本，再将插件两文件成对切换。核对加载和哈希。加载异常时恢复原版代码并复核服务，保留业务账本和回执。不要因健康状态未知而重发通知或补跑清理。
4. 等待北京时间 00:01 和 12:01 的自然执行，分别用 `--journal` 核对 `last_pass`、`last_observed_at` 与计划时间，保留两份脱敏快照。此改动不新增定时器或跨机传输。

隔离复测命令为 `python -B -m pytest -q tests/test_oa_health.py tests/test_oa_cleanup_result.py tests/test_oa_monitor_observer.py` 和 `python -B -m unittest discover -s subtitle-platform/tests/notifications`。这些测试不访问真实 journal 或生产文件。

## 东京草稿、动态与复核

东京主机的 root 采集器只读 `data/oa-drafts/health-<lane>.json`，固定读取 `draft`、`dynamic`、`review` 三个文件，不遍历任务目录。逐级禁止符号链接，目录须由 root 或 UID 10001 所有且组和其他用户不可写。文件须由 root 或 UID 10001 所有，模式 0400 或 0600，单链接普通文件，最大 2 KiB。轮换时身份或内容变化会使本次样本无效。MCP 只读取原有脱敏快照。

文件须为无重复键的单个 JSON 对象，只允许 `version=1`、与文件名一致的 `lane`、`state`、`code`、`started_at`、`finished_at` 和 `last_success_at`。时间使用 Unix 整数秒。运行中结束时间为空，成功时最近成功等于结束时间，其余状态的最近成功可为空或取此前成功时间。运行中和成功用 `NONE`，授权失败用 `AUTH`，其他异常码限 `INTENT`、`TRANSPORT`、`INTERNAL`、`RECEIPT`、`LOCK`。

`get_system_status` 与 `list_failures` 返回独立的 `oa_tokyo.checks`。各通道按北京时间每日 00、04、08、12、16、20 时整计划轮询。`next_expected_at` 给出查询后的下一个整点计划，锁占用和在途任务可能推迟启动。`last_success_at` 只说明该通道最近一次轮询正常结束，不能证明某份草稿保存、动态发布、审核通过或历史任务恢复。

| 通道状态 | 只读判断 |
| --- | --- |
| `succeeded` | 本轮处理正常结束，三条通道均有本轮成功时汇总才为 `ok` |
| `failed`、`auth_failed` | 当前处理或授权异常，`current_failure=true` |
| `unresolved` | 操作或回执待核实，汇总提示关注，业务结果仍不确定 |
| `running`、`overdue` | 草稿运行超过 90 分钟、动态或复核运行超过 15 分钟时提示观察，不判定业务失败 |
| `stale`、`unknown` | 已结束记录早于本轮整点或运行记录已满 4 小时为过期。缺失、无权限、格式错误或时间矛盾为未知。均不生成新故障或确认恢复 |

异常、待核实和超时观察项以 `scope=oa_tokyo`、`dedup_key=oa_tokyo:<lane>` 独立列出。既有订阅方可按键去重。缺少东京证据不影响上海通道、任务和备份。只核对授权、进程和原任务回执，禁止据此重跑或重投。离线复测可运行 `python -B -m pytest -q tests/test_oa_tokyo_observer.py`，完整目录和权限检查需要 Linux。

## 可选的单向状态投递

只部署在有明确授权的两台服务器上。[投递程序](../scripts/ops/oa_event_handoff.py) 和 [systemd 单元](../scripts/ops/oa-handoff/) 不包含任何站点地址、可直接登录的身份或私钥。接入不要求修改 QQ 插件、字幕轮询周期、业务数据库、MCP 工具权限或防火墙入站端口。

1. 先保存读取端版本与关键文件。东京保留当前运维登录，在独立的锁定系统身份 `oa-summary` 上使用此程序作专用登录 shell。将程序装到 `/usr/local/lib/lighthouse-oa-handoff/gate`，root 拥有且不可由接收身份写入。家目录和公钥配置目录同样由 root 管理。仅绑定上海新建的专用公钥，使用 [OpenSSH 单密钥限制](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT) 限定上海源地址、禁止交互终端和转发、强制执行固定操作 `deliver-oa-health-v1`。不要给此身份 sudo、通用命令解释器、其他登录方式或数据库权限。
2. 东京的 `lighthouse-oa-ingest.socket` 只监听本机 Unix 套接字，配套 `lighthouse-oa-ingest@.service` 会检查对端 UID 和完整数据结构。准备 root 所有、模式 0750 的 `/var/lib/lighthouse-oa-health`。受限验证服务在独立网络命名空间内，只能更新目录中的固定摘要，文件模式 0600。业务程序和网关都没有写入权。
3. 上海保留已有摘要工具，投递脚本路径为 `/usr/local/lib/lighthouse-oa-send/delivery.py`。专用的 `/etc/lighthouse-oa-send` 由 root 拥有，模式 0700。目标 IPv4、经原运维通道核对的公开主机指纹对应条目、现场生成的专用客户端密钥分别由 `target`、`known_hosts`、`sender` 提供。只把公钥传给目标主机。客户端使用[严格主机密钥验证](https://man.openbsd.org/ssh_config.5#StrictHostKeyChecking)，不使用登录代理、交互密码或其他身份。
4. 上海配置 `lighthouse-oa-send.conf` 的 tmpfiles 锁。先用已有的真实状态执行一次只读交接，核对成功回执与源事件时间，再启用 `lighthouse-oa-journal-evidence.service` 以及 `lighthouse-oa-cleanup-evidence.path` 与配套 service。前者等待本机字幕程序日志中的周期、抓取结束或失败，后者使用 [PathChanged](https://www.freedesktop.org/software/systemd/man/latest/systemd.path.html) 观察清理结果文件。没有新轮询任务，不发送日志原文。每次只发送固定枚举、时间和失败窗口数，最大 2048 字节。单次投递失败写固定错误码，不主动补发业务或无限重试。期间发生的丢失事件未必能从后续摘要中重建。
5. 交接完成后只读查询 `get_system_status` 和 `list_failures`。样本到 900 秒为止可作为当前采样，之后 `availability=stale`。独立的 `oa_health.history` 在有合法历史内容时保留各通道上次成功、失败、计划时间和最近清理阶段。历史时刻不可当成当前健康或恢复。业务周期以服务器自己的时钟为准。没有清理新证据时不得用字幕成功证明清理成功。

### 取消接入

先停用上海日志观察和清理文件观察，等待在途投递结束。再停用东京本机接收 socket，按授权撤销该专用公钥。不要撤销原运维或素材中转身份。保留证据文件，待用户决定保留期。退回展示模块先还原采集器，确认旧字段已经在下一份快照正常出现，再还原独立 MCP、隧道和运维网关的单文件挂载。不为测试手动运行清理。

## 只通知的运维事件

已有的维护进程从本机快照读取两地信号，按通道与故障码在原有账本去重。上海需要有独立授权的摘要交接。在上海本机运行检查脚本不会自动把查询结果同步到东京。东京的三条通道按各自的业务时段判断。争用视频和浏览器资源期间可能还没有新信号，此时应查持锁任务，不能把缺证据当作宕机。

- OA 告警限定为 `system` 队列的 `notify_only`。身份异常、回执未决、超时观察与一般失败有各自的原因，不向用户开放重跑、重启、发布或删除入口。
- 推送依赖用户已有且未过期的相关事件订阅。没有订阅时仍可查询状态。不要通过发送虚假生产告警验证连接。
- 相同错误持续出现时沿用原故障编号。消失、缺样本、样本过期及旧成功信号都不是恢复证据。后续成功的原始时间必须晚于最近一次记录故障的快照，再通过两份新快照核对。通道恢复只代表新一轮正常完成，旧回执需另行核对。
- 升级先让事件网关加载新故障码清单，检查版本一致后再更新维护程序。回退时先恢复生产告警的一侧，仍有待投事件时保留新网关。复测可用 `python -B -m pytest -q tests/test_oa_maintenance_alerts.py`。
