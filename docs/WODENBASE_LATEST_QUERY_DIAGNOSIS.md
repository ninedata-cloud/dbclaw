# Wodenbase 批量最新值查询慢的根因

日期：2026-12-09。固定提交 `a17ae15a96384f350591b253378c681888dbf895`、同一 release 构建。继续使用上一轮百万级独立测试库；ORM 补测后 `datasource_metric` 有 1,026,001 行。

后续已使用用户提供的 8cdc2355 构建[重新验证](METRIC_STORE_RETEST_8CDC2355.md)：本页的带类型常量索引边界问题已修复，100 来源不再重复全扫；原始证据继续作为旧构建快照保留。

## 结论

确认是当前 Wodenbase 优化器对 LATERAL 外层绑定值的处理缺口：外层整数被包成 `__TYPED_CONST`，但索引约束提取器不能从这种表达式取得常量，丢掉 `datasource_id` 的等值索引边界。

已有的 `(datasource_id, metric_type, collected_at DESC, id DESC)` 索引仍正常。普通整数查询能一次定位最新行；LATERAL 内的等价条件却退化为全表扫描和 Top-K，每个来源重新扫一遍指标表。100 个来源理论上累积约 1.026 亿次顺序行扫描，解释了 10 秒超时。

JSON 数据读取/解码会进一步放大成本，但缺失的索引边界是主要原因。单独把 JSON 提取移到外层无法恢复索引访问。

## 原查询原本应该怎样执行

```sql
SELECT d.id, x.cpu_usage, x.qps, x.connections_active
FROM datasource d
JOIN LATERAL (
  SELECT JSON_EXTRACT(m.data, '$.cpu_usage') AS cpu_usage,
         JSON_EXTRACT(m.data, '$.qps') AS qps,
         JSON_EXTRACT(m.data, '$.connections_active') AS connections_active
  FROM datasource_metric m
  WHERE m.datasource_id = d.id AND m.metric_type = 'db_status'
  ORDER BY m.collected_at DESC, m.id DESC
  LIMIT 1
) x ON true
WHERE d.is_deleted = false;
```

理想执行方式是扫描 100 个来源，然后每个来源做一次复合索引查找，取到 1 行立即结束。

PostgreSQL 的实际 `EXPLAIN ANALYZE` 正是这个形状：

```text
Nested Loop                 actual rows=100 loops=1
  Seq Scan datasource
  Limit                     actual rows=1   loops=100
    Index Scan idx_datasource_metric_latest_lookup
      actual rows=1 loops=100
      Index Cond: datasource_id = d.id AND metric_type = 'db_status'
```

这里的 `rows=1` 指每次索引扫描输出行数，不是 B-tree 内部只访问一个页面。两次诊断执行的服务端 Execution Time 为 11.165 ms 和 0.475 ms；它们与上轮客户端 P95 的计时口径不同，不能混用。

## 可复现实测

以下均是同一 Wodenbase 库、同一索引、正确结果的对照。毫秒为本次诊断的客户端耗时；重复 3/5 次的用中位数，其余为一次诊断观测，不作为新的 P95 压测结果。

| 改变的条件/形状 | 耗时 ms | 顺序扫描行数 | 结果 |
| --- | ---: | ---: | --- |
| 单源 `datasource_id = 1` | 0.325 | 0 | 复合索引反向范围扫描 |
| 仅换成 `datasource_id = __TYPED_CONST(1, ...)` | 170.582 | 1,026,001 | `type=ALL`，无选用索引，Parallel Scan + Top-K |
| 带类型条件再加 `AND datasource_id = 1` | 0.286 | 0 | 恢复复合索引扫描 |
| LATERAL，1 个来源 | 122.795 | 1,026,001 | 返回正确 |
| LATERAL，5 个来源 | 591.777 | 5,130,005 | 返回正确 |
| LATERAL，20 个来源 | 2471.213 | 20,520,020 | 返回正确 |
| LATERAL，1 个来源，内层再加相同整数条件 | 1.176 | 0 | 恢复索引访问 |
| LATERAL，20 个来源，只返回指标 id | 615.082 | 20,520,020 | 去掉 JSON 仍重复扫描 |
| LATERAL，20 个来源，JSON 提取移到外层 | 2605.904 | 20,520,020 | 没有恢复索引访问 |
| 100 个普通整数索引查询用 UNION ALL 合并 | 67.296 | 0 | 100 行与逐来源基准结果一致 |

顺序扫描计数取自同一会话 `Handler_read_rnd_next` 的前后差值。普通索引路径的计数为 0 表示没有顺序扫描，不表示没有任何索引页面或元数据访问。

为避免外层 WHERE 是否提前执行带来的干扰，1/5/20 来源实验使用 `(SELECT id FROM datasource WHERE ... id <= N)` 作为外层输入；数据表本身和内层条件保持不变。行数完全满足 `来源数 × 1,026,001`，不是按估算行数推断。

完整 100 来源查询在额外 CPU 采样下仍触发 10 秒超时；中断前顺序扫描计数为 64,365,923。这个带采样请求只用于诊断，不作为无扰动延迟结果。

## 源码因果链

以下链接均固定到已测提交：

1. [`nested_loop_lateral_join`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/engine/executor/select/mod.rs#L1371)逐个遍历外层行；有表、有 ORDER BY/LIMIT 的本查询不能进入 source-free scalar projection 快速路径，每次调用 `materialize_lateral_join_source_for_row` 执行绑定后的子查询。
2. [`bound_outer_field`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/engine/executor/select/eval.rs#L6306)把外层列替换为带声明类型信息的 `__TYPED_CONST(BoundValue(...), domain)`。[`typed_constant`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/engine/expr_type.rs#L249)的确构造了这个内部函数节点。
3. [常量折叠](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/engine/expr.rs#L24076)显式保留 `__TYPED_CONST`，目的是保留可观察的结果类型、精度等元信息。这个动机合理，不能直接全局删除包装。
4. [`equality_column_value`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/planner.rs#L15722)通过 `expr_literal_value` 提取 `column = constant`。[`expr_literal_value`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/planner.rs#L26389)识别 Literal、BoundValue、Placeholder 和少量算术/时间表达式，未处理 `__TYPED_CONST`。
5. 规划器由此无法取得复合索引第一列 `datasource_id` 的固定值；剩下的 `metric_type` 是第二列，ORDER BY 又依赖前两列已经固定。于是失去有序索引 + LIMIT 1 路径，改为扫描并执行 Top-K。

带类型的单源等价 SQL 可以正常 EXPLAIN，直接显示 `ALL`、`Parallel scan; workers=4` 和 `parallel top-K`；加回整数条件后显示 `range`、`idx_datasource_metric_latest_lookup`、`Backward index scan`。完整 LATERAL 的 EXPLAIN 仍存在 1054 外层引用错误，但叶子查询对照和运行时扫描计数已经独立证实这条因果链。

原生 CPU 采样也捕获了 `nested_loop_lateral_join → materialize_lateral_join_source_for_row → TopNBatchOperator → ParallelStorageBatchStream`，以及 heap 行解码、JSONB 校验路径。采样包含并行线程和包含式栈，未据此计算 CPU 百分比。

## 修复方向

引擎侧应在索引常量/边界提取时安全识别 `__TYPED_CONST` 的 payload，同时保留类型、数值域、NULL 和排序规则语义。需要添加“外层整数关联 + ORDER BY + LIMIT 1 命中索引”的性能/计划回归测试，而不仅检查结果正确；再补字符串、unsigned、NULL 等绑定边界。

不建议通过全局擦除类型包装来修复，也没有证据表明还需要另加一条同样的索引。这里已有索引，问题发生在绑定后的规划阶段。

应用侧临时绕过可以使用参数化的独立单源查询，或把这些查找组成 UNION ALL。本次 100 分支、单条 SQL 的结果与逐源基准完全一致，约 67 ms；比当前超时路径好，但还没有达到 PostgreSQL 原 LATERAL 的表现。上线实现还应覆盖活跃来源过滤、没有指标的来源和时间相同按 id 决胜等语义。

本轮只完成原因定位和候选绕过验证，没有修改 DBClaw 产品查询，也没有修改 Wodenbase 源码或对外提交 issue。

## 复现与证据

- [诊断脚本](../scripts/diagnose_wodenbase_latest.py)：`.venv/bin/python scripts/diagnose_wodenbase_latest.py --benchmark-dir /tmp/dbclaw-metric-benchmark-million-v2`。只对已完成的独立测试库执行读取和会话设置，启动/停止自己创建的进程。
- [结构化证据](evidence/wodenbase-latest-lateral-diagnosis.json)：SQL、次数、耗时、实际扫描计数、Wodenbase 叶子计划和 PostgreSQL ANALYZE。
- 本机 CPU 样本：`/tmp/dbclaw-metric-benchmark-million-v2/latest_cpu_sample.txt`；原始结果：`latest_diagnosis.json`；日志：`/tmp/dbclaw-latest-diagnosis.log`。
- [上一轮百万级压测](METRIC_STORE_BENCHMARK.md)保留原来的计时口径和数据，不用本轮少量诊断样本替换其 P95。
