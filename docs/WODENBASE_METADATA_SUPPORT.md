# Wodenbase 元数据库支持与全功能验收

本说明面向**全新部署**：Wodenbase 承担 DBClaw 全部 40 张元数据表，覆盖现有业务模块的持久化、查询、事务与应用启动。PostgreSQL 仍为默认配置。旧数据搬迁和旧 schema 升级不属于本轮验收范围。

2026-12-17 已对官方最新稳定版 v1.1.1 和本机当天构建完成[全功能复验](WODENBASE_LATEST_ACCEPTANCE_20261217.md)，包括真实数据库、浏览器、WebSocket、正常重启及异常退出恢复。下文保留原始配置说明和 2026-12-12 验证快照。

## 配置

创建独立数据库；推荐明确设置字符集与排序规则：

```sql
CREATE DATABASE dbclaw_wodenbase
  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
```

```dotenv
DATABASE_URL=mysql+aiomysql://dbclaw:your-password@127.0.0.1:8738/dbclaw_wodenbase
TIMESCALE_ENABLE=false
```

其余应用密钥、管理员密码等按 `.env.example` 配置。驱动已经包含在 `requirements.txt`；应用启动自动建表、索引、初始化默认管理员、技能、双语文档和系统配置。Docker 使用 Wodenbase URL 时自动跳过内置 PostgreSQL。

40 张表会显式指定 `utf8mb4 / utf8mb4_0900_bin`，不依赖数据库默认排序规则；用户名等标识符保留大小写及尾空格语义。连接使用 UTC，时间字段以 `DATETIME(6)` 存储并在 Python 中返回 UTC aware datetime；JSON 使用原生 JSON，长文本使用 LONGTEXT。异步 ORM 在写入时加载数据库生成的字段，避免响应序列化触发隐式查询。

## 功能覆盖

验收没有替换数据库连接、会话或 SQL。所有 API、ORM、服务、任务日志、事务及约束均访问真实 Wodenbase。同一套验收也运行于 PostgreSQL，核对原有支持。

| 模块 | 已验证的元数据库路径 |
| --- | --- |
| 启动与健康 | 40 表建表、重复初始化、内置技能/文档、管理员自检、完整应用启动关闭、readiness、后台清理任务生命周期 |
| 用户与权限 | 用户增改删、中文资料/语言时区、普通用户权限拒绝、密码重置与修改、禁用、cookie 会话、全部退出、会话撤销、登录日志 |
| 系统与 AI 配置 | 配置增改查停用、加密值往返、AI 模型密钥/推理设置/默认模型、模型连通测试 |
| 数据源与主机 | 增改查软删、凭证、中文标签过滤、主机采集及缓存、实例摘要、静默与取消静默 |
| 指标与监控 | 直连/主机/入站集成采集、JSON 与 DECIMAL、UTC 微秒、最新值、批量大盘、范围历史、历史聚合、健康计算、监控 WebSocket 快照 |
| 告警与通知 | 创建、事件聚合、确认、恢复、关联上下文、统计、订阅管理、通知/恢复投递、投递日志、集成执行日志、语言时区、分享链接 |
| AI 判警与基线 | 策略编译、特征汇总、确认后触发/恢复、运行状态、token/决策日志、预览、统计、基线计算与重建、统一告警模板及巡检配置 |
| 聊天与诊断 | 会话/消息、文件附件元数据、工具调用与结果、事件顺序、流式回复、用量、诊断结论、数据库恢复审批并拒绝、消息清空与软删 |
| 机器人绑定 | 集成机器人配置、JSON 参数、聊天绑定、外部事件去重；NULL/空外部身份的唯一约束另由核心验收覆盖 |
| 技能与知识 | 自定义技能注册/修改/导入导出/删除、评分更新、实际执行与日志、内置元数据 SQL 技能对全部 40 表查询、知识分类、中文长文档/emoji、编译、知识路由与导出 |
| 外部集成与任务 | 集成定义、内置模板、入站脚本与真实采集落库、通知脚本、定时任务配置、手动执行 Python、JSON 结果、日志和历史 |
| 评测 | 内置与自定义评测集、后台执行、隐藏诊断会话、分数/用量/JSON 明细、结果回放、评测运行删除 |
| 巡检与报告 | 模板/配置、实际报告生成服务、触发记录、终态与时间、历史列表/详情、公开分享、Markdown/PDF 导出、软删 |
| 存储语义 | 全表写入覆盖、唯一/外键/CHECK 约束、SAVEPOINT、失败回滚、8 并发竞争唯一身份、大小写与尾空格、自增及复合主键、正常重启全字段摘要 |

AI 判警的旧 `/api/alert-ai` 路由原本没有挂载，前端使用统一告警模板；本轮通过真实服务验证相关策略、状态和日志，没有额外开放旧 API。

## 指标保留清理

Wodenbase 不加载 PostgreSQL 的 TimescaleDB 扩展。普通指标表可使用应用级保留策略：

```dotenv
# 0 表示关闭；默认不会删除历史数据
METRIC_RETENTION_DAYS=30
METRIC_RETENTION_BATCH_SIZE=1000
METRIC_RETENTION_MAX_BATCHES=10
METRIC_RETENTION_INTERVAL_SECONDS=3600
```

启用后，应用启动后台任务，立即执行一轮并按间隔重复。每张指标表每轮最多处理 `BATCH_SIZE × MAX_BATCHES` 行，每批独立事务；使用完整 `(id, collected_at)` 主键删除严格早于截止时间的记录，保留恰好位于截止时间以及较新的记录。任务发生错误会在下一轮重试，关闭应用时由任务管理器取消。该策略也适用于普通 PostgreSQL；TimescaleDB 自身的压缩与分区仍属于 PostgreSQL 扩展能力。

本轮同时修复入站集成采集使用无时区本地时间的问题：采集时间统一来自 UTC 时钟，执行耗时使用单调时钟。真实采集验收检查了落库时间处于请求起止时间之间。

## 可重复验收

测试只能连接名称以 `dbclaw_poc_` 开头的独立数据库，会创建验收记录和初始化数据。已有管理员需保留测试密码 `PocLocalOnly#2026`。建议使用新建隔离库，也支持同一代码版本的重复运行。指标清理验收会删除该测试构造的过期指标，不应连接业务库。

```bash
DBCLAW_TEST_DATABASE_URL='mysql+aiomysql://root:test-password@127.0.0.1:8738/dbclaw_poc_acceptance' \
DBCLAW_METADATA_FEATURE_REPORT=/tmp/dbclaw-wodenbase-features.json \
  .venv/bin/pytest tests/test_metadata_store_features.py tests/test_metadata_store_integration.py \
  --no-cov -o addopts='' -q
```

将 URL 替换为 `postgresql+asyncpg://.../dbclaw_poc_acceptance` 即运行 PostgreSQL 对照。默认不设置 URL 时跳过真实数据库验收；普通回归命令为 `.venv/bin/pytest tests --no-cov -o addopts='' -q`。

## 2026-12-12 验证快照与边界

2026-12-12 使用固定本地二进制 `8.0.46-wodenbase-1.0.9-20261211`，SHA-256 为 `b43ae17df678edba9df5b4322ecd64cf3ab1b26c85feef7aec62a7a9864c8062`，PostgreSQL 对照为 18.3。Wodenbase 的最终验收库特意使用 `utf8mb4_0900_ai_ci` 数据库默认值，仍核对全部 40 张应用表采用二进制 NO PAD 排序规则，身份约束测试通过。

| 检查 | 结果 |
| --- | --- |
| Wodenbase 完整功能与核心验收 | 15 passed；40 表真实写入，191 次记录的 HTTP 断言，覆盖 118 个已注册 API 操作 |
| PostgreSQL 同套对照验收 | 15 passed；相同 40 表与接口覆盖 |
| Wodenbase 正常重启后再次执行完整验收 | 15 passed |
| 正常重启前后全字段摘要 | 两个 Wodenbase 隔离库各 40 表，共 848 行全部一致：功能库 481 行、浏览器/WebSocket 库 367 行 |
| 普通 Python 回归 | 413 passed、21 skipped；跳过项为需要显式真实数据库 URL 的 14 项功能、1 项核心、1 项迁移和 5 项 TimescaleDB 扩展测试 |
| 前端单元测试 | 14 passed |
| Python 编译、技能 YAML/代码校验、Shell 语法与补丁空白 | 通过 |

本轮还修正了内置元数据库 SQL 技能使用过时表名白名单的问题：现在从 ORM 获取全部 40 个真实表名，并逐表执行查询验收。

浏览器使用真实后端检查了 16 个功能页面，41 次 API 响应无失败、无页面 JavaScript 错误。另通过实际 OpenAI SDK、本地 HTTP AI 服务和真实 WebSocket 完成聊天流，确认中文回复、token 用量、知识事件和诊断结论写入数据库，监控 WebSocket 可读取持久化快照。

功能测试中的 SSH/OS 响应、AI 输出采用本地测试替身；通知脚本实际执行但只返回本地结果，不向真实联系人投递。这些验证针对元数据库适配，不代替外部账号、目标数据库/SSH 服务器或供应商网络的联通性验收，也不将普通表声明为 TimescaleDB 扩展。

隔离实例正常重启时记录了 34 条 `index startup rebuild required`，没有 `skipped index redo`；本轮完整摘要和重启后功能验收均通过，没有逐条重新归因这批索引日志。此前同类日志的[专项调查](WODENBASE_INDEX_RESTART_INVESTIGATION.md)保留供参考。

验收完成后，隔离 Wodenbase、PostgreSQL、应用和本地 AI 服务均已正常停止；数据、日志和浏览器截图保留在 `/tmp/dbclaw-full-metadata-20261212`。没有改写项目 `.env` 或切换现有运行数据库。

完整测试计数、接口记录、40 表覆盖、重启摘要和原始产物目录见[结构化验收证据](evidence/wodenbase-metadata-full-acceptance-20261212.json)。此前的 [PoC](WODENBASE_POC.md) 与[查询性能报告](WODENBASE_LATEST_RETEST_F27DC78F.md)保留为历史记录；本轮不重新执行百万级性能或故障注入压测。
