# SQLite 迁移兼容性只读核对

`scripts/ops/schema_inventory.py` 是独立的 Python 标准库工具，适合在已授权的只读诊断环境执行。它比较 SQLite 正在使用的基础结构、版本账本和可选的角色迁移目录。它不初始化项目、不执行 SQL 文件、不补记版本，不访问云端或发布平台。

## 运行

在存有经审核脚本的项目目录执行。把参数替换成实际挂载位置。建议使用只读系统身份，同时保留 SQLite 对原数据库 WAL、SHM 的正常读取权限。

```sh
python3 -I -B scripts/ops/schema_inventory.py --db /opt/lighthouse-hub/data/hub.sqlite3
python3 -I -B scripts/ops/schema_inventory.py --db /opt/lighthouse-hub/data/hub.sqlite3 --migrations /opt/lighthouse-hub/scheduler/migrations
```

比较角色镜像时，必须使用该容器实际加载的迁移文件目录，独立记录每个角色的检查结果。宿主目录、公开源码与容器镜像可能不同。请勿用 `Store.init()` 检查生产环境，它会写入。不要复制仍在更新的 SQLite 主文件，或对活库启用 `immutable=1`。

工具以 `mode=ro`、`uri=True` 和 `PRAGMA query_only=ON` 在同一读事务中读取 SQLite 目录、版本账本，以及 018 的单例行计数和主键，不读取业务内容。日志模式是观测值。仅摘要匹配不能证明介质无故障、任务状态正确、容器能启动或备份可恢复。

## 结果含义

| 字段 | 如何解读 |
|---|---|
| status | ok 时退出 0，基础结构符合本工具固定基线；drift 时退出 1，需逐项核对；unknown 时退出 2，输入不可用，不得当作相容 |
| database_status | 单独判断数据库。如果 status 为 drift 且本项为 ok，优先核实角色迁移文件，禁止直接补跑 |
| files.status | 未带 --migrations 时为 not_checked。带目录时按文件名及规范化 CRLF 后的字节摘要比较。额外 SQL 文件仅给数量 |
| versions | 按每次迁移引入的对象分组，分开报告结构和登记状态。missing_seed 指 018 结构在但单例不符合约束 |
| matching_triggers | 019 四个与 020 九个触发器，共 13 个。按对象名、所属表、规范化定义比对，不能只凭数量放行 |
| missing、changed | 固定基线中的缺失或定义不同对象。SQL 的字符串常量和操作符参与比较。额外扩展表、索引、视图仅计数；受保护表新增触发器需复核 |
| recorded_versions | 只返回已登记的整数版本。未知的后续版本表示此检查基线需更新，不能判定后续版本损坏 |

## 018 至 020 的特殊情况

- 018 创建 `youtube_acquisition_access`，并以 INSERT OR IGNORE 初始化 singleton=1。重新启动不得重置暂停标志、冷却和修订编号。
- 019 创建 `delivery_history`、三个命名索引和四个触发器，涵盖状态迁移、发布记录和既有回执保护。
- 018 与 019 的原始文件都不写 `schema_migrations`。若对象齐全但版本账本未列这两个号，结果显示 not_recorded_by_design。若对象缺失，仍报告 drift。即使版本 020 存在，也要逐个验证这些对象。
- 020 创建九个唯一性、回执身份和历史保护触发器，并登记 20。缺少登记或任何一个保护触发器都必须复核。不要用批量 UPDATE、INSERT OR REPLACE 或直接删除已发布记录来测试生产触发器。

## 现有启动行为与修改建议

公开代码 `services/hub/cli.py` 在分派工作前调用 `Store.init()`。后者在 `services/hub/db.py` 读取所在目录内所有 SQL，并按文件名排序逐份调用 executescript。它不以版本登记表跳过旧脚本，且一次初始化不等同于所有迁移组成一个事务。IF NOT EXISTS 能避免部分重复创建，但修复不了同名旧索引、定义错误的触发器或缺失的迁移文件。历史角色可能只带一部分脚本，接入完整账本时仍表现正常；不能据此认为该角色可以独立重建空库。

建议先把各角色的脚本摘要、运行版本与独立备份证明绑定，再由单个受控入口迁移，其他角色仅验证各自的最低能力。发现差异时先在隔离副本比较。未经确认不要补写 018、019 登记，也不要因为有额外业务表就移除它们。当前工具不修改启动流程或运行服务。

## 离线验证与基线维护

```sh
python -B -m pytest -q tests/test_schema_inventory.py tests/test_receipt_identity.py tests/test_delivery_history.py
```

测试只在临时库或内存中运行。覆盖空库、历代 017/018/019/020、仅唤起部分版本、同名错误对象、回执保护、回滚再应用、既有历史数据、重复启动与 WAL 并发读取。

工具内嵌的 OBJECTS 和 SCRIPTS 来自已审核的 001–020。对应测试的 build_reference() 在单独内存库按迁移顺序重新生成并逐项断言。未来升级先审查变更和预期触发器，再在独立版本中更新基线及测试。禁止用现场库直接反向生成一个放宽后的合格基线。
