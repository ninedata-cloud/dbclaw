# Wodenbase 可选存储 PoC

2026-12-12 已完成面向全新部署的[元数据库全功能适配与验收](WODENBASE_METADATA_SUPPORT.md)，包含 40 表功能覆盖、浏览器和真实 WebSocket、通用指标保留清理。本文保留最初 PoC 的历史验证过程。

此 PoC 保留 PostgreSQL 为默认元数据库，通过 `mysql+aiomysql` 连接 Wodenbase。
适用范围为全新数据库和同一代码版本的重复启动。2026-12-11 已增加 [PostgreSQL → Wodenbase 离线迁移工具](WODENBASE_MIGRATION.md)，支持当前版本表结构的逐表复制与全字段摘要校验；旧 Wodenbase schema 升级仍未覆盖。

## 实现范围

- 40 张 ORM 表：PostgreSQL 继续使用 JSONB、TEXT、带时区时间；Wodenbase 使用 JSON、LONGTEXT、DATETIME(6)。
- Wodenbase 连接统一使用 UTC；时间字段在 Python 中仍返回带时区的 UTC datetime。
- Wodenbase 使用独立初始化路径，跳过 PostgreSQL 专用升级 SQL 与 TimescaleDB 策略，保留内置技能、双语文档和默认配置初始化。
- 缺少当前模型字段的旧 Wodenbase 表会在建表前报错，避免假装完成 schema 升级。该检查仅覆盖字段存在性，不是完整 schema 校验。
- MySQL 方言主动读取服务端生成的时间字段，避免异步 API 序列化触发隐式数据库查询。
- 启动自检、readiness、管理员密码检查支持两种连接方式。
- Docker 设置 Wodenbase URL 后默认跳过内置 PostgreSQL；仍可用 `DBCLAW_USE_BUILTIN_DB=false` 显式控制。

## 启动独立 Wodenbase

本次验证使用源码提交 `a17ae15a96384f350591b253378c681888dbf895`，版本 1.0.8 public preview。
需要 Rust 1.95、本地 C 编译工具链。以下为独立 PoC，密码仅用于本机测试。

```bash
git clone https://github.com/yzsind/wodenbase.git /tmp/dbclaw-wodenbase-poc
cd /tmp/dbclaw-wodenbase-poc
git checkout a17ae15a96384f350591b253378c681888dbf895
CARGO_PROFILE_DEV_DEBUG=0 cargo build --locked --bin wodenbase -j 4
WB_ROOT_PASSWORD=poc-local-only WB_MEMORY_TARGET=536870912 \
  ./target/debug/wodenbase --host 127.0.0.1 --port 18738 \
  --data-dir /tmp/dbclaw-wodenbase-data
```

通过 MySQL 客户端创建独立数据库。使用二进制 NO PAD 排序规则，尽量保持标识符值的大小写与尾空格语义。

```bash
mysql --protocol=TCP -h 127.0.0.1 -P 18738 -u root -p
```

```sql
CREATE DATABASE dbclaw_poc_wodenbase
  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
```

应用连接示例（保持已有 ENCRYPTION_KEY 等运行密钥配置）：

```dotenv
DATABASE_URL=mysql+aiomysql://root:poc-local-only@127.0.0.1:18738/dbclaw_poc_wodenbase
TIMESCALE_ENABLE=false
```

驱动已包含在 `requirements.txt`。PoC 使用普通指标表，不自动获得 TimescaleDB 的分区、压缩或保留策略。

## 可重复的真实数据库验收

在 DBClaw 仓库根目录执行：

```bash
DBCLAW_TEST_DATABASE_URL=mysql+aiomysql://root:poc-local-only@127.0.0.1:18738/dbclaw_poc_wodenbase \
  .venv/bin/pytest tests/test_metadata_store_integration.py --no-cov -o addopts='' -s -q
```

测试只接受名称以 `dbclaw_poc_` 开头的独立数据库，不删除已有数据。它会初始化管理员、内置数据并写入测试记录；勿连接业务库。已有管理员必须保留测试密码 `PocLocalOnly#2026`。

同一测试可通过 PostgreSQL URL 运行，用于验证原有支持：

```bash
DBCLAW_TEST_DATABASE_URL=postgresql+asyncpg://postgres:poc-local-only@127.0.0.1:18739/dbclaw_poc_pg \
  .venv/bin/pytest tests/test_metadata_store_integration.py --no-cov -o addopts='' -s -q
```

验收调用真实数据库与真实 API/服务，没有替换数据库访问，覆盖：

1. 建表、技能与双语文档初始化，以及重复初始化不增加种子数据。
2. 数据库健康检查、管理员密码自检、真实登录 cookie、会话验证与退出失效。
3. 数据源查询、中文标签、嵌套 JSON、凭证加解密。
4. 数据源/主机指标写入、DECIMAL、最新快照、时间范围过滤、UTC 与微秒往返。
5. 告警创建、事件聚合、确认和恢复。
6. 超过 64 KiB 的中文文档、文档编译与知识路由、聊天和报告持久化。
7. 定时任务定义、手动执行 Python、JSON 结果与日志历史。
8. 事务回滚和软删除。
9. 聊天绑定允许不同外部用户共用群聊，NULL/空字符串按同一身份限制，SAVEPOINT 回滚后事务可继续提交。

该测试会在添加测试目标之前运行完整应用的启动/关闭流程，并检查 readiness 和前端页面。业务验收期间不运行外部监控采集，不调用外部 LLM，也不验证消息发送、向量检索、压测、故障恢复、备份或旧数据迁移。

## 本次验证结果（2026-12-09）

| 检查 | 结果 |
| --- | --- |
| macOS arm64，从固定提交构建 Wodenbase | 通过；服务端版本 `8.0.46-wodenbase-1.0.8-20261209` |
| Wodenbase 全新库，完整核心验收 | 通过 |
| Wodenbase 正常关闭并重启后的同一套核心验收 | 通过 |
| 重启前后 5 张表的有序内容摘要与行数 | 一致；涉及指标、聊天、报告和任务结果，共 6 行 |
| PostgreSQL 16 对照验收 | 通过；包括修复旧聊天绑定索引后的重复启动 |
| Python 回归测试 | 397 passed、6 skipped；其中真实数据库验收默认需显式指定 URL，另外 5 项为原有跳过项 |
| Shell 语法与补丁空白检查 | 通过 |

重启日志中的 54 条 `index startup rebuild required` 已完成调查：46 张相关表全部为空，其中 28 张来自测试删库后的回收站。普通内联 B-tree 文件在建表后延迟创建，首次重启校验会补建；后续正常重启没有再次出现该批日志。2000 行独立数据、索引与全表扫描比对、唯一约束、进程异常退出及停机后测试索引缺失恢复均通过。详见[根因调查与证据](WODENBASE_INDEX_RESTART_INVESTIGATION.md)；仍不等同于生产恢复验收。

实测还修复了两个原有问题：聊天绑定唯一索引误把列名当字符串常量，以及 OceanBase 内置文档迁移未区分语言导致重复启动失败。PostgreSQL 启动迁移会幂等修复旧的常量索引；文档迁移保留既有记录并选择确定的一条匹配记录。

验证后测试服务已停止。当前机器上的 Wodenbase 构建保留在 `/tmp/dbclaw-wodenbase-poc`，测试数据保留在 `/tmp/dbclaw-wodenbase-data`；PostgreSQL 对照容器为 `dbclaw-poc-postgres`（已停止）。运行密钥和连接配置通过测试进程环境注入，没有改写项目 `.env`。

## 已知边界

后续已完成[百万级指标性能与恢复对比](METRIC_STORE_BENCHMARK.md)：两边的业务字段全量校验通过，单行事务写入同量级；Wodenbase 当前批量最新值路径在百万级触发 10 秒超时，PostgreSQL 查询整体更快。该结果支持继续保留 PostgreSQL 为默认存储。

更新：上述超时来自旧 a17ae15。用户提供的 8cdc2355 构建已完成[同口径复测](METRIC_STORE_RETEST_8CDC2355.md)：批量查询已不再全表扫描或超时；历史查询及异常恢复回退仍有差距，详见新报告。

- Wodenbase 仍为公开预览版；固定提交或构建产物，数据库升级需另行演练。
- PostgreSQL 专用 JSONB 操作符未被通用化；当前 PoC 验证的是现有核心运行路径。新增 JSON 查询需要同时验证两个方言。
- 原 PoC 没有自动清理；2026-12-12 已补充应用级 `METRIC_RETENTION_DAYS` 保留清理。容量规划与 TimescaleDB 专用分区/压缩不包含在该功能中。
- 当前测试通过 HTTP ASGI transport 调用 API，不等同于浏览器端完整验收。
- PostgreSQL 原有 TimescaleDB 流程保留；对照测试使用普通 PostgreSQL 并关闭 TimescaleDB，未覆盖扩展本身。
