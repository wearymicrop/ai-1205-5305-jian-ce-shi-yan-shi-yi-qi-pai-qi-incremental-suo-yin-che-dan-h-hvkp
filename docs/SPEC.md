# 规格契约与不变量规范 · lab_rig_index (5305)

## 1. 数据结构与算法契约

1. **半开区间机时代数（`rig_calendar_ingest`）**：
   - 所有仪器排期时段统一表示为半开分钟区间 $[s, e)$（$0 \le s < e$），时长 $L = e - s$。
   - 相邻区间 $[s, m)$ 与 $[m, e)$ 合并为 $[s, e)$，端点 $m$ 不重复计量；出现 $e \le s$ 记为 `INVERTED_OR_ZERO_INTERVAL`。
   - 同一台仪器若出现多条版本生效时段 $[v_{1,s}, v_{1,e})$ 与 $[v_{2,s}, v_{2,e})$ 存在交集（$\max(v_{1,s}, v_{2,s}) < \min(v_{1,e}, v_{2,e})$），必须标记 `OVERLAPPING_EFFECTIVE_WINDOW` 冲突。
2. **乐观锁世代指针与原子快照（`bench_gen_pointer`）**：
   - 排期世代指针存放在 SQLite WAL `schedule_generations` 表与原子 JSON 指针文件 `current_pointer.json`（临时文件 + `fsync` + `os.replace`）。
   - 每次切换世代校验 `expected_gen_id == current_gen_id`，陈旧提交抛出 `StaleGenerationError`；世代血缘链必须保持严格无环（DAG）。
3. **分片倒排位图与缓存失效（`cert_shard_posting`）**：
   - 每个检测分片（如 `CHEM-LCMS`、`METAL-ICP`、`MICRO-PCR`）为每台仪器分配位索引 $b \in \mathbb{N}$，用任意精度整数位图表示具备资质项 `assay_code` 的可排仪器集合，与墓碑屏蔽位图 `tombstone_mask` 按位与非 `eligible_mask & ~tombstone_mask` 实时剔除停机仪器。
   - 索引查询缓存键绑定 `(gen_id, policy_hash, shard_id, cert_tuple)`，世代或配置变更自动失效。
4. **校准漂移撤单回滚与僵尸回收（`calib_drift_rollback` & `dead_booking_reaper`）**：
   - 当仪器计量漂移 $|\Delta\sigma| > \text{drift\_sigma\_threshold}$ 或标样核查失败时，生成撤排回滚清单，对 `[drift_since, downtime_end)` 内已有预约执行墓碑标记并推进或回切世代指针。
   - 回收器扫描墓碑或 TTL 超期预约，将非失准仪器的剩余有效机时归还可用池，失准仪器时段转入隔离机时池。
5. **多路校准融合、批不变性与数值稳定（`assay_slot_planner`）**：
   - 融合资质匹配分（量纲 `0..100`）、交期邻近分（`0..1`）与历史一次通过率对数几率：先用**固定世代先验均值/标准差**做 Z-Score 校准与 RRF 秩融合，再用逆倾向加权 $w_{\text{ips}}(r) = (r + 1)^\gamma$ 纠偏尾部高质仪器，保证单路原始分放大 100 倍不改变秩融合结果。
   - 概率归一化采用最大值平移 `LogSumExp`，兼容 $\pm 500$ 极端分值且与 `Decimal` 参考基线误差 $< 10^{-6}$。
   - 批推理严格满足 `Batch Invariance`：所有归一化使用锁定先验统计量并传播有效槽位掩码，单条评分（`batch=1`）与混长补齐批评分（`batch=8`）逐槽位误差 $< 10^{-6}$。
   - 空正例或零可用槽位查询返回 `NO_ELIGIBLE_SLOTS` / `EMPTY_POSITIVES`，不发生除零异常。
6. **机时守恒核验（`lab_snapshot_audit`）**：
   - 对每台仪器核验：
     $$T_{\text{total}} = T_{\text{free}} + T_{\text{active\_booked}} + T_{\text{quarantined}} + T_{\text{reaped\_tombstone}}$$
     同时校验 SQLite WAL 世代指针与原子 JSON 快照文件摘要一致。
7. **委检单分段接力组合档期（`split_booking_planner`）**：
   - 当单台仪器不存在可容纳整单的连续长窗或资质不全时，按半开区间枚举串行分段链，同时返回**同机分段**（`same_rig=true`，少换样）与**跨机接力**（`relay=true`，可能更早完工）两类可确认组合档期。
   - 入选仪器必须通过分片资质位图交集、凑齐 `required_certs` 全部委检项；墓碑掩码 `tombstone_mask` 命中的隔离设备在任何方案中均不得入选。
   - 每段满足最短段长 `min_segment_minutes`（尾段同样约束），各段有效机时之和恰等于整单 `duration_minutes`；跨机切换时下段最早开始时间为 `prev_end + handoff_gap_minutes`，同机续段按半开邻接 `prev_end` 直接衔接、不重复计分钟。
   - 排序以完工时刻 `plan_end_min` 为主键（跨机接力若更早完工可排在同机方案之前），换机次数与交接间隔作为确定性并列裁决；`effective_free_minutes = 工作机时 + 交接间隔机时`。
   - 整单各段在**同一个 WAL 事务**（`BEGIN IMMEDIATE`/`COMMIT`）内提交：先做空闲机时池预留干跑校验，再落账；任一段落账冲突（如预订 ID 唯一约束失败）整体 `ROLLBACK`，返回 `COMBO_SEGMENT_LEDGER_FAILED`，不留下任何占位行，空闲机时池不发生变更。

## 2. 退化样本原因码表

| 原因码 | 触发模块 | 语义 |
|---|---|---|
| `INVERTED_OR_ZERO_INTERVAL` | `rig_calendar_ingest` | 输入区间 `end <= start` |
| `OVERLAPPING_EFFECTIVE_WINDOW` | `rig_calendar_ingest` | 同仪器版本生效窗口重叠 |
| `STALE_GENERATION_CONFLICT` | `bench_gen_pointer` | 乐观锁期望世代与当前世代不符 |
| `LINEAGE_CYCLE_DETECTED` | `bench_gen_pointer` | 世代血缘链成环 |
| `RIG_TOMBSTONED_DRIFT` | `calib_drift_rollback` | 仪器因计量漂移被墓碑停排 |
| `NO_ELIGIBLE_SLOTS` | `assay_slot_planner` | 满足资质与时窗的可用机时为空 |
| `EMPTY_POSITIVES` | `assay_slot_planner` | 评测查询无正例标签，跳过除零 |
| `CONSERVATION_MISMATCH` | `lab_snapshot_audit` | 仪器机时守恒方程或指针快照不一致 |
| `NO_COMBO_SLOT` | `split_booking_planner` | 资质合格且未隔离的仪器有效机时无法凑出满足最短段长的整单分段链 |
| `SPLIT_EMPTY_CERTS` | `split_booking_planner` | 委检单未声明任何资质项，无法进行资质交集 |
| `SEGMENT_BELOW_MIN_LENGTH` | `split_booking_planner` | 分段方案中存在短于最短段长的段落，或最短段长参数非正 |
| `SEGMENT_OUTSIDE_WINDOW` | `split_booking_planner` | 分段越过请求半开时窗边界 |
| `SEGMENT_ORDER_VIOLATION` | `split_booking_planner` | 串行分段出现倒流或时间重叠 |
| `HANDOFF_GAP_ON_SAME_RIG` | `split_booking_planner` | 同机续段被错误携带交接间隔 |
| `HANDOFF_GAP_INSUFFICIENT` | `split_booking_planner` | 跨机接力段未留足交接间隔即开工，或交接间隔参数为负 |
| `COMBO_CAPACITY_INSUFFICIENT` | `split_booking_planner` | 分段工作机时之和不等于整单需求 |
| `COMBO_SEGMENT_LEDGER_FAILED` | `split_booking_planner` | 分段 WAL 落账失败或空闲池预留不匹配，整单回滚且无占位残留 |
| `COMBO_PLAN_MISMATCH` | `split_booking_planner` | 提交的组合方案与委检单不属于同一请求 |
