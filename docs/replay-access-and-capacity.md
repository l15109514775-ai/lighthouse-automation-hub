# 回放访问核验与磁盘容量

## 如何判断停在哪里

按来源 ID 依次读取 RSS 候选、最近的维护核验、全局访问开关、FIFO 及投稿账本。采集暂停记录描述最初的触发原因。最近一次核验的结果保存在业务库 audit 的 rss_maintenance_probe_result_v1 记录中。一次检查包含多次 HTTP 请求，请求完成不代表已通过播放器检查。运维账本中已受理的动作也不等于业务任务完成。

| 证据 | 系统动作 |
|---|---|
| 账号绑定缺失、权限拒绝、挑战或限流 | 维持停采，保留现场。禁止轮换账户、代理、重放授权或绕过登录保护。 |
| access_guard 空间不足 | 保留硬性安全线。初检失败时不消耗访问许可。每次请求和提交前仍会复查。 |
| 双轨验证完成，verified_tracks_plan 预计峰值高于余量 | 缺口记入核验回执。仅当完整的来源、权限、请求账本、规划参数和暂停修订一致时，恢复采集并交由原队列重新规划。 |
| FIFO 的 INSUFFICIENT_PEAK_DISK | 保留单条等待，不占下载名额。后续可容纳的录播仍可派发。容量复查到期后按原策略转人工。 |
| 投稿结果未知 | 查本地账本和平台身份，禁止直接重投。 |

### 空间检查

访问核验要求媒体盘可用空间大于 15 GiB。实际派发时，FIFO 还要检查整场计划和工作区预算。传统模式计算合并与分段两个阶段的峰值。[原轨直接分段模式](direct-replay.md)按双轨加单段估算，并保留双轨直到整组投稿通过公开核验。下载端仍执行二次检查。

核验回执的 capacity 字段给出 stage、required_free_bytes、available_bytes 及 shortfall_bytes。最后一项非零表示预计差额。不会将原文、登录信息或签名链接作为诊断数据传给维护端。旧回执没有容量数字时无法精确恢复当时的差额。

### 单次授权

专用资料的核验仅由受信任的本机维护程序执行。授权绑定来源、RSS 摘要、暂停修订、探针版本、冷却和期限。首次网络请求前提交预约，任务中断也不自动释放。旧版在容量不足后可能留下已消费的授权。仅在所有者另行批准后，可通过一个有独立编号的新许可引用原 prior_disk_probe_id。必须恰好匹配一组已过期、已消费、未恢复、请求账本完整且终态为 DISK_LOW 的记录。拒绝平台拦截结果、并发占用、新旧身份不符和再次续用。这个入口不会自动续期，也不接受从 Dot 传入授权参数。

普通采集见 [RSS 监控说明](youtube-discovery-recovery.md)、[暂停范围](rss-watch-scope.md)及[下载访问策略](youtube-download-access-policy.md)。云端候选代码见[独立诊断说明](cloud-maintenance.md)。维护服务为可选组件，需单独准备持有权限的宿主策略、审批、通道和本地密钥。示例代码不含任何生产批准文件。

## 更新与回退

1. 盘点有效租约、未知投稿和运行中的重任务。空闲时停写，保留旧镜像和现有配置，通过 SQLite 在线备份接口做一致性快照，检查完整性和外键。
2. 在副本上按项目原有 Store.init() 路径核对 019 与 020 迁移。检查已确认回执身份冲突及历史重复项。遇到冲突保存证据，不清空账本。新旧工作进程不可同时消费同一队列。
3. 先运行离线测试，再按角色切换。运维模块与宿主策略中固定的模块 SHA-256 必须同步更新。检查模式须保持零外部请求，过期许可必须失败。
4. 回滚时恢复同版本模块及策略摘要，保留已消耗的许可、外部回执和最新账本。涉及数据库版本倒退时先在副本验证 scripts/ops 下对应的 SQL，禁止直接用历史数据库覆盖线上新增记录。

## 公开源码的离线检查

先按首页初始化示例配置及 Python 依赖。使用无生产凭据的临时环境。

```sh
python scripts/verify_upstream.py
python -m pytest -q tests/test_ops_youtube.py tests/test_replay_fifo_v4.py tests/test_rss_track_check_v2.py tests/test_youtube_access.py
python -m pytest -q tests/test_maintenance_supervisor.py tests/test_ops_gateway.py tests/test_ops_events.py
```

### 上游缺少排版器锁定提交时

原清单要求的排版器提交为 7b3905c。若上游只提供 v0.1.2，请使用下面的源码恢复方式。它仅适用于新的、尚未初始化排版器的工作树。在已有项目中应先另建干净工作树，保留原目录。本仓库附带两个源码文件的差异，生成后必须按原清单逐文件校验。

```sh
set -eu
git submodule update --init vendor/subtitle-cloud-worker
root=$(pwd)
scratch=$(mktemp -d)
git clone --depth 1 --branch v0.1.2 https://github.com/l15109514775-ai/tweet-zh-compositor.git "$scratch/upstream"
test "$(git -C "$scratch/upstream" rev-parse HEAD)" = aa9b655d1cdd70f60c379f02a5e919b0b5e10fcc
mkdir "$scratch/source"
git -C "$scratch/upstream" archive -o "$scratch/source.tar" HEAD
tar -xf "$scratch/source.tar" -C "$scratch/source"
git -C "$scratch/source" -c core.autocrlf=false apply --no-index --unidiff-zero "$root/scripts/compositor-word-joiner.patch"
test ! -L compositor
mkdir -p compositor
test -z "$(ls -A compositor)"
cp -R "$scratch/source/." compositor/
python scripts/verify_upstream.py
```

该方法用于恢复锁定的文件内容，不会改写远端子模块历史。校验未通过时停止构建。
