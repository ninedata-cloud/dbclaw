# 百万级指标存储与恢复对比

日期：2026-12-09。结论仅适用于本轮本机、固定构建和下述 SQLAlchemy 存储路径。

后续用户指定的新构建已完成[8cdc2355 百万级复测](METRIC_STORE_RETEST_8CDC2355.md)，LATERAL 重复全扫和超时已消失。下面保留旧 a17ae15 构建的原始结果，不代表新构建当前行为。

**本轮建议继续保留 PostgreSQL 为默认存储。** 单行事务写入吞吐基本相同；PostgreSQL 的最新值和历史查询更快。Wodenbase 当前 100 来源 LATERAL 批量最新值查询在百万级全部触发 10 秒超时，是当前迁移的主要性能阻碍。两边的已确认指标业务数据在正常重启和异常恢复后均通过全量及跨库摘要校验。

## 测试条件

- Apple M4，10 核，32 GiB 内存；两边均为原生 macOS 进程，依次执行，不使用 Docker。
- Wodenbase：提交 `a17ae15a96384f350591b253378c681888dbf895`，1.0.8，Rust 1.95 release/opt-level=3、codegen-units=16、无 LTO。
- PostgreSQL：18.3 Homebrew；普通 PostgreSQL 表，未启用 TimescaleDB。
- 持久化：Wodenbase `strict + fullfsync`；PostgreSQL `fsync=on`、`synchronous_commit=on`、`full_page_writes=on`、`wal_sync_method=fsync_writethrough`。两边都请求 macOS 的强制设备同步；PostgreSQL 的 write-through 语义见[官方 WAL 配置说明](https://www.postgresql.org/docs/18/runtime-config-wal.html#GUC-WAL-SYNC-METHOD)。
- Wodenbase `WB_MEMORY_TARGET=2 GiB`（软目标）；PostgreSQL `shared_buffers=1 GiB`、`work_mem=16 MiB`。没有施加相同的进程硬内存或 CPU 配额，不能视为严格等资源认证。
- 使用项目当前 `datasource_metric`、`host_metric` 模型及原有全部索引，另建 100 个来源用于批量最新值查询；保留 PostgreSQL 支持，没有改写产品查询以迎合测试。
- 固定生成 100 万条数据库指标、25 万条主机指标，100 个来源、25 台主机，每实体每分钟一条，约 6.9 天历史。JSON 前 100 条样本平均约 438 B，随数值位数略增；不代表大尺寸真实主机快照。
- 查询在装载及 ANALYZE 后进行，属于暖缓存测试；重启会重建进程缓存，但没有清除系统文件缓存。
- 计时覆盖 SQLAlchemy Core、驱动往返和结果取回/解码；事务写入包含 COMMIT。装载吞吐还包含客户端生成数据与计算摘要。结果不包含 HTTP、鉴权、外部采集、告警等整条服务链路。
- 每个查询并发 1/8，先预热，再闭环运行至少 3 秒；慢请求可以延长该阶段。P95 采用 nearest-rank。写入采用固定相同操作量，以保证两边恢复数据集相同。

## 指标写入

先以每事务 500 行、4 并发装载。以下为各装载阶段的墙钟吞吐（条/秒）。

| 装载阶段 | Wodenbase | PostgreSQL |
| --- | ---: | ---: |
| 首批数据库指标 10 万行 | 13,948 | 13,721 |
| 首批主机指标 2.5 万行 | 10,531 | 11,099 |
| 追加数据库指标 90 万行 | 11,048 | 13,656 |
| 追加主机指标 22.5 万行 | 8,693 | 11,245 |

在百万级基表上继续测试单行事务：每个负载均执行 4000 次成功提交。

| 类型 / 并发 | Wodenbase 条/秒 | PostgreSQL 条/秒 | Wodenbase P95 ms | PostgreSQL P95 ms |
| --- | ---: | ---: | ---: | ---: |
| 数据库指标 / 1 | 153.90 | 155.86 | 7.621 | 7.921 |
| 数据库指标 / 4 | 455.86 | 441.39 | 11.967 | 12.418 |
| 数据库指标 / 8 | 920.10 | 923.97 | 11.881 | 12.116 |
| 主机指标 / 4 | 470.39 | 462.76 | 10.376 | 11.993 |

全部写入成功。单行事务吞吐差异很小，本轮没有显示更换数据库可以明显提高这条持久化路径的写入能力。装载阶段 PostgreSQL 在大规模追加时更快。

### 当前 ORM 写入补测

另外在同一百万级基表上，每库用当前 `AsyncSession`/`DatasourceMetric` 执行 4000 次单行提交，8 并发；使用自增 ID、当前 `eager_defaults=True` 行为和连接池探活。PostgreSQL 的测试序列先按已装载的显式 ID 对齐。

| 数据库 | 条/秒 | P95 ms | INSERT 数 | ORM 默认值 SELECT 数 | 新记录全部字段读回校验 |
| --- | ---: | ---: | ---: | ---: | --- |
| Wodenbase | 925.73 | 11.921 | 4000 | 4000 | 4000 条通过 |
| PostgreSQL | 885.69 | 12.782 | 4000 | 0 | 4000 条通过 |

SQL 计数不包含协议 COMMIT 和连接池探活。Wodenbase 确实每行多一次默认时间回读；本轮强制同步落盘、8 并发条件下吞吐仍与 PostgreSQL 同量级，约 4.5% 的单轮差异不应解释为稳定优势。该补测也不包含采集器的数据源状态更新、告警和远程采集。

补测额外验证了新记录的 `created_at`、`updated_at` 和自增 ID。六个重启校验点仍对应补测之前的数据；测试目录随后每库追加了这 4000 条 ORM 记录。

## 最新值查询

以下均为百万级基表结果，单元格是 **P50 / P95（ms）；成功样本数 n**。

| 查询 | 并发 | Wodenbase | PostgreSQL |
| --- | ---: | --- | --- |
| 单源，按 id 倒序（当前快照路径） | 1 | 0.397 / 0.533；n=7133 | 0.104 / 0.129；n=27743 |
| 单源，按 id 倒序（当前快照路径） | 8 | 1.694 / 2.707；n=13102 | 0.478 / 0.702；n=46950 |
| 单源，按 collected_at/id 倒序 | 1 | 0.220 / 0.376；n=11861 | 0.109 / 0.135；n=26394 |
| 单源，按 collected_at/id 倒序 | 8 | 1.308 / 2.002；n=17234 | 0.489 / 0.733；n=45588 |
| 100 来源批量 LATERAL（当前列表路径） | 1 | 10 s 超时；完成 0，错误 1 | 0.742 / 0.855；n=3867 |
| 100 来源批量 LATERAL（当前列表路径） | 8 | 10 s 超时；完成 0，错误 8 | 3.028 / 4.350；n=7599 |

Wodenbase 的百万级批量路径没有成功计时样本，分别有 1/1 和 8/8 次请求超时；不能把 10 秒当作其成功请求的 P95。十万级同一路径可以返回正确结果，但仅获得 2 个单并发和 8 个并发样本，已达到秒级。

该 LATERAL 查询的 `EXPLAIN` 在 Wodenbase 返回 1054（外层列引用解析错误），已保留诊断；实际 SELECT 的超时由 3024 / maximum statement execution time exceeded 确认。诊断失败没有被当作查询性能结果。

后续已完成[批量最新值根因定位](WODENBASE_LATEST_QUERY_DIAGNOSIS.md)：LATERAL 绑定的整数被包装为 `__TYPED_CONST`，索引常量提取缺少对应处理，导致每个来源全表扫描。1/5/20 来源的实际扫描计数验证了线性重复；本轮没有改写产品查询。

## 历史查询

数据库指标按来源和时间下界过滤、按采集时间倒序；主机指标按主机和时间过滤。1 小时请求返回 60 行，24 小时请求最多返回 1000 行。以下仍为百万级 **P50 / P95（ms）；n**。

| 查询 | 并发 | Wodenbase | PostgreSQL |
| --- | ---: | --- | --- |
| 数据库指标 1 小时 | 1 | 2.127 / 3.958；n=1247 | 0.501 / 0.619；n=5735 |
| 数据库指标 1 小时 | 8 | 10.902 / 12.749；n=2220 | 3.307 / 3.909；n=7168 |
| 数据库指标 24 小时 / limit 1000 | 1 | 26.295 / 32.706；n=108 | 7.274 / 8.150；n=384 |
| 数据库指标 24 小时 / limit 1000 | 8 | 162.480 / 211.377；n=149 | 55.163 / 95.879；n=400 |
| 主机指标 24 小时 / limit 1000 | 1 | 22.418 / 40.470；n=118 | 8.638 / 10.440；n=308 |
| 主机指标 24 小时 / limit 1000 | 8 | 188.436 / 286.119；n=123 | 86.448 / 148.873；n=248 |

这些是数据库侧范围查询，不计 API 层的数据源查找和 `db_status` 分支的二次读取/合并处理；不能直接当作 HTTP 页面响应时间。

### 从十万级到百万级

8 并发 P95（ms）；十万级主机指标为 2.5 万行，百万级主机指标为 25 万行。

| 查询 | Wodenbase 十万级 | PostgreSQL 十万级 | Wodenbase 百万级 | PostgreSQL 百万级 |
| --- | ---: | ---: | ---: | ---: |
| 单源按 id 最新 | 9.737 | 0.634 | 2.707 | 0.702 |
| 单源按时间最新 | 1.341 | 0.633 | 2.002 | 0.733 |
| 100 来源批量最新 | 10006.359 | 4.125 | 10 s 超时 | 4.350 |
| 数据库指标 1 小时 | 11.850 | 3.846 | 12.749 | 3.909 |
| 数据库指标 24 小时 | 156.900 | 97.400 | 211.377 | 95.879 |
| 主机指标 24 小时 | 173.798 | 114.780 | 286.119 | 148.873 |

每阶段执行 ANALYZE，优化器计划可能变化。例如 Wodenbase 按 id 取最新值在十万级使用复合索引 + top-K，百万级转为主键反向扫描，因此延迟没有随行数单调增加。完整 SQL 与计划保存在 JSON 证据中。

## 重启恢复

同一数据集下，各进行一次正常关闭/重启，以及一次没有最终检查点的异常退出/重启。Wodenbase 使用 SIGKILL；PostgreSQL 使用 SIGQUIT immediate shutdown，确保终止本测试集群的子进程。系统文件缓存保留，不代表冷盘恢复或断电测试。

| 数据库 | 正常重启 SQL 可用 s | 随后首个指标查询 s | 异常恢复 SQL 可用 s | 随后首个指标查询 s | 异常恢复索引回退/重建 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Wodenbase | 0.0659 | 0.0083 | 1.9926 | 0.0091 | 5 / 5 |
| PostgreSQL | 0.1169 | 0.0175 | 0.2709 | 0.0083 | 0 / 0 |

SQL 可用时间从创建服务进程到 SELECT 1 成功；首查另计新连接池首次实际指标读取。每项恢复仅一轮，轮询间隔约 50 ms，不能据此给出恢复 P95。恢复后的全量客户端校验耗时约几十秒，未混入数据库就绪时间。ORM 补测在异常恢复后的再次正常启动中，Wodenbase 就绪耗时为 0.891 s、PostgreSQL 为 0.119 s；残留 WAL/检查点状态不同，单次正常启动数字不能视为稳定上限。

Wodenbase 正常重启没有空索引缺失日志；异常恢复出现 5 个索引结构 WAL 重放校验失败后回退重建，这与上一轮“未使用空索引首次创建”是不同路径。本次重建完成后业务摘要一致，但依赖重建的恢复行为仍需继续覆盖更长 WAL、冷盘和存储故障。

## 数据正确性

| 检查点 | 数据库指标行数 | 主机指标行数 | 两边分别对预期 / 跨库摘要 |
| --- | ---: | ---: | --- |
| 固定事务写入完成、重启前 | 1,012,000 | 254,000 | 全部一致 |
| 正常重启后 | 1,012,000 | 254,000 | 全部一致 |
| 再追加 10,000 行热数据、异常恢复后 | 1,022,000 | 254,000 | 全部一致 |

每行对确定性的业务字段计算 SHA-256，再比较行数、指纹异或与模和，允许四并发提交顺序不同。字段包含主键、来源/主机 ID、指标类型、采集时间（微秒）、JSON 全部内容，以及主机的三个 DECIMAL 指标。JSON 数值和时区表示先做语义规范化。`created_at`、`updated_at` 属于两边不同的实际写入时钟，不纳入跨库摘要；本轮没有对它们另做逐行恢复校验。

异常退出前故意保留一次未提交插入和对原第 1 行的修改。恢复后全量摘要仍与已确认提交集合一致，未检出已确认提交丢失或未提交业务数据外泄。两边恢复后均拒绝重复复合主键，并成功提交、读取一条新记录。

恢复后另外抽样检查最新值和历史索引查询：Wodenbase 每次 50 项、PostgreSQL 每次 51 项均通过。Wodenbase 已超时的批量最新路径被明确跳过，没有计入正确性通过项；该路径在百万级仍不可用。

项目回归：400 passed、6 skipped（真实数据库验收默认需要显式 URL，其余为原有跳过项）；本轮真实数据库验证由此脚本独立执行。

## 对迁移决策的影响

后续已完成[其余性能差距的分项诊断](WODENBASE_OTHER_PERFORMANCE_DIAGNOSIS.md)：区分小 LIMIT 批量回表、历史 IndexMerge、行物化/协议、客户端装载开销与异常恢复重建。诊断中位数不替换本页的原始 P95。

1. 写入和已测恢复的数据正确性支持继续开展 PoC。
2. 当前数据库更换没有显示单行事务吞吐收益；PostgreSQL 在本轮读取负载下整体更快。
3. 迁移前应先处理批量最新值 LATERAL 路径，核对历史查询索引/计划，并对恢复中的索引重放回退继续验证。不要用关闭启动校验来掩盖恢复问题。
4. 这是单机单轮、暖缓存、固定较小 JSON、闭环并发 1/8 的应用存储路径测试，不是数据库内核峰值或生产容量认证；大 JSON、长期删除/膨胀、混合读写、TimescaleDB 压缩/保留、复制和实际断电属于后续范围。

## 复现与原始记录

脚本：[benchmark_metric_stores.py](../scripts/benchmark_metric_stores.py)。需要同一 Wodenbase release 构建、Homebrew PostgreSQL 18 工具，以及项目 Python 依赖。该配置使用 macOS 的 fullfsync/fsync_writethrough。

```bash
.venv/bin/python scripts/benchmark_metric_stores.py \
  --wodenbase-binary /tmp/dbclaw-wodenbase-poc/target/release/wodenbase \
  --work-dir /tmp/dbclaw-metric-benchmark-new \
  --datasource-rows 1000000 --host-rows 250000 \
  --batch 500 --query-seconds 3 --write-rows 4000 --hot-rows 10000
```

`--work-dir` 必须不存在，18768/18769 端口须空闲。脚本建立独立集群，仅停止自己创建的服务，测试结束已停止两边进程。原业务数据库和项目 `.env` 没有被改写。

- [汇总 JSON 证据](evidence/metric-store-benchmark-million.json)：全部 SQL、计划、参数、延迟摘要、二进制 SHA-256、DDL、源文件哈希及六个跨库校验点。
- 本机完整目录：`/tmp/dbclaw-metric-benchmark-million-v2/`，保留数据、每库 `report.json`、原始延迟 `latencies.jsonl`、正常/异常恢复日志和 `acknowledged_ids.json`。
- [ORM 补测脚本](../scripts/benchmark_metric_orm.py)：主测试完成后执行 `.venv/bin/python scripts/benchmark_metric_orm.py --benchmark-dir /tmp/dbclaw-metric-benchmark-new`。原始延迟和计数在每库 `orm_insert_report.json`，本机日志为 `/tmp/dbclaw-metric-benchmark-orm.log`。
- 本机主日志：`/tmp/dbclaw-metric-benchmark-million-v2.log`；回归日志：`/tmp/dbclaw-metric-benchmark-regression.log`。
- 完成的正式结果使用 `million-v2`。先前调试构建、小规模工具试跑及因 EXPLAIN 诊断失败中止的尝试均不纳入这些性能结果。
