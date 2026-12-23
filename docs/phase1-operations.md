# 第一阶段运维变更

## 部署顺序

先核对业务容器和运行镜像，备份只读监控代码及原单元，记录定时器文件摘要。不要将整个仓库覆盖到运行目录。生产私有角色和公开模板可能不同。

### 工作进程配置检查

将 `scripts/ops/worker_config_freshness_v1.py` 作为 root 管理的常规文件安装到 `/usr/local/lib/lighthouse-worker-config/`。该路径及上级目录必须由 root 管理且组及其他用户不可写。使用固定解释器、隔离模式和绝对 Docker CLI 路径，只取单项配置路径、绑定及启动状态。Docker 检查仍有宿主级权限需求，不把 Docker 套接字授予业务账号。

先运行以下探针，核对目标数量、角色和实际配置映射。不同拓扑需要在受信任源文件中明确维护目标，当前检查推文、调度、录播采集和投稿四个角色。

```sh
/usr/bin/python3 -I -B /usr/local/lib/lighthouse-worker-config/worker_config_freshness_v1.py --probe
```

验证通过后替换同名 service，执行 systemd daemon-reload，保留原有 timer。报告的新位置为 `/var/lib/lighthouse-worker-config/worker-config-freshness.json`，异常文件同目录。旧数据目录里的报告属于历史快照。不要通过软链接把高权限输出写回业务目录。观察连续两个自然周期。

### X 校准

使用 [独立 v2 工具](x-cost-calibration-v2.md)。实际维护脚本可放在 `/usr/local/lib/lighthouse-x-calibration/calibrate_x_utc_cost_v2.py`。在与现役四文件指纹一致的应用环境中加载，宿主 checkout 不能代替容器内的有效源码。预检无需外部请求。需要演练时使用 SQLite 在线备份生成临时一致副本，验证后在禁用网络、非特权环境挂载副本和只读素材。禁止复制单个活跃 WAL 主文件充当备份。

对比上海日、月和 UTC 日三组估算，应用相同计划两次，确认第二次没有新增记录。生产校准须单独评审维护窗口和版本切换。现役账本指纹一致时，无须执行生产校准。原校准代码和旧部署脚本不作为新的操作入口。

### 备份预算

将 [只读预警程序](backup-headroom.md) 安装到 `/usr/local/lib/lighthouse-backup-headroom/backup_headroom.py`，由同名单元以应用用户运行。将 `lighthouse-worker-config-freshness-headroom.conf` 放入配置检查单元的 .service.d 目录。使用 Wants 弱关联，监控异常不阻止配置检查或备份。没有新增计时器。不要挂到备份任务的启动前置条件中。

先在本地账本检查剩余次数、预检量和天数，再核对 /var/lib/lighthouse-backup-headroom/headroom.json。Dot 的 get_system_status 返回 backup.headroom，list_failures 可查询 backup_budget 范围的预警。它不授予充值、扩预算或重跑权限。查询使用现有快照，未创建新订阅。超过 15 分钟的预算样本不作为健康依据。任务在途时不推算二次占用。

## 回退

1. 固定各文件切换前和切换后哈希，发现漂移先停止。先恢复对应快照模块和 MCP 读取模块，仅重载采集守护程序和实际读这些模块的监控进程。复查服务健康、投递状态及其他容器 ID。
2. 需要停用预警时，在确认文件哈希后仅撤回上述 Wants 配置，重新加载单元，保留已写出的状态和日志。云备份计划、对象、请求账本及预算不变。
3. X 工具为离线维护入口。未改过生产账本时停用该工具即可，无须回写数据库。不能把演练副本还原到生产。
4. 配置检查如遇 systemd 沙箱兼容性问题，只退至仍在 root 专用目录执行、仍向独立状态目录写入的受信版本。绝不能恢复在业务可写目录执行的旧单元。