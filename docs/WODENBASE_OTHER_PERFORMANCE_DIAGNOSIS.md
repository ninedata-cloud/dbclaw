# Wodenbase 其余性能差距的原因

日期：2026-12-09。固定提交和 release 构建与[百万级对比](METRIC_STORE_BENCHMARK.md)一致。以下通过执行计划、实际工作量、投影/索引 A/B、客户端剖析和百万行克隆写入区分原因。

后续指定新构建的主负载及 LATERAL 修复验证见[8cdc2355 复测](METRIC_STORE_RETEST_8CDC2355.md)；本页底层剖析针对旧 a17ae15，不将其函数级结论自动外推到新构建。

本页的诊断耗时是单来源、暖缓存的少量中位数，不是上一轮轮换 100 个来源、并发 1/8 的 P95。测试库已包含写入和 ORM 补测数据，数据库指标现有 1,026,001 行；时间下界相对当前最大采集时间计算。因此不使用这里的绝对时间替换原压测结果。

## 结论概览

| 项目 | 已有直接证据的原因 | 能解决什么 |
| --- | --- | --- |
| 按 id 取单源最新 | 主键反向扫描 + 残余过滤；Wodenbase 候选窗口按 8 倍增长，明显多取行 | 匹配过滤和排序的索引，或明确选择采集时间语义 |
| 数据库指标历史 | 缺少 metric_type 条件；本轮 Wodenbase 选全局时间扫描或两索引交集，再排序 | 类型已知则补条件；跨类型历史考虑专用索引，并维护统计信息 |
| 主机历史/大量返回行 | 计划正确仍有堆行物化、JSONB 验证、文本协议和 Python 日期/行包转换成本 | 按需投影、覆盖读取；内核与驱动需要分别优化 |
| 批量装载 | 客户端编译/编码/摘要很重；原生写入还受多索引维护、页分裂和通用插入路径影响 | 预编译/批量接口；针对实际事务和主键形状优化，不能直接套用简单自增表跑分 |
| 异常恢复 | WAL 索引结构校验失败后，额外重建五个索引 | 修复/减少结构重放回退；单纯调整查询索引不能解决 |

当前证据不足以把所有剩余差距归一成一个函数、某个锁或“Rust 比 C 慢”。下文区分已验证的机制与仍然合并在一起的成本。

## 1. 按 id 取最新：小 LIMIT 被批量回表过度放大

当前查询形状为 `WHERE datasource_id=18 AND metric_type='db_status' ORDER BY id DESC LIMIT 1`。两边都选择主键反向扫描，再检查来源和类型；已有 `(datasource_id, metric_type, collected_at, id)` 索引不直接匹配这里的 id 排序。

诊断的实际计划显示：

- PostgreSQL 去掉 83 个不匹配候选，输出第 84 个后结束。
- Wodenbase 索引候选为 585 个，回表计数 586（包含最终投影读取），最后仅输出 1 行；峰值候选窗口 512。
- `1 + 8 + 64 + 512 = 585` 正好对应 [`grow_row_goal_window`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/engine/executor/vec/index_scan.rs#L1033) 的窗口增长规则。批量回表利于吞吐，但在稀疏过滤、很小 LIMIT 下会多取数据。

临时创建 `(datasource_id, metric_type, id DESC)` 后，同一结果只需 1 个候选、1 次堆行读取，原生客户端耗时从 **0.255 ms 降到 0.140 ms**。按采集时间走现有最新值索引时也是 1 个候选、1 行读取，约 0.120 ms。

这证明了额外回表是可消除的开销。匹配索引后仍有几十微秒级固定差距；本次未把它唯一拆成解析、调度、协议的各自百分比。EXPLAIN ANALYZE 本身的采样开销也不同，不能用两边的服务端时间直接相减获得驱动时间。

业务上需区分“最后插入”与“采集时间最新”。前者可以考虑匹配 id 排序的索引，后者可以复用时间索引；不能为了性能悄悄改变语义。

## 2. 数据库指标历史：索引条件不完整和昂贵的交集路径

历史查询没有限定 `metric_type`，而已有索引是 `(datasource_id, metric_type, collected_at)`。中间列存在空缺。

PostgreSQL 的实际 Index Cond 同时包含来源和时间，在一个复合索引上输出所需行号。本次计划记录 `Index Searches=2`；PostgreSQL 18 的多列 B-tree 可以在缺少中间列条件时仍在索引内检查后续条件，并可使用 skip scan，见[官方说明](https://www.postgresql.org/docs/18/indexes-multicolumn.html)。这里不把输出行数等同于它内部只访问了那么多索引项。

### 1 小时范围

Wodenbase 使用全局 `collected_at` 索引，实际访问 **4901 个索引项、4901 个堆候选，仅输出 49 行**。PostgreSQL 用来源和时间复合条件输出 49 行。

临时增加 `(datasource_id, collected_at DESC, id DESC)` 并强制使用时，Wodenbase 降到 **49 个索引项、49 个堆行**，耗时约 **0.961 → 0.607 ms**。

这里还观察到估算失真：原计划预估范围行数为 0，实际不是 0。新写入已经把时间范围推进到上次全表统计之后；仅创建新索引时，默认计划仍选全局时间索引。`ANALYZE` 后才默认选择新索引，约 0.647 ms。说明需要同时验证统计信息和计划，不能把“索引已经创建”当作“查询已经使用”。这个现象与新增时间范围不在旧直方图内一致；本次没有穷尽每条选择率估算规则。

### 24 小时范围

Wodenbase 本轮计划是两个 B-tree 分支的 IndexMerge：

```text
两个索引共 153,161 个候选行号
  → 物化、排序/去重、求交
  → 1,429 个堆行
  → Top-K
  → 返回 1,000 行
```

[`execute_index_merge_row_ids_inner`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/engine/executor/select/plan/scan.rs#L4997)会先取出各分支行号、排序，再求交；[`IndexMergeBatchStream`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/engine/executor/select/vec_bridge/scan.rs#L2810)等行号集合完成后才建立堆读取源。LIMIT 不能像有序范围索引那样直接取够 1000 行就结束。

直接对照：

| 同为 1000 行结果 | 实际索引候选数 | 原生客户端中位数 |
| --- | ---: | ---: |
| 原查询，索引交集 + Top-K | 153,161 | 12.853 ms |
| 已知类型，补 `metric_type='db_status'` | 1,000 | 约 7 ms |
| 新来源/时间索引 | 1,000 | 7.169 ms |
| 移除临时索引后 | 153,161 | 12.801 ms |

结果相同，撤销索引后慢路径恢复，说明改进来自访问路径，而不是仅仅因为建索引把缓存预热了。本次样本全为 db_status，所以补类型条件不改变结果；生产里的跨类型查询不能直接套用这个条件。

## 3. 主机历史：正确索引以后，仍有行物化和协议成本

Wodenbase 已使用 `(host_id, collected_at)` 索引，取 1000 行，不存在上面的十五万行号交集问题。诊断中的缓存命中率为 100%，本轮读取差距不能主要归因于物理磁盘读取。

| 1000 行投影 | Wodenbase 原生驱动 fetch | PostgreSQL 原生驱动 fetch |
| --- | ---: | ---: |
| 全部列，含 JSON | 约 8–9 ms | 约 4–5 ms |
| 保留其他列、去掉 JSON | 约 6 ms | 约 2–3 ms |
| 只取 host_id、collected_at，覆盖读取 | 约 3 ms | 约 0.5 ms |

这是多个成本叠加：

1. Wodenbase 从堆中解码投影 JSON 时，[`OP_VAR_JSON`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/row_codec.rs#L4372)明确调用递归结构验证。服务端 CPU 采样中看到了堆解码和 `JsonbRef::validate`。覆盖读取减少了这部分工作，但也改变了回表量，不能把全部收益算成 JSON 验证成本。
2. 当前 aiomysql/PyMySQL 文本协议路径逐行拆包，DATETIME 会进行 Python 正则和字段转换；主机快照每行含三个时间字段。客户端剖析明确出现 `_read_row_from_packet`、`convert_datetime`、长度编码字符串等热点；asyncpg 的主要读取路径在 C 扩展中。
3. 返回全量 JSON 也增加服务端格式化和传输。把取到的原生 JSON 字符串交给同一个 Python `json.loads` 后，两边 1000 行都约 3 ms，因此这一步本身不是相对差距的主要来源。

反例同样保留：MySQL C 客户端 CLI 的同文本查询均摊约 11.8 ms，没有比 aiomysql 明显更快。CLI 的输出路径并不等价于 Python 类型物化；这项结果不支持“仅换客户端就能解决”的结论。Wodenbase SQL PREPARE 的点查也没有改善本次路径，不把 prepared 当作已验证的读优化。

可以优先减少无用列、避免只为画图返回整份 JSON。内核侧可调查验证/复制是否重复、谓词先行解码和小结果集的低开销执行路径；不能直接通过删除完整性校验来换性能。

## 4. 批量装载：工具成本和原生写入路径必须分开

原压测吞吐包含数据生成、SQLAlchemy 编译、参数处理和摘要。离线 CPU 探针每批 500 行的工作量约为：

- 两边的数据摘要约 8 ms；
- MySQL 方言 SQL 编译约 8–9 ms，再加约 4 ms 字面量转义/拼接；
- PostgreSQL 方言编译约 13–14 ms；
- 其他生成、语句构造、JSON 参数处理再占数毫秒。

因此原装载吞吐不是数据库内核峰值，也不能从单轮约两成差距推导出某个内核函数慢两成。

进一步分别克隆了 100 万行及全部原索引，4 并发、每批 500 行，每阶段插入 1 万行。表和新增记录验证后删除，原表未写入。以下是诊断中位范围内的吞吐，不替换原压测：

| 输入路径 | Wodenbase 条/秒 | PostgreSQL 条/秒 |
| --- | ---: | ---: |
| Core 构造/编译，去掉每行摘要，A/B/A 两端 | 26,600–26,700 | 23,000–23,700 |
| 预编译模板，参数仍在计时内处理 | 56,400 | 79,100 |
| 参数/SQL 提前准备好，仅计请求、执行、提交 | 87,300 | 99,000 |

顺序、缓存和仅 20 批样本会影响绝对数值；不能把它当成稳定峰值。它明确说明客户端工作能遮蔽甚至改变整体排序。MySQL 文本参数处理是一项可测开销，但预处理以后仍有服务端/协议差距。

独立的纯数据库 `INSERT ... SELECT` 克隆不向 Python 返回百万行数据：两轮未采样耗时 Wodenbase 约 26–27 秒，PostgreSQL 约 7.5 秒。这是另一种单大事务负载，不能与 500 行批量提交的比例混用，但证明差距并不全在 Python。Wodenbase 服务端采样捕获了：

```text
execute_insert_from_select_stream
  → dispatch_insert_chunk → execute_insert_values
  → insert_rows_detailed_with_hints
  → insert_index_batches_deferred_for_rows
  → IndexFile::insert_entries_logged / insert_entries_with_lsn
  → split_leaf、索引页处理
```

当前模式进入通用插入路径。源码 [`can_use_autoinc_fast_insert`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/engine/executor/insert.rs#L801)要求 autocommit、非显式事务、唯一索引只有自增列，且 INSERT 不显式提供自增值。我们的事务写入以及复合主键 `(id,collected_at)` 不满足这些条件。INSERT SELECT 的并行门槛还排除显式事务、列列表和唯一索引等形状。

所以可定位的内核优化方向是通用事务下的多索引增量维护、页分裂、约束/行锁记账和批量 sink；不能直接沿用其简单自增表快路径成绩。这些路径中索引维护是明确热点；本次没有证明锁竞争是主因，也没有把剩余请求路径差距唯一分摊到某一个函数。

补充：原先单行事务写入和实际 ORM 写入都处于同量级。MySQL 多一次默认时间回读虽确实存在，在本轮同步提交条件下并没有形成显著吞吐劣势。

## 5. 异常恢复：比 PostgreSQL 多做了整表索引重建

原记录中 PostgreSQL 正常 WAL redo 完成，redo 日志耗时约 0.01 秒，SQL 总就绪时间约 0.27 秒。Wodenbase 的五个索引分别遇到 `child page out of range` / `next_leaf points outside file`，SQL 总就绪约 1.99 秒。

代码链条是：

1. [`open_for_recovery_with_buffer_pool`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/btree.rs#L3481)在应用逻辑索引日志之前检查磁盘上的树和空闲页链。它明确说明，逻辑 redo 不能在未完成的分裂/合并结构上安全运行。
2. [`recovery.rs`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/recovery.rs#L1590)遇到这类存储错误，留下重建标记、停止对该索引继续 redo。
3. 启动验证从已恢复的 heap 重新构建该表的索引，才允许 SQL 服务就绪。

额外工作因此随整张百万行表和五个索引增长，而不只随最后 1 万条热写入增长。正常重启没有这类回退，本轮就绪仅约 0.066 秒，说明不是所有启动都慢。

之前全量业务字段验证已证明这次回退后的结果正确；这不意味着结构重放问题不值得修。引起每种磁盘中间态的确切并发/刷盘序列尚未穷尽，不能把“回退保证当前案例恢复”说成所有故障的可靠性保证。

## 优先级和实施边界

建议顺序：先修 LATERAL 常量边界缺口，再按真实查询语义处理历史索引/统计信息和小 LIMIT 的回表窗口，随后优化行物化与协议路径；恢复中的结构重放回退单独作为可靠性课题处理。

不要一次性把实验索引全部加到生产：更多索引会增加写入维护成本。先确定历史是否固定 metric_type，最新值究竟按 id 还是采集时间，再选择索引组合，并回测写入。

本轮没有改动产品查询或 Wodenbase 源码。实验索引均已删除、克隆命名空间已移除；原指标表行数仍为数据库指标 1,026,001、主机指标 254,000。

## 证据与复现

- [结构化证据](evidence/wodenbase-other-performance-diagnosis.json)：计划、运行时索引/堆工作量、投影对照、客户端剖析、写入 A/B/A 和清理检查。
- [读取诊断脚本](../scripts/diagnose_metric_performance.py)：`--benchmark-dir /tmp/dbclaw-metric-benchmark-million-v2`。
- [克隆批量诊断脚本](../scripts/diagnose_metric_bulk.py)：相同参数；加 `--profile-clone --engines wodenbase` 可采样克隆流程，带采样结果不用于未采样吞吐比较。
- 原始记录位于 `/tmp/dbclaw-metric-benchmark-million-v2/`：`other_performance_*.json`、`other_client_*.prof`、`other_host_cpu_sample.txt`、`bulk_diagnosis_unprofiled.json`、`bulk_clone_cpu_sample.txt`。
- 这两个工具只接受已有的独立临时压测目录，会建立并移除实验索引/克隆。它们不是对业务库直接执行的运维脚本。
