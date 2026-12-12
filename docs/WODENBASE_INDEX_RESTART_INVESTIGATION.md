# Wodenbase 重启索引重建调查

调查日期：2026-12-09。针对 PoC 使用的固定提交 `a17ae15a96384f350591b253378c681888dbf895`，服务端版本 `8.0.46-wodenbase-1.0.8-20261209`，macOS arm64、默认启动校验。

## 结论

原先 54 条 `index startup rebuild required ... No such file or directory` 已全部解释：涉及的 46 张表都是空表，索引文件在首次关闭前就尚未创建。独立复现中，正常关闭前后的文件清单完全相同。

该版本在 `CREATE TABLE` 时记录普通本地 B-tree 索引定义，但物理文件延迟到首次访问/DML 时创建。启动校验要求目录里声明的索引有物理文件，因此把尚未创建的空索引也交给重建流程。重建完成后文件被保留；同一批表再次正常重启不再产生该日志。

在本次验证范围内，这个现象没有造成数据错误或约束失效，后续写入和重启也正常。主要影响是首次启动的额外工作和容易被理解为数据损坏的日志。新增从未使用过的空表后，类似日志仍可能再次出现。

这支持继续进行 DBClaw 的功能 PoC；不构成生产可靠性、任意损坏可修复或大数据量恢复性能的保证。

## 原始 54 条日志的归属

通过原数据目录的独立副本查询 `information_schema.INNODB_TABLES`，将日志路径中的物理表 ID 映射回表名，再逐表检查行数：

| 对象 | 表数 | 日志数 | 非空表数 |
| --- | ---: | ---: | ---: |
| `__wb_recyclebin__` 中的空表 | 28 | 31 | 0 |
| 当前 DBClaw 库的空表 | 18 | 23 | 0 |
| 合计 | 46 | 54 | 0 |

回收站里的 28 张表来自上次 PoC 首轮初始化因索引表达式失败后进行的测试删库。Wodenbase 默认回收站保留表对象；这些表尚未写入数据，其空索引同样未创建。当前库的 18 张空表包含 `ai_model`、`diagnosis_event`、`eval_suite` 等。已有数据的指标、文档、用户和聊天表没有出现在这批缺失日志中。

原始映射和完整复现结果见 [JSON 证据](evidence/wodenbase-index-restart.json)。调查只启动了原目录的副本，原 PoC 数据目录未被本次调查改写。

## 源码原因

源码链接固定到上述提交：

1. [`ddl.rs` 的建表完成流程](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/database/ddl.rs#L1937)创建 heap 文件，并显式初始化 global、spatial、vector 等结构；此处没有创建普通本地 B-tree 空文件。
2. [`io_handles.rs` 的索引句柄加载](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/database/io_handles.rs#L1787)按需打开 B-tree；底层 [`open_data_file`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/image_io.rs#L250)使用 `create(true)`，[B-tree 打开逻辑](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/btree.rs#L3115)为未初始化文件建立空根页。
3. [`quick_validate`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/btree.rs#L3423)只读打开文件，文件不存在就返回 I/O 错误。[启动流程](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/database/startup.rs#L298)按数据字典枚举索引，记录错误，并同步调用 `rebuild_indexes`。回收站表也在本次枚举范围中。
4. [`rebuild_indexes`](https://github.com/yzsind/wodenbase/blob/a17ae15a96384f350591b253378c681888dbf895/src/storage/core/database/index_maintenance.rs#L4623)依据表数据构建索引。错误通过 `?` 向上传播，启动不会把失败当成成功；本次日志及 SQL 连接验证均表明重建先完成，随后才提供 SQL 服务。

因此，原始场景的根因是“空索引延迟创建”与“启动时要求索引文件存在”的处理不一致。它发生在 Wodenbase 的存储生命周期中，不需要 DBClaw 增加 SQL 绕过逻辑。

## 独立复现及正确性验证

新建独立数据目录，未复用原 PoC 的物理文件。对比结果：

| 表的状态 | 首次关闭前已有 B-tree 文件数 | 首次重启缺失日志数 |
| --- | ---: | ---: |
| 从未访问的空表，3 个内联索引 | 0 | 3 |
| 空表，内联主键 + 单独 `CREATE INDEX` | 1（单独创建的索引） | 1（主键） |
| 2000 行数据，主键/唯一/普通/复合索引 | 4 | 0 |
| 插入后回滚的空表，2 个索引 | 2 | 0 |
| 插入后删除全部数据的空表，2 个索引 | 2 | 0 |
| 删库后保留在回收站的未使用空表 | 0 | 2 |

首次正常重启出现 6 条日志；第二次正常重启为 0。验证脚本在首次关闭前不读取空表，避免读取本身提前创建索引。

数据正确性以 Python 中独立维护的预期记录为基准，除逐行比对外，还对比四种 `FORCE INDEX` 查询与 `IGNORE INDEX` 全表扫描，并通过 `EXPLAIN` 确认二级索引查询实际使用指定索引。检查覆盖等值筛选、无匹配结果、主键/唯一键定位、更新索引键、删除和新行插入，以及重复唯一键必须返回 1062。

以下阶段均通过：

- 重启前、首次重建后和第二次正常重启后：2000 行全部一致。
- 对重建后的空表执行插入、修改索引列、删除，后续重启后内容和索引查询一致。
- 对测试子进程发送 SIGKILL：已提交更新、删除和插入保留，未提交更新不可见；恢复后 2000 行与独立预期一致。
- 仅在已停止的独立测试库里，故意删除包含 2000 行数据的主键索引文件：下次启动出现 1 条重建日志，所有索引和全表扫描仍一致，重复唯一键仍被拒绝。
- 重建后继续插入并再次正常重启：2001 行一致，无新的索引重建日志。
- 原 PoC 副本重启没有再次出现那 54 条日志，DBClaw 完整核心验收也再次通过。

SIGKILL 验证的是本机进程异常退出，不等同于物理断电或存储设备故障。人为删除测试索引只是故障注入，不能作为日常维护方法。

## 复现方式

仓库中的 [独立验证脚本](../scripts/wodenbase_index_restart_probe.py)依赖 `aiomysql`，使用同一 Wodenbase 构建：

```bash
.venv/bin/python scripts/wodenbase_index_restart_probe.py \
  --binary /tmp/dbclaw-wodenbase-poc/target/debug/wodenbase \
  --work-dir /tmp/dbclaw-index-restart-investigation-new \
  --rows 2000
```

`--work-dir` 必须不存在；默认端口为 18758，需保持空闲。脚本只终止自己创建的服务进程，只在自己的新数据目录中注入索引缺失，并将日志及 `report.json` 保存在该目录；结束时停止服务。

本次最终原始记录位于 `/tmp/dbclaw-index-restart-probe-final/`，DBClaw 核心验收日志为 `/tmp/dbclaw-index-forensics-core-test.log`。仓库 JSON 证据保存了结果摘要及原日志的表映射。

## 后续使用建议与边界

- 保持默认启动校验；不要通过关闭校验或删除索引文件来消除日志。
- 同一批空表完成一次初始化后，正常重启应不再反复重建。若同一索引持续重复出现，或有数据的表在未做故障注入时出现文件缺失，需要作为新的存储异常调查。
- 可向 Wodenbase 上游提供此复现：建议统一内联空 B-tree 的初始化时机，或区分“从未创建的空索引”与“已有数据的索引文件丢失”。本次未修改 Wodenbase 源码，也未向外部发送 issue。
- 尚未覆盖大规模数据恢复耗时、磁盘写入失败、heap 损坏、分区/global 索引、FULLTEXT、向量索引、备份恢复或复制；不能把本次普通 B-tree 的结果外推到这些场景。

后续已完成[百万级指标性能及恢复验证](METRIC_STORE_BENCHMARK.md)。该轮正常重启没有空索引缺失日志；异常退出恢复出现 5 个非空索引的 WAL 结构重放回退重建，约 1.99 秒 SQL 就绪，随后百万级业务字段摘要及跨库比较通过。这是另一个恢复路径，应与本页的空索引延迟创建区分。
