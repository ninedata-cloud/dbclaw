# 新版 100 来源最新值查询：剩余瓶颈定位

日期：2026-12-09。对应 [8cdc2355 百万级复测](METRIC_STORE_RETEST_8CDC2355.md)中 8 并发 P95 189.508 / 3.531 ms，即 Wodenbase 比 PG 慢约 53.7 倍的查询。

2026-12-10 后续：[最新构建复测](WODENBASE_LATEST_RETEST_F27DC78F.md)已验证每请求编译从 100 次降到 1 次，8 并发 P95 的本轮 WB/PG 比值约为 1.94。本文保留为旧构建的历史诊断。

**已定位到三个相互放大的开销：LATERAL 每来源重新规划和编译；规划时重复探测 Zone Map 元数据；元数据临时空间的密集预算记账在并发下放大。** 最新值索引已经生效，当前主因不再是每来源扫描百万指标。

只做诊断，没有修改 Wodenbase 引擎、业务查询或 PostgreSQL 支持。`NO_ZONE_MAP` 是本轮的 SQL 对照变量，还没有加入应用。

## 构建、数据与测量方法

- 使用指定二进制的不可变快照 `/tmp/mydb/dbclaw-retest-8cdc2355/wodenbase`。结束时再次核对用户原文件，两者 SHA-256 均为 `ac6bc67a054fc00b72b1a464e94c2a27bd8189dbff8453909b67d461a02979a5`；未重新编译。观测源码仍为 `8cdc2355a6a4088ffc2d19a6e60305e9095df1cd`，核心源码没有本轮改动。
- 复用上一轮隔离数据：100 来源，1,026,001 条数据库指标；未写入指标、未增删索引、未修改全局配置。机器、端口和持久化配置沿用前轮。进程重启保留系统文件缓存。
- 基线直接从 `Benchmark.queries()['latest_batch']` 编译，保持 SQLAlchemy 原查询的限定名、JSON 路径、排序和 LIMIT；另外用同一 SQL 做原始 aiomysql 对照。
- 每项先预热。连续负载每轮至少 3 秒；Zone Map 对照交替运行三轮，分别测并发 1/8。每次返回的全部 100 行、CPU/QPS/连接数三字段都与逐来源最新值 oracle 比对。
- CPU 栈另开连续负载采样，使用 macOS `sample <pid> 3 1`。采样负载与干净延迟测量分开。下文栈比例是查询线程的栈观测占比，包含线程调度/等待，**不是精确 CPU 时间占比**；已排除无关空闲线程。嵌套调用只在互斥桶中计算一次。
- `select_operator_compiles`、`select_compiled_plan_hits` 是引擎全局计数。该隔离实例没有其他业务流量。连续两次读取计数本身增量为零。`Handler_read_rnd_next` 是会话计数，跨连接负载中的零值不能用来断言没有外层扫描。

原始报告、SQL、计数和采样摘要见 [JSON 证据](evidence/wodenbase-latest-remaining-bottlenecks.json)。完整原始栈保留在临时实验目录。

## 1. 每请求仍重新编译 100 个叶子查询

预热后的原查询连续执行 30 次：

| 计数 | 总增量 | 每次请求 |
| --- | ---: | ---: |
| select_operator_compiles | 3,000 | **100** |
| select_compiled_plan_hits | 30 | 1 |
| Handler_read_rnd_next | 3,000 | 100 |
| Innodb_rows_read | 6,000 | 200 |

外层来源扫描可以命中缓存；100 个指标叶子仍逐个重新编译。总业务行读取与外层 100 来源、内层 100 最新指标相符，并没有重新退化为百万行扫描。单独重复执行预热后的字面量点查 30 次，编译增量为 0，缓存命中为 30。

源码路径如下（位置对应上述提交）：

1. `src/engine/executor/select/mod.rs:1371` 的 `nested_loop_lateral_join` 对每个 left row 调用 `materialize_lateral_join_source_for_row`。只有无 FROM、无筛选/排序/LIMIT 的纯标量 SELECT 能进入编译一次的快捷路径，本查询不满足。
2. `select/mod.rs:1226` 调用 `eval::bind_correlated_subquery_tree`；`select/eval.rs:4070` 克隆查询 AST，并按当前来源绑定相关值。
3. `src/engine/executor/dispatch/setop.rs:3650` 再次克隆子查询，交回通用 SELECT 路径。
4. `select/mod.rs:3936–4065` 的查询 hint 只能取一次；嵌套叶子没有独立可复用的参数化计划 hint，进入无 hint 分支，重新 `plan_prepared_physical_select`、`CompiledSelectPlan::new`、编译算子再执行。

因此本质是 **100 次“绑定 AST → 规划 → 编译 → 执行一次”**。PG 则是一棵 Nested Loop 参数化计划，内层 Limit / Index Scan 重扫 100 次。本轮暖缓存 PG EXPLAIN ANALYZE 的规划约 0.063–0.070 ms、执行约 0.330–0.331 ms，Index Scan `Actual Loops=100`、每圈 1 行、100 次 Index Searches。该服务器执行时间不与客户端 P95 直接相除。

## 2. 重复规划中最昂贵的是未被选中的 Zone Map 备选路径

原查询采样得到以下互斥分解：

| 查询线程栈所在阶段 | 并发 1，n=2,016 | 并发 8，n=8,712 |
| --- | ---: | ---: |
| 规划中的 Zone Map 成本估计 | **49.9%** | **81.9%** |
| 其他物理规划 | 22.1% | 6.9% |
| 已编译计划执行（包含执行时管线构建） | 12.5% | 5.2% |
| 其他查询工作 | 15.5% | 6.0% |

关键调用链：

```text
materialize_lateral_join_source_for_row
  execute_select_inner
    plan_prepared_physical_select::build
      choose_scan_for_source → choose_scan
        Database::zone_map_cost_estimate_inner
          ZoneMap::visit_matches
            summary::Reader::probe_batch / probe_leaf_mask
              PageFile::visit → decode_bounds / comparison_decision
```

`src/planner.rs:13506` 开始比较 Zone Map 候选。虽然已有 B-tree 候选，当前成本下界仍允许进入 `zone_map_cost_details`，读取和解码元数据后比较成本。`storage/core/zone_map.rs:9326` 的完整估算会遍历采样 zone。最终叶子仍选择 `idx_datasource_metric_latest_lookup`，这些元数据工作没有变成实际获胜的扫描路径。

这一开销不能从最终 EXPLAIN 的 “Backward index scan” 看出来：EXPLAIN 显示最终计划，未展示为排除其他候选付出的全部规划工作。字面量叶子在有/无提示时的 TREE 均为 `Limit 1 → Index range scan`，cost=1.62、rows=1；LATERAL 实际行读取计数和结果也保持一致。

## 3. Zone Map 的细粒度内存预算记账放大并发成本

`storage/core/zone_map_page/summary.rs:473` 在每个叶窗口创建 `ZoneScratchLease`，对每个读取的 bounds 调用 `lease.reserve(value.len()*4)`。`zone_map.rs:1465` 将 reserve/grow 交给通用受控内存预算；`mem_budget.rs:388` 路径更新全局受控内存、分类计数和进程 headroom。增长也会记录分配活动。

从 `performance_schema.memory_summary_global_by_event_name` 读取 `memory/wodenbase/storage_scratch`，预热后每种执行 10 次，按请求平均：

| StorageScratch 统计 | 原查询 | 内层 NO_ZONE_MAP |
| --- | ---: | ---: |
| COUNT_ALLOC 增量 | **119,900** | **100** |
| COUNT_FREE 增量 | 6,500 | 100 |
| 累计记账申请字节 | 140,791,200 | 800 |
| 累计释放字节 | 140,791,200 | 800 |

连续 `SELECT 1` 控制为零增量。这里的 COUNT_ALLOC **包括已有预算 lease 的增长，不等于 malloc 次数**；累计申请约 134 MiB 也不等于峰值驻留内存。申请/释放字节相等，本项没有显示内存泄漏。

8 并发原查询中，`charge_controlled_once` 调用子树占 **44.0%** 的查询线程栈，`try_reserve_process_headroom` 为其中约 7.8%；无 Zone Map 对照分别降到约 0.3% 和接近零。源码包含共享原子加减、CAS 以及预算活动记录，结合对照说明预算热路径是并发放大的重要来源。

这不能精确证明每个 CAS 的失败次数或某一条 cache line 的硬件争用；没有硬件计数器数据。查询栈中仅 11/8,712 个观测落在所检测的 OS mutex/rwlock 等待函数，证据不支持把主要问题笼统归为数据库大锁等待。也不能通过取消预算检查解决：应降低申请频次、复用已获准空间，并保留资源约束。

## 控制实验：仅跳过内层 Zone Map 候选

基线与对照返回列、过滤条件、排序、LIMIT 完全相同，仅在内层 SELECT 加：

```sql
SELECT /*+ NO_ZONE_MAP(datasource_metric) */ ...
```

以下均为原始驱动端到端测量，未开 CPU 采样；每格为 **P50 / P95 ms**：

| 并发 / 轮次 | 原查询 | NO_ZONE_MAP |
| --- | ---: | ---: |
| 1 / 1 | 17.500 / 18.189 | 8.620 / 9.833 |
| 1 / 2 | 18.083 / 23.377 | 8.460 / 10.934 |
| 1 / 3 | 17.606 / 18.878 | 8.601 / 10.259 |
| 8 / 1 | 125.969 / 159.056 | 18.133 / 23.802 |
| 8 / 2 | 130.212 / 153.519 | 18.919 / 25.330 |
| 8 / 3 | 132.855 / 166.807 | 20.611 / 35.054 |

8 并发吞吐由约 61–64 请求/秒增到 338–419 请求/秒。中位数改善约 6.4–6.9 倍，P95 改善约 4.8–6.7 倍；尾延迟有系统噪声，不能承诺固定倍数。提示前后仍均为每请求编译 100 次、读取计数 200 行；变化主要来自减少规划元数据和相关记账工作。

提示后再采样，Zone Map 估计子树消失：其他规划仍占约 40.6–40.8%，执行占约 26.3–28.5%，其余约 30.7–33.1%。`NativeVecCompiler::compile` 子树仍约 13%，说明重复构建内层执行管线也是后续可优化的成本。**提示只去掉一个昂贵候选，没有解决每来源重新规划/编译。**

## 已排除或降级的解释

- **SQLAlchemy/网络为主要瓶颈：不支持。** 同一基线 SQL 的 raw / Core 单并发中位数为 17.858 / 18.391 ms；8 并发为 130.859 / 142.490 ms。绕过 SQLAlchemy 没有改变数量级。100 个内层调用发生在服务端，不是 100 次客户端往返。
- **JSON_EXTRACT 是最主要瓶颈：不支持。** 原 id-only 对照约 6.43 ms，JSON 版本约 17.46 ms，但这同时改变了 covering/回表及规划候选，不能把差值全算作 JSON 解析。跳过 Zone Map 后，保留 JSON 的查询仍显著变快；id-only 为约 6.24 ms。JSON 移到 LATERAL 外侧仍约 16.72 ms，也没有解决问题。
- **来源表太宽是主因：不支持。** 外层改成只输出 id 的派生表，100 来源中位数约 17.46 ms，仍接近完整基线。该路径确有物化/字段复制开销，但不能解释主要差距。
- **绑定相关值本身最昂贵：不支持。** 把内层固定为来源 1，仍声明 LATERAL，并校验各来源返回同一值，仍约 16.33 ms；它仍反复进入通用执行器。纯标量 LATERAL 快捷路径为约 1.13 ms，但没有指标读取，不能当等价替代。
- **别名导致额外 5 倍开销：本轮未复现。** 预热后完整限定名基线约 18.56 ms、d/m 别名版约 17.79 ms。此前一次约 90.9 ms 的别名诊断不能作为稳定别名差异；本轮也出现数十毫秒离群值。

## 优化顺序与验收标准

1. **将该类 LATERAL 降为可复用的参数化内层计划。** 外层值绑定到执行参数槽，按来源 rescan；复用计划、表达式和索引访问管线。不要直接让子查询继承外层 cache key：源码的一次性 hint 设计正是为了防止不同 AST 错用计划。仍需检查类型/NULL/排序/相关作用域、事务可见性，以及 schema/index/stats 依赖与失效。
2. **降低已知廉价索引路径的候选探索成本。** 完善 Zone Map 分支下界及规划工作预算，计入元数据解码/临时空间成本，或在安全依赖下复用估计；不能针对本查询硬编码跳过，也不能宣称 Zone Map 在其他负载没有价值。NO_ZONE_MAP 可作为当前可测的局部缓解，通用引擎修复优先解决每来源重复工作。
3. **将元数据窗口的 scratch 预算申请批量化/复用。** 避免逐 bounds 小额 grow，复用有界、已获准的空间，减少共享原子记账频次，保留失败、取消和释放语义。

修复验收应同时看到：100 来源结果全字段一致；最新值索引继续生效；编译次数从每请求 100 次降为可复用常数级；Zone Map 估计不再按 100 来源重复热点化；StorageScratch 记账量明显下降；并发 1/8 延迟和吞吐共同改善。还要覆盖变更统计/索引、不同绑定值/类型/NULL 和并发写入，不能只让本轮暖缓存 SQL 变快。

## 复现

```bash
.venv/bin/python scripts/profile_latest_remaining.py \
  --benchmark-dir /tmp/mydb/dbclaw-retest-8cdc2355/dbclaw-metric-benchmark-latest

.venv/bin/python scripts/profile_latest_remaining.py \
  --benchmark-dir /tmp/mydb/dbclaw-retest-8cdc2355/dbclaw-metric-benchmark-latest \
  --zone-control

.venv/bin/python scripts/profile_latest_remaining.py \
  --benchmark-dir /tmp/mydb/dbclaw-retest-8cdc2355/dbclaw-metric-benchmark-latest \
  --inspect-only
```

脚本只启动/关闭上述已完成实验的自有实例，校验快照身份并使用读取查询。实验结束两个实例均已停止。本轮没有重跑事务写入/异常恢复、HTTP 或完整应用回归；这些不属于本次定位范围。
