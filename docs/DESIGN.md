# 系统设计文档 · 检测实验室仪器排期增量索引与撤单回滚（`lab_rig_index`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：针对第三方检测机构仪器机时增量流与资质倒排索引，实现半开区间 `[start, end)` 机时代数、分片级倒排位图与墓碑掩码、SQLite WAL + 原子 JSON 快照乐观锁世代切换、计量失准撤排回滚与僵尸预约回收、多路校准与批不变槽位重排及分钟级机时守恒核验。
- 使用者与场景：检测实验室排程工程师与计量质控主管在仪器发生校准漂移或新增资质排期时，保障机时索引原子切换、失准仪器零误派与机时守恒。
- **业务对象与输出**：对象：第三方检测机构仪器机时增量流与资质项目倒排索引；结果：原子可预约机时世代指针与计量失准撤排回滚清单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 仪器日历半开区间接入 | 归并半开 `[start, end)` 空闲时段并检测有效窗重叠 | `POST /api/calendar/ingest` | `src/lab_rig_index/rig_calendar_ingest/contracts.py` `src/lab_rig_index/rig_calendar_ingest/interval_algebra.py` `src/lab_rig_index/rig_calendar_ingest/service.py` | `tests/test_rig_calendar_ingest.py` |
| 排期世代指针乐观切换 | 原子推进或回退排期世代并校验 WAL 与 JSON 指针一致性 | `POST /api/generation/switch` | `src/lab_rig_index/bench_gen_pointer/contracts.py` `src/lab_rig_index/bench_gen_pointer/epoch_pointer.py` `src/lab_rig_index/bench_gen_pointer/service.py` | `tests/test_bench_gen_pointer.py` |
| 分片资质倒排位图索引 | 维护分片级整数位图索引、墓碑掩码与世代缓存失效 | `POST /api/shards/query` | `src/lab_rig_index/cert_shard_posting/contracts.py` `src/lab_rig_index/cert_shard_posting/shard_bitmask.py` `src/lab_rig_index/cert_shard_posting/service.py` | `tests/test_cert_shard_posting.py` |
| 计量失准撤排回滚清单 | 匹配失准停机半开窗口、撤单并生成不可变回滚清单 | `POST /api/rollback/drift` | `src/lab_rig_index/calib_drift_rollback/contracts.py` `src/lab_rig_index/calib_drift_rollback/drift_revoker.py` `src/lab_rig_index/calib_drift_rollback/service.py` | `tests/test_calib_drift_rollback.py` |
| 失效与墓碑预约回收器 | 两阶段扫描超期占位与失准墓碑并向健康仪器回收机时 | `POST /api/reaper/sweep` | `src/lab_rig_index/dead_booking_reaper/contracts.py` `src/lab_rig_index/dead_booking_reaper/tombstone_gc.py` `src/lab_rig_index/dead_booking_reaper/service.py` | `tests/test_dead_booking_reaper.py` |
| 资质槽位多路校准规划 | 融合多路量纲分值、IPS 曝光纠偏、批不变评分与离线评测 | `POST /api/planner/schedule` | `src/lab_rig_index/assay_slot_planner/contracts.py` `src/lab_rig_index/assay_slot_planner/slot_scorer.py` `src/lab_rig_index/assay_slot_planner/service.py` | `tests/test_assay_slot_planner.py` |
| 委检单分段接力组合档期 | 资质/隔离过滤后枚举同机分段与跨机接力串行分段链并原子提交各段 | `POST /api/split/plans` `POST /api/split/book` | `src/lab_rig_index/split_booking_planner/contracts.py` `src/lab_rig_index/split_booking_planner/segment_builder.py` `src/lab_rig_index/split_booking_planner/service.py` | `tests/test_split_booking_planner.py` |
| 机时守恒与快照对账 | 核验初始、可用、已排与隔离机时守恒及指针快照哈希 | `GET /api/audit/conservation` | `src/lab_rig_index/lab_snapshot_audit/contracts.py` `src/lab_rig_index/lab_snapshot_audit/conservation_verifier.py` `src/lab_rig_index/lab_snapshot_audit/service.py` | `tests/test_lab_snapshot_audit.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 半开时间与数值区间边界 | 相邻机时 `[60, 120)` 与 `[120, 180)` 合并及零长/倒置区间；直觉处理易导致：双闭区间把分钟 `120` 算重或接受 `end <= start` | 全链路采用半开区间 `[start, end)` 代数并显式拒绝 `end <= start` | `src/lab_rig_index/rig_calendar_ingest/interval_algebra.py:12` | `tests/test_rig_calendar_ingest.py::TestRigCalendarIngest::test_adjacent_half_open_intervals_merge_without_double_count` |
| 版本生效时间窗重叠控制 | 同台仪器下两条版本生效时间窗产生交集；直觉处理易导致：随机覆盖其中一版导致排期漂移 | 按起止排序扫描全部生效窗并输出 `OVERLAPPING_EFFECTIVE_WINDOW` | `src/lab_rig_index/rig_calendar_ingest/interval_algebra.py:101` | `tests/test_rig_calendar_ingest.py::TestRigCalendarIngest::test_overlapping_effective_windows_flagged` |
| 并发更新乐观锁冲突拦截 (多操作员携带过期 `gen_id` 并发推进排期或触发回滚) | 后写请求覆盖新世代状态 | SQLite WAL 事务内校验 `expected_active_gen_id == actual_active` | `src/lab_rig_index/bench_gen_pointer/service.py:53` | `tests/test_bench_gen_pointer.py::TestBenchGenPointer::test_optimistic_lock_rejects_stale_expected_gen_id` |
| 极端得分数值溢出稳定性 | 槽位排序融合打分出现 `±500` 极端对数分值；直觉处理易导致：直接 `exp(x)` 溢出得 `NaN`/`Inf` | 最大值平移 `logsumexp_stable` 与 `masked_softmax_stable` 对齐 `Decimal` 基线 | `src/lab_rig_index/assay_slot_planner/slot_scorer.py:15` | `tests/test_assay_slot_planner.py::TestAssaySlotPlanner::test_extreme_logits_logsumexp_and_decimal_parity` |
| 空集与零正样本安全评测 | 查询无可用仪器槽位或离线评测查询无正例标签；直觉处理易导致：`MRR`/`NDCG` 除零崩溃或返回空异常 | 返回 `NO_ELIGIBLE_SLOTS` 与 `EMPTY_POSITIVES` 标记且安全聚合 | `src/lab_rig_index/assay_slot_planner/slot_scorer.py:126` | `tests/test_assay_slot_planner.py::TestAssaySlotPlanner::test_offline_evaluation_handles_empty_positives_without_div_zero` |
| 多路异构分数融合与位置纠偏 | 资质分 `0..100` 与交期分 `0..1` 直接相加及尾部暴露偏置；直觉处理易导致：高量纲通道垄断排序且尾部高质仪器被压制 | 采用分位秩融合 `RRF` + 并列平均秩 + `IPS` 逆倾向加权纠偏 | `src/lab_rig_index/assay_slot_planner/slot_scorer.py:68` | `tests/test_assay_slot_planner.py::TestAssaySlotPlanner::test_channel_scale_invariance_and_ips_tail_lift` |
| 单条与拼批推理结果一致性 | 单条请求（`batch=1`）与含补齐无效槽位批请求（`batch=8`）评分不一致；直觉处理易导致：混批统计污染或补齐槽参与归约 | 严格按请求独立传播 `is_valid` 掩码，批评分误差 `<1e-6` | `src/lab_rig_index/assay_slot_planner/service.py:133` | `tests/test_assay_slot_planner.py::TestAssaySlotPlanner::test_batch_invariance_single_vs_heterogeneous_padded_batch` |
| 委检单分段链的段长与交接间隔 | 单机无连续长窗需多段拼合时，尾段可能短于最短段长、跨机接力可能挤占交接间隔；直觉处理易导致：把不足最短段长的尾段当作可确认方案或让下一段在上一段完工前开机 | DFS 分段枚举对每段（含尾段）强制 `min_segment_minutes`，跨机段最早起点 = `prev_end + handoff_gap_minutes`，同机续段按半开邻接零间隔衔接，失败状态记忆剪枝 | `src/lab_rig_index/split_booking_planner/segment_builder.py:33` | `tests/test_split_booking_planner.py::TestSplitBookingPlanner::test_cross_rig_relay_reserves_handoff_gap_before_next_segment` |
| 资质不全与隔离设备误入组合档期 | 仅具备部分委检项资质的仪器或因漂移被墓碑隔离的仪器若入选，会产生无效派工；直觉处理易导致：按单机窗口可用就入选而忽略资质交集与墓碑掩码 | 先经分片位图 `eligible_mask & ~tombstone_mask` 过滤，再逐记录复核 `required_certs` 子集关系，隔离/资质不全仪器不进入分段枚举 | `src/lab_rig_index/split_booking_planner/service.py:71` | `tests/test_split_booking_planner.py::TestSplitBookingPlanner::test_quarantined_tombstoned_rig_excluded_from_combos` |
| 组合档期部分落账产生孤儿占位 | 多段串行预约逐段独立写入时，中段失败会留下前段占位且占用健康机时；直觉处理易导致：先写账后校验，失败后无法干净回收 | 先干跑空闲池减法校验全部段可预留，再在单条 `BEGIN IMMEDIATE/COMMIT` 事务内插入全部段，任意冲突整体 `ROLLBACK`，返回 `COMBO_SEGMENT_LEDGER_FAILED` 且零占位残留 | `src/lab_rig_index/split_booking_planner/service.py:196` | `tests/test_split_booking_planner.py::TestSplitBookingPlanner::test_submission_aborts_without_placeholder_on_ledger_failure` |
| 版本与参数变更缓存自动失效 | 世代切换或配置哈希变更后仍命中旧分片缓存或血缘成环；直觉处理易导致：继续返回已停机仪器或血缘递归死循环 | 查询缓存键绑定 `(gen_id, policy_hash)` 并在提交前校验血缘无环 | `src/lab_rig_index/cert_shard_posting/service.py:80` | `tests/test_cert_shard_posting.py::TestCertShardPosting::test_tombstone_excludes_rig_and_invalidates_cache` |

## 4. 核心不变式与一致性约束

- 机时守恒方程：每台仪器的初始总机时（初始空闲 + 初始预约）严格等于当前可用机时 + 未释放预约机时 + 失准隔离机时，且通过 SQLite WAL 与原子 JSON 指针双重校验。
- 批不变性与尺度不变性：`batch=1` 与 `batch=8` 混长补齐推理逐槽位误差 `< 1e-6`；原始资质分放大 `100` 倍不改变多路融合排序。
- 组合档期分段不变式：任一可确认方案各段工作机时之和严格等于整单 `duration_minutes`，每段（含尾段）不短于 `min_segment_minutes`，跨机相邻段满足 `next_start >= prev_end + handoff_gap_minutes`，且所有段落均位于请求半开窗内；入选仪器集合是资质全集满足者与非墓碑仪器集合的子集。
- 组合档期提交原子性：一个方案的全部分段与单次 WAL 事务同生共死，提交失败后 `rig_bookings` 行数零增长、各仪器空闲机时池零变更。

## 5. 运行边界与非目标范围

- 当前调度模型以单日 1440 分钟周期与静态仪器资质表为边界，暂不覆盖跨多日连续排班与多实验室跨园区调度。
