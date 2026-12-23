# 独立字幕工作台兼容说明

当前开发入口是[字幕工作台](../README.md)。本目录保留独立版执行器的接口契约，供维护既有安装和离线验证使用。新安装沿用工作台主线，**默认不安装本目录的 SQL，不自动授予权限，不重置任何计数**。

## 已有安装怎么接入

1. 记录现役工作台的版本、函数签名、角色授权和未完成任务。保留可恢复的数据库和配置副本。仅比较版本号不足以判断能否升级。
2. 原执行器若使用 `SUBTITLE_PLATFORM_TOKEN`，可继续使用。若使用独立版的 `SUBTITLE_API_WORKER_TOKEN`，新版 [platform_worker.py](../worker/platform_worker.py) 也可读取。保留一个变量即可。若两者同时存在且不同，连同空串与非空值的组合，程序以 `WorkerIdentityConflict` 停止且不打印内容。网关的公开调用凭据仍独立配置。
3. 默认调用 `st_cloud_worker_call`。只有原环境已有兼容 RPC 且执行角色已经获准时，才把 `SUBTITLE_API_WORKER_RPC` 设为 `st_api_worker_call`。只接受这两个固定名称。配置错误、无权限或结果不确定时不切换另一入口重发。独立的调度器和中转进程保留各自的配置约定。
4. 停止旧消费者领取新任务，先核对在途任务、租约和回执。执行 `python worker/platform_worker.py` 仅作本地配置检查，不证明线上身份有效。切换时只保留一个队列消费者。回退前同样先对账，恢复原程序和原变量绑定，保留已有交付、请求账本和审核记录。

## 两组同号迁移

两仓的 050、051 分别定义不同功能。独立版的 SQL 不进入工作台的迁移序列。两项兼容模块均使用独立的登记名称，在事务中拒绝覆盖已存在的同名对象和历史登记。**不得把兼容 SQL 直接应用到现有线上数据库。**

| 独立版能力 | 工作台同号功能 | 兼容路径和边界 |
| --- | --- | --- |
| 050 执行器别名 | 自动审批 | [可选别名](api-worker-aliases.sql) 仅供已装基础版的新隔离库。要求 PostgreSQL 15 或更高版本。别名依调用方权限转调现行 RPC，仍受任务、租约和额度检查。视图保持列形状，散列列始终为空，不授予业务角色读取权限 |
| 051 组长重置领取计数 | 白名单列表 | [可选维护接口](owner-reset-claims.sql) 仅供已装基础版的新隔离库。须单独批准后才考虑启用。组长必须注明原因，未结束任务或有效租约阻止操作。变更写审计，重复归零不重复记账。不会自动上线重置按钮 |

已有同名函数时保留本地定义和授权。没有授权时继续使用原有入口，不自动添加权限。测试库可按需要独立装入其中一项。遇到定义差异时先在隔离副本核对，禁止为通过校验而删改历史迁移登记。

## 源码如何归并

[独立版 94dccfc](https://github.com/l15109514775-ai/subtitle-collaboration-platform/tree/94dccfc9286856924d567270a791f91df28b616a) 有 239 个文件，[整合前工作台 b86c5c5](https://github.com/l15109514775-ai/lighthouse-automation-hub/tree/b86c5c521d18ebae228cabe7fe079f536aa085e1/subtitle-platform) 有 251 个。两份源码的 LICENSE 完全一致，沿用 AGPL-3.0。

| 按路径和 Git 文件对象比对 | 数量 | 处理 |
| --- | ---: | --- |
| 完全相同 | 170 | 保留一份 |
| 同路径不同内容 | 35 | 以工作台主线为基准，移植独立版执行器配置契约，保留音频交接、专属任务授权及既有恢复检查 |
| 仅工作台有 | 46 | 保留字幕服务、项目投稿、动态、白名单和迁移回归等现有功能 |
| 仅独立版有 | 34 | 两份 SQL 按上表处理，旧脚本入口与 CI 使用主线对应版本，30 个历史实验按固定提交归档引用 |

[逐文件差异及处置索引](source-index.json) 固定了两棵原始文件树及差异文件的 Git 对象。索引共有 115 个不同路径，按改名合并显示的 Git 摘要为 114 项。旧版执行器脚本由工作台页面选择新版本，现行测试从实际 HTML 解析脚本。旧 CI 由[工作台离线检查](https://github.com/l15109514775-ai/lighthouse-automation-hub/blob/b86c5c521d18ebae228cabe7fe079f536aa085e1/.github/workflows/subtitle-platform.yml)承接。[旧实验](https://github.com/l15109514775-ai/subtitle-collaboration-platform/tree/94dccfc9286856924d567270a791f91df28b616a/experiments)保留原始提交，不回装到运行目录。

## 离线验证

在 `subtitle-platform` 下使用项目已有 Node、Python 及锁定测试依赖执行以下命令。

```sh
node tests/database/legacy-compat.mjs
python -B legacy/test_worker_config.py
```

前者使用合成数据库和角色验证模块分离、拒绝覆盖、权限继承、任务检查、维护授权及计数审计。后者使用假配置和模拟 HTTP 验证两种变量、冲突拒绝、固定 RPC 路径和请求体。Windows 仅验证配置与请求构造，不计入生产持久化验证。
