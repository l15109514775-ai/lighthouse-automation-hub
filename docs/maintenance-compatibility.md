# 现役与历史运维入口

此表用于选择工具，不按版本号推定上线状态。每次维护优先读取当前容器角色、有效挂载和数据库状态再比对 release_inventory。历史账本、迁移凭据、幂等记录、已签发结果及仍承担回滚作用的文件全部保留。

| 工作 | 首选入口 | 保留的兼容边界 |
| --- | --- | --- |
| 版本核对 | scripts/ops/release_inventory.py | 逐角色比较预期发布清单，不把同名文件强行覆盖为同一版本 |
| 数据库核对 | scripts/ops/schema_inventory.py | 核实基础对象、关键触发器和版本记账差异。无权限执行迁移 |
| 主机配置检查 | scripts/ops/worker_config_freshness_v1.py | 只从主机受信目录运行，旧数据目录脚本不再执行 |
| X 成本校准 | scripts/ops/calibrate_x_utc_cost_v2.py | v1 和 deploy_tweet_capture_cost_v1.py 是历史约束及旧环境恢复参考，不在现役上直接使用 |
| 动态发布 | machine_tweets 与 supervised_web 的预约事务 | 共用 X 编辑链冲突检查。模型回执 V7、V8、V9、V10、V11 等均有历史语义，不能混用 |
| 录播 | replay_multipart_worker_runtime_v4 与 replay_parts_worker_runtime_v5 | 独立采集和投稿，同一视频锁。旧 V1–V3 资料可能仍被恢复和媒体验证调用 |
| 封面 | cover_normalizer_v4 | 保留旧入口和旧输出格式，仅共用相同的 JPEG 尺寸解析。没有变更封面比例和图像处理 |
| 云备份 | 现役 chain.py 独立计划，backup_headroom.py 只读预测 | 不重复安排备份，不能依据文件年龄删除增量链 |
| OA | oa_private_draft.py，数据库 067、068 | 无可核实回执时先查询同一编号，人工确认与平台授权不变 |
| Dot | observer_snapshot_v1、observer_mcp_v1 与 autocare | 展示故障不授予执行权限。只读预算预警不触发新增付费或重跑 |

## 历史脚本整理原则

跨文件重复主要集中在历史部署和验收工具。deploy_natural_replay_v3 系列、deploy_download_access_v8/v9 系列、qualify_replay_parts_retention 系列和历史归档验证器保留为对应发行环境的记录，不作为新变更模板。其入口往往绑定镜像版本、工作目录、样本数量和来源摘要。不得把它们指向现役主机直接执行。

未来新增版本检查统一使用只读清单和结构核验。迁移 SQL 验收、发布占位和实际外部动作必须分开。允许整理前应逐项核对动态导入、单元、Docker 挂载、测试、历史任务和回滚操作。没有完成上述核对的脚本不删除。