# PostgreSQL → Wodenbase 离线元数据迁移

`scripts/migrate_metadata_to_wodenbase.py` 将当前版本 DBClaw 的 40 张 ORM 表复制到全新的 Wodenbase 数据库。PostgreSQL 仍为默认存储，Wodenbase 仍按可选实验功能管理。

迁移涵盖业务表、内置数据、指标、用户与会话、聊天、文档、任务定义和执行历史，包括软删除记录。记录 ID、关联、密文凭证、UTC 微秒时间、DECIMAL 和 JSON 空值语义均纳入校验。工具不会启动应用、执行 PostgreSQL 升级、解密凭证或初始化种子数据。

## 准备

1. 先用同一版本 DBClaw 升级并验证 PostgreSQL 源库，然后停止所有 DBClaw 实例、采集器、定时任务和其他写入端。源库在迁移与切换期间应保持停写。工具使用 PostgreSQL `REPEATABLE READ READ ONLY` 快照，这保证复制时的一致性，但不会阻止其他连接继续写入。
2. 保留 PostgreSQL 备份及现有运行配置，特别是 `ENCRYPTION_KEY`、`LEGACY_ENCRYPTION_KEYS`、`PUBLIC_SHARE_SECRET_KEY`。迁移原样复制密文，切换后继续使用相同密钥。文件系统中的附件、上传文件等需要单独复制。
3. 新建独立 Wodenbase 数据库，尚未运行过 DBClaw 初始化；目标必须没有表和视图。源库的默认 schema 必须恰好包含当前 40 张 ORM 表，字段和主键必须一致；存在未建模的表或字段时会拒绝迁移，避免遗漏数据。

```sql
CREATE DATABASE dbclaw_wodenbase
  CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
```

源账户需要读取全部表及全部行的权限；工具拒绝当前账户受到行级安全策略过滤的源库，避免只迁移可见的部分行。目标账户需要建表、建索引、读写权限。连接账号应指向各自明确的数据库。

## 检查与复制

在 DBClaw 仓库根目录设置连接环境变量。连接 URL 不通过命令行参数传入，也不写入迁移报告。

```bash
export DBCLAW_MIGRATION_SOURCE_URL='postgresql+asyncpg://dbclaw:password@127.0.0.1:5432/dbclaw'
export DBCLAW_MIGRATION_TARGET_URL='mysql+aiomysql://dbclaw:password@127.0.0.1:8738/dbclaw_wodenbase'

.venv/bin/python scripts/migrate_metadata_to_wodenbase.py \
  --check --report /tmp/dbclaw-metadata-check.json

.venv/bin/python scripts/migrate_metadata_to_wodenbase.py \
  --copy --batch-size 500 --report /tmp/dbclaw-metadata-copy.json
```

`--check` 只检查源表/字段/主键、目标服务器身份、字符集/排序规则和空库条件，并报告源表行数；不会创建目标表，也不保证全部值都能被目标无损表示。

`--copy` 创建当前模型的表与索引，按主键顺序分批流式读取，按依赖顺序写入。40 张表的数据处于同一个目标事务中。每表检查全部字段的行数与 SHA-256；所有表通过后才提交，再用重新建立的数据库连接读取已提交数据并逐表复核。内存使用按批限制，但目标事务覆盖全部数据；百万级迁移耗时、WAL/磁盘及长事务容量需要另行演练，不能用现有查询压测替代迁移容量验证。

JSON 先以文本读取，再以任意精度数字规范化后计算摘要，避免 Python float 在校验前掩盖精度损失。对象键顺序、数字 `1` / `1.0` 的格式差异不影响摘要；SQL NULL 与 JSON null、布尔值与数字、数组顺序和字段内容均会区分。

报告只包含状态、目标版本、表名、行数及摘要；文件以 `0600` 权限新建，不覆盖已有报告。数据库异常输出省略 URL、SQL 参数和行内容。命令退出码为 `0` 且复制报告的 `status` 为 `copied` 才表示完整复制验证成功。

## 切换与失败处理

验证通过后，将应用的 `DATABASE_URL` 设置为目标 URL，设置 `TIMESCALE_ENABLE=false`，保留原运行密钥，再启动 DBClaw。检查 readiness、原管理员登录、数据源凭证、历史文档/会话和新记录写入。目标启动会正常运行内置数据与文档编译的幂等初始化。

提交前的插入或摘要校验失败会回滚整个数据事务。MySQL DDL 隐式提交，空表和索引可能保留；工具不会删表、清库或覆盖已有数据。失败后使用新的空目标库重试。即使目标没有数据，只要已经存在表，后续运行也会拒绝。

提交时连接中断、提交后复核失败或进程被强制终止时，不保证目标数据为空；任何失败都应保持源库配置，先排查后重试。切换后在 Wodenbase 新写入的数据不会自动同步回 PostgreSQL，本工具不提供反向迁移或增量同步。

## 已验证与当前边界

2026-12-11 的真实数据库验收验证了：40 张表复制前后摘要、空目标预检、两类失败的全事务回滚、拒绝重复覆盖、中文长文档和 emoji、SQL NULL / JSON null、软删除、UTC 微秒、DECIMAL、重复 id 的复合主键、id=0、显式 id 后继续自增，以及迁移后应用启动、readiness、原管理员登录和文档访问。

本轮固定二进制版本 `8.0.46-wodenbase-1.0.9-20261211`，SHA-256 为 `ee7ae82582a7cf96df6e171c1c5f22d2cfb8c9f168b2f1a4aad2461d7eb56c48`。包含内置技能、双语文档与业务记录的命令行迁移共 40 表、363 行，源库迁移前后摘要一致；目标核心业务验收后，正常重启前后 40 表、382 行摘要一致。普通回归为 405 passed、7 skipped；真实迁移测试为 6 passed，PG 与迁移目标核心流程各 1 passed。详见[结构化验证证据](evidence/wodenbase-metadata-migration-20261211.json)。本轮测试服务已停止，实验数据和日志保留在 `/tmp/dbclaw-metadata-migration-20261211`，未改写项目 `.env`。

该隔离实例在正常重启时记录了 165 条 `index startup rebuild required`，没有 `skipped index redo`。本次确认了目标全表数据摘要一致，没有对这批索引日志逐条重新归因；此前同类日志的[专项调查](WODENBASE_INDEX_RESTART_INVESTIGATION.md)可供参考，迁移验收仍不替代生产恢复演练。

当前构建会将 JSON 高精度小数 `0.123456789012345678901` 舍入为 `0.12345678901234568`。迁移工具实测检测到差异并回滚；此类数据需等待目标数据库精度支持完善或由业务确认数据转换方案。工具不会自动舍入源数据来通过验证。

测试覆盖普通 PostgreSQL，不包含 TimescaleDB 扩展自身、策略、数据库角色/权限、非 ORM 对象或向量服务的搬迁。Wodenbase 旧 schema 升级、在线切换、断点续传和大规模迁移容量验证仍待后续工作。

真实数据库测试要求两个**全新、空的** `dbclaw_poc_*` 数据库：

```bash
DBCLAW_TEST_MIGRATION_SOURCE_URL='postgresql+asyncpg://user:password@127.0.0.1:5432/dbclaw_poc_source' \
DBCLAW_TEST_MIGRATION_TARGET_URL='mysql+aiomysql://user:password@127.0.0.1:8738/dbclaw_poc_target' \
  .venv/bin/pytest tests/test_metadata_migration.py --no-cov -o addopts='' -s -q
```

该测试会创建源数据，并为回滚验证清理它自己创建的隔离目标表。最终保留成功迁移后的数据库。日常回归在没有两个 URL 时自动跳过真实数据库测试。
