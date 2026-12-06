# 架构与核心设计 · pet_stay_features — 宠物寄养匹配推荐线上特征版本演进与缺失兜底引擎

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：通过实时空笼遥测解析与 Welford 单趟在线归约实现数值稳定标准化及批填充不变性；利用半开 UTC 生效窗与 SQLite WAL 乐观锁推进特征视图版本并自动完成跨代字段映射；结合严格折外（OOF）平滑目标编码、新店冷启层级收缩与温度校准 OOD 拒识，输出由 `SHA-256` 多摘要缓存键保护且支持历史重放核验的精排特征包。
- **业务场景**：寄养推荐精排特征工程与在线特征服务团队需要同时处理门店实时空笼遥测延迟、特征视图跨代升级与新入驻冷启门店缺少历史订单的问题，输出可直接进入精排打分且可逐条回放的合规特征包。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 空笼遥测解析 (`kennel_slice_reader`) | 标准化门店实时空笼与温湿度遥测并屏蔽填充行 | `src/pet_stay_features/kennel_slice_reader/ping_parser.py` `src/pet_stay_features/kennel_slice_reader/contracts.py` `src/pet_stay_features/kennel_slice_reader/service.py` | `tests/test_kennel_slice_reader.py` |
| 特征视图桥接 (`view_version_bridge`) | 注册半开时间窗视图版本、校验血缘并执行跨代字段桥接 | `src/pet_stay_features/view_version_bridge/bridge_registry.py` `src/pet_stay_features/view_version_bridge/contracts.py` `src/pet_stay_features/view_version_bridge/service.py` | `tests/test_view_version_bridge.py` |
| 迟到遥测隔离 (`late_ping_quarantine`) | 拦截迟到水位心跳、零空笼门店与分布外异常遥测 | `src/pet_stay_features/late_ping_quarantine/quarantine_gate.py` `src/pet_stay_features/late_ping_quarantine/contracts.py` `src/pet_stay_features/late_ping_quarantine/service.py` | `tests/test_late_ping_quarantine.py` |
| 品种折外编码 (`breed_oof_encoder`) | 拟合严格折外贝叶斯平滑品种×笼型目标编码 | `src/pet_stay_features/breed_oof_encoder/oof_target_encoder.py` `src/pet_stay_features/breed_oof_encoder/contracts.py` `src/pet_stay_features/breed_oof_encoder/service.py` | `tests/test_breed_oof_encoder.py` |
| 新店冷启兜底 (`new_host_fallback`) | 对低样本新店执行城市×笼型层级收缩与自由能 OOD 拒识 | `src/pet_stay_features/new_host_fallback/hierarchical_shrinkage.py` `src/pet_stay_features/new_host_fallback/contracts.py` `src/pet_stay_features/new_host_fallback/service.py` | `tests/test_new_host_fallback.py` |
| 快照哈希缓存 (`snapshot_key_cache`) | 检测血缘环路并维护视图/策略/编码器绑定快照缓存键 | `src/pet_stay_features/snapshot_key_cache/digest_cache.py` `src/pet_stay_features/snapshot_key_cache/contracts.py` `src/pet_stay_features/snapshot_key_cache/service.py` | `tests/test_snapshot_key_cache.py` |
| 精排特征台账 (`pet_feature_ledger`) | 组装精排特征包写入 WAL 账本并执行跨版本回放审计 | `src/pet_stay_features/pet_feature_ledger/audit_reconciler.py` `src/pet_stay_features/pet_feature_ledger/contracts.py` `src/pet_stay_features/pet_feature_ledger/service.py` | `tests/test_pet_feature_ledger.py` |
| 业务时刻装配入口 (`feature_assembly`) | 按业务时刻仅依生效窗仲裁视图、户级源特征/空置率闸门、沿血缘逐代桥接、装配审计台账 | `src/pet_stay_features/feature_assembly/service.py` `src/pet_stay_features/feature_assembly/validation.py` `src/pet_stay_features/feature_assembly/contracts.py` | `tests/test_feature_assembly_entry.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 同命名空间两个特征视图生效时间窗发生交叠：采用半开区间 `[effective_from, effective_until)` 交集检查并阻断 | `src/pet_stay_features/view_version_bridge/bridge_registry.py:31` | `tests/test_view_version_bridge.py::TestViewVersionBridge::test_overlapping_half_open_windows_rejected` |
| INV-02 | 并发换版或陈旧提交覆盖当前生效视图：SQLite WAL 事务内 CAS 校验 `expected_lock_version`，冲突返回 409 | `src/pet_stay_features/core/kennel_wal.py:223` | `tests/test_view_version_bridge.py::TestViewVersionBridge::test_stale_lock_version_promotion_rejected` |
| INV-03 | 大偏移遥测值方差灾难性抵消与常数特征除零：单趟中心化 Welford 递推并将 `eps` 置于 `sqrt(var + eps)` 内 | `src/pet_stay_features/kennel_slice_reader/ping_parser.py:23` | `tests/test_kennel_slice_reader.py::TestKennelSliceReader::test_welford_large_offset_avoids_catastrophic_cancellation` |
| INV-04 | 全量数据或验证集标签泄漏进品种目标编码：严格排除 `is_val_or_future` 且对第 `k` 折仅聚合 `fold != k` 统计量 | `src/pet_stay_features/breed_oof_encoder/oof_target_encoder.py:32` | `tests/test_breed_oof_encoder.py::TestBreedOofEncoder::test_oof_excludes_validation_and_same_fold_labels` |
| INV-05 | 空总笼数、零历史入住或零支持折桶导致 `0/0` 崩溃：显式空桶保护并返回 `EMPTY_CAGE_BUCKET` / `ZERO_STAY_HISTORY` / 先验回退 | `src/pet_stay_features/late_ping_quarantine/quarantine_gate.py:76` | `tests/test_late_ping_quarantine.py::TestLatePingQuarantine::test_empty_cage_bucket_quarantined_without_crash` |
| INV-06 | 异常高温/高延迟分布外门店以高置信度混入推荐：对角 Mahalanobis 距离门限配合温度缩放自由能 `E(x) > tau` 拒识 | `src/pet_stay_features/new_host_fallback/hierarchical_shrinkage.py:58` | `tests/test_new_host_fallback.py::TestNewHostFallback::test_ood_anomalous_host_triggers_calibrated_energy_rejection` |
| INV-07 | 含填充位拼批推理与单条 `batch=1` 特征输出不一致：解析与推理阶段严格屏蔽 `is_pad` 掩码并锁定单样本统计量 | `src/pet_stay_features/kennel_slice_reader/ping_parser.py:156` | `tests/test_kennel_slice_reader.py::TestKennelSliceReader::test_batch_one_vs_padded_batch_invariance` |
| INV-08 | 视图升级、策略改动或血缘成环后复用陈旧快照缓存：三色 DFS 检环并以 `SHA-256(code, view, schema, encoder, policy)` 自动失效旧缓存 | `src/pet_stay_features/snapshot_key_cache/digest_cache.py:14` | `tests/test_snapshot_key_cache.py::TestSnapshotKeyCache::test_view_promotion_evicts_stale_snapshot_cache` |
| INV-09 | 业务时刻无任何旧版/现役/已排期视图生效窗覆盖时借用 ACTIVE 视图继续服务：严格半开窗仲裁返回 `None`，入口产出 `UNSERVABLE/NO_EFFECTIVE_VIEW`；仲裁只看生效窗不看状态，未生效已排期视图不服务现网 | `src/pet_stay_features/view_version_bridge/bridge_registry.py`（`select_view_at_business_time`）、`src/pet_stay_features/feature_assembly/service.py`（`resolve_view`） | `tests/test_feature_assembly_entry.py::TestBusinessTimeAssemblyEntry::test_no_covering_window_returns_unservable_without_borrowing_active`、`test_future_window_never_serves_even_if_view_promoted_active` |
| INV-10 | 跨三代迁移跳过中间视图、把缩放与偏移一次套完，或必填源特征缺失/空置率越界时补零打分并连带整批：沿 `parent_view_id` 根→目标逐代套用 `scale/offset` 并留轨迹；装配前户级闸门拒户（`MISSING_REQUIRED_SOURCE_FEATURE`/`VACANCY_RATE_OUT_OF_RANGE`），坏户不产包不入账，同批其余户照常 | `src/pet_stay_features/view_version_bridge/bridge_registry.py`（`apply_lineage_bridges`）、`src/pet_stay_features/feature_assembly/validation.py` | `tests/test_feature_assembly_entry.py::TestBusinessTimeAssemblyEntry::test_lineage_chain_applies_each_stage_scale_and_offset_in_order`、`test_missing_required_source_rejects_only_that_household`、`test_vacancy_rate_out_of_bounds_rejected_without_zero_fill` |
