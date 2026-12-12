# Wodenbase 最新构建：100 来源批量最新值复测

日期：2026-12-10。承接[上一轮剩余瓶颈定位](WODENBASE_LATEST_REMAINING_BOTTLENECKS.md)。本轮范围是当前讨论的百万级、100 来源最新值查询，包含 PG 对照、结果校验、编译/内存计数和采样；没有重跑写入、历史查询或异常恢复压测。

**结论：上一轮的主要瓶颈已显著改善。每请求编译从 100 次降到 1 次，8 并发 P95 为 6.129–6.662 ms；本轮 PG 为 3.185–4.350 ms。按三轮 P95 的中位数比较，差距为 1.94 倍，已大幅收敛。单并发仍约 3.16 倍。所有查询结果检查通过。**

没有修改业务 SQL、索引、引擎源码或 PostgreSQL 支持。NO_ZONE_MAP 仅作为诊断对照，没有加入应用。

## 构建与实验边界

- 用户指定文件：`/Users/william/prog/mydb/target/release/wodenbase`；测试前克隆为不可变快照 `/tmp/mydb/dbclaw-retest-f27dc78f/wodenbase`，没有重新编译。
- 版本字符串：`8.0.46-wodenbase-1.0.8-20261210`。二进制 SHA-256：`f27dc78f984ad1a28dd77023997a1038f7a5154ae52549341ece6f3564a11bee`。结束时再次核对用户文件，身份相同。
- 测试时源码观测为干净的 `843e8e69ca2ac0ec268119e81df9ba5360290b42`，包含 `c5c7962 Reuse parameterized LATERAL plans and ordered index execution`。工作树提交不能证明二进制的完整构建输入，制品以 SHA 锁定。
- 从上一轮已停止的自有实验实例用 APFS `cp -cR` 克隆数据，保留旧目录。新实验目录 `/tmp/mydb/dbclaw-retest-f27dc78f/dbclaw-metric-benchmark-latest`；独立 TCP 端口为 WB 18778、PG 18779。PG socket 也改到新实验目录。
- 实际行数：100 来源、1,026,001 条数据库指标、254,000 条主机指标。未修改指标数据。PG 克隆同一轮对照集群，两库 100 来源的全部最新 CPU/QPS/连接数结果一致。
- Apple M4、10 核、32 GiB，原生 macOS。沿用 WB 2 GiB 软目标、strict/fullfsync；PG 18.3、shared_buffers=1 GiB、work_mem=16 MiB，同步持久化开启。无相同硬 CPU/内存配额，系统文件缓存未清空。
- 主结果使用相同 SQLAlchemy Core 语句和 async 驱动；每个连接预热，按屏障同时开始，连续至少 3 秒；并发 1/8 各三轮。WB 和 PG 依次运行，没有同时争用测试负载。时延包含 SQLAlchemy/驱动执行和结果物化，不含 HTTP。
- 每次返回的全部 100 行、CPU/QPS/连接数三个字段都与逐来源 oracle 比较；PG 再与同一 oracle 比较。没有把 EXPLAIN 的服务端执行时间与客户端 P95 混用。
- CPU 栈采样在另外的连续负载中执行；下文为排除空闲线程后的查询线程栈观测比例，包含调度/等待，不是精确 CPU 时间。

## WB 与 PG 同轮结果

下面均为毫秒，每格为 **P50 / P95**：

| 并发 | 轮次 | 最新 WB | 本轮 PG |
| --- | ---: | ---: | ---: |
| 1 | 1 | 1.611 / 2.334 | 0.644 / 0.736 |
| 1 | 2 | 1.626 / 2.230 | 0.655 / 0.794 |
| 1 | 3 | 1.614 / 2.377 | 0.649 / 0.738 |
| 8 | 1 | 4.455 / 6.129 | 2.507 / 4.350 |
| 8 | 2 | 4.611 / 6.662 | 2.372 / 3.314 |
| 8 | 3 | 4.660 / 6.431 | 2.333 / 3.185 |

| 汇总口径 | 最新 WB | 本轮 PG | WB / PG |
| --- | ---: | ---: | ---: |
| 单并发，各轮 P95 的中位数 | 2.334 ms | 0.738 ms | 3.16 |
| 8 并发，各轮 P95 的中位数 | 6.431 ms | 3.314 ms | 1.94 |
| 8 并发吞吐范围 | 1,639–1,707 请求/秒 | 2,863–3,277 请求/秒 | — |

“各轮 P95 的中位数”不等于合并全部样本后的 P95，原始每轮数据保留在证据中。

历史主基准的 WB / PG 8 并发 P95 是 189.508 / 3.531 ms（约 53.7 倍）；历史同一诊断脚本的 Core 结果为 164.510 ms。当前 WB 中位轮 P95 为 6.431 ms，相对两份历史记录分别约快 29.5 倍和 25.6 倍。这是跨日期历史对比，不能全部归因于某一个提交；历史主基准读取时为 100 万行，本轮克隆包含随后补测写入的 1,026,001 行。当前 WB/PG 差距应采用上面的本轮对照。

## 原瓶颈是否得到改善

### 每来源重新编译已变成每请求一次

预热后原始标准 SQL 连续执行 30 次：

| 引擎计数 | 上一版 | 最新构建 |
| --- | ---: | ---: |
| select_operator_compiles 总增量 | 3,000 | **30** |
| 每请求编译数 | 100 | **1** |
| select_compiled_plan_hits 总增量 | 30 | 30 |
| Handler_read_rnd_next 总增量 | 3,000 | 3,000 |
| Innodb_rows_read 总增量 | 6,000 | 6,000 |

全部 Core 连续负载也都观测到每请求 1 次编译。外层来源 100 行和内层指标 100 行的读取规模保持一致，结果也一致。

当前源码在 `src/engine/executor/select/mod.rs:1427` 的外层循环之前调用 `compile_lateral_plan`，随后每来源执行 `execute_lateral_plan`。`select/eval.rs:1760` 创建语句内部的参数化计划；`:1787` 更新外层参数，沿用同一事务视图执行并物化。计划没有跨语句长期保留，所以现在仍每请求编译一次，而不是每来源一次。

### 元数据预算记账约下降两个数量级

预热后各执行 10 次，读取 Performance Schema 的 StorageScratch 统计，按每请求平均：

| 指标 | 上一版原查询 | 最新原查询 | 最新 NO_ZONE_MAP |
| --- | ---: | ---: | ---: |
| COUNT_ALLOC 增量 | 119,900 | **1,198** | 0 |
| COUNT_FREE 增量 | 6,500 | 64 | 0 |
| 累计申请字节 | 140,791,200 | **1,407,904** | 0 |
| 累计释放字节 | 140,791,200 | **1,407,904** | 0 |

COUNT_ALLOC 包含预算 lease 增长，不能理解成 malloc 次数；字节为累计预算记账量，不是峰值内存。控制查询 SELECT 1 为零增量，申请与释放字节相等。这些数值只覆盖 StorageScratch 分类，NO_ZONE_MAP 的零不表示查询没有其他内存分配。

### 采样中的规划与预算热点显著下降

| 8 并发查询栈观测 | 上一版 | 最新构建 |
| --- | ---: | ---: |
| 全部物理规划 | 88.8% | 19.6% |
| 其中 Zone Map 成本估计 | 81.9% | 14.6% |
| charge_controlled_once 子树 | 44.0% | 3.8% |

这些调用存在包含关系，不能相加。新构建的互斥桶分布约为：Zone Map 估计 14.6%、其他规划 4.9%、已编译计划执行 43.1%、其他查询工作 37.3%。原来的重复规划热点已明显下降，但并非所有执行开销都已消失。

## NO_ZONE_MAP 现在还有多少帮助

用原始驱动交替运行三轮，仅在内层加提示，以下为 **P50 / P95 ms**：

| 并发 / 轮次 | 最新原查询 | 最新 NO_ZONE_MAP |
| --- | ---: | ---: |
| 1 / 1 | 1.412 / 2.231 | 1.238 / 1.791 |
| 1 / 2 | 1.393 / 2.091 | 1.306 / 2.179 |
| 1 / 3 | 1.442 / 2.498 | 1.277 / 2.050 |
| 8 / 1 | 3.913 / 5.553 | 3.940 / 5.313 |
| 8 / 2 | 4.133 / 6.015 | 4.328 / 7.041 |
| 8 / 3 | 4.323 / 6.390 | 4.262 / 5.547 |

单并发中位数有小幅改善，8 并发结果有交叉。没有复现上一版数倍的收益；本轮证据不支持为了该查询直接向业务加入 NO_ZONE_MAP。

## 交付与复现

- 三阶段报告均完成，全部返回值比较通过，且 PG oracle 一致。
- 所有诊断实例已正常停止；端口 18778/18779 没有遗留监听。
- 诊断脚本语法检查通过；现有基准摘要/正确性辅助测试 3 项通过。未修改引擎，因此没有重新编译或运行引擎全套测试。
- 完整 SQL、每轮样本数、计数、采样摘要及原始文件哈希见 [JSON 证据](evidence/wodenbase-latest-retest-f27dc78f.json)。

```bash
.venv/bin/python scripts/profile_latest_remaining.py \
  --benchmark-dir /tmp/mydb/dbclaw-retest-f27dc78f/dbclaw-metric-benchmark-latest --rounds 3

.venv/bin/python scripts/profile_latest_remaining.py \
  --benchmark-dir /tmp/mydb/dbclaw-retest-f27dc78f/dbclaw-metric-benchmark-latest --zone-control

.venv/bin/python scripts/profile_latest_remaining.py \
  --benchmark-dir /tmp/mydb/dbclaw-retest-f27dc78f/dbclaw-metric-benchmark-latest --inspect-only
```

脚本沿用已完成的自有实验数据，核对二进制 SHA，不连接业务部署。本次新增了三轮测量选项、PG 同轮 Core 对照和指标表行数记录。
