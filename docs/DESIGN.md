# 系统设计文档 · 宠物寄养匹配推荐特征演进与冷启兜底（`pet_stay_features`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：通过实时空笼遥测解析与 Welford 单趟在线归约实现数值稳定标准化及批填充不变性；利用半开 UTC 生效窗与 SQLite WAL 乐观锁推进特征视图版本并自动完成跨代字段映射；结合严格折外（OOF）平滑目标编码、新店冷启层级收缩与温度校准 OOD 拒识，输出由 `SHA-256` 多摘要缓存键保护且支持历史重放核验的精排特征包。
- 使用者与场景：寄养推荐精排特征工程与在线特征服务团队需要同时处理门店实时空笼遥测延迟、特征视图跨代升级与新入驻冷启门店缺少历史订单的问题，输出可直接进入精排打分且可逐条回放的合规特征包。
- **业务对象与输出**：对象：宠物寄养门店实时空笼行为特征与特征视图演进契约；结果：完成跨代特征桥接校验与新店冷启兜底的精排特征包
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 空笼遥测解析 (`kennel_slice_reader`) | 标准化门店实时空笼与温湿度遥测并屏蔽填充行 | `POST /api/slices/normalize` | `src/pet_stay_features/kennel_slice_reader/ping_parser.py` `src/pet_stay_features/kennel_slice_reader/contracts.py` `src/pet_stay_features/kennel_slice_reader/service.py` | `tests/test_kennel_slice_reader.py` |
| 特征视图桥接 (`view_version_bridge`) | 注册半开时间窗视图版本、校验血缘并执行跨代字段桥接 | `POST /api/views` | `src/pet_stay_features/view_version_bridge/bridge_registry.py` `src/pet_stay_features/view_version_bridge/contracts.py` `src/pet_stay_features/view_version_bridge/service.py` | `tests/test_view_version_bridge.py` |
| 迟到遥测隔离 (`late_ping_quarantine`) | 拦截迟到水位心跳、零空笼门店与分布外异常遥测 | `POST /api/features/assemble` | `src/pet_stay_features/late_ping_quarantine/quarantine_gate.py` `src/pet_stay_features/late_ping_quarantine/contracts.py` `src/pet_stay_features/late_ping_quarantine/service.py` | `tests/test_late_ping_quarantine.py` |
| 品种折外编码 (`breed_oof_encoder`) | 拟合严格折外贝叶斯平滑品种×笼型目标编码 | `POST /api/oof/fit` | `src/pet_stay_features/breed_oof_encoder/oof_target_encoder.py` `src/pet_stay_features/breed_oof_encoder/contracts.py` `src/pet_stay_features/breed_oof_encoder/service.py` | `tests/test_breed_oof_encoder.py` |
| 新店冷启兜底 (`new_host_fallback`) | 对低样本新店执行城市×笼型层级收缩与自由能 OOD 拒识 | `POST /api/features/assemble` | `src/pet_stay_features/new_host_fallback/hierarchical_shrinkage.py` `src/pet_stay_features/new_host_fallback/contracts.py` `src/pet_stay_features/new_host_fallback/service.py` | `tests/test_new_host_fallback.py` |
| 快照哈希缓存 (`snapshot_key_cache`) | 检测血缘环路并维护视图/策略/编码器绑定快照缓存键 | `POST /api/views/{view_id}/promote` | `src/pet_stay_features/snapshot_key_cache/digest_cache.py` `src/pet_stay_features/snapshot_key_cache/contracts.py` `src/pet_stay_features/snapshot_key_cache/service.py` | `tests/test_snapshot_key_cache.py` |
| 精排特征台账 (`pet_feature_ledger`) | 组装精排特征包写入 WAL 账本并执行跨版本回放审计 | `POST /api/ledger/{ledger_id}/replay` | `src/pet_stay_features/pet_feature_ledger/audit_reconciler.py` `src/pet_stay_features/pet_feature_ledger/contracts.py` `src/pet_stay_features/pet_feature_ledger/service.py` | `tests/test_pet_feature_ledger.py` |
| 业务时刻装配入口 (`feature_assembly`) | 按业务时刻仅依生效窗仲裁视图、户级源特征/空置率闸门、沿血缘逐代桥接并汇总可回放结果 | `POST /api/features/assemble-at`、`assemble-at` CLI | `src/pet_stay_features/feature_assembly/contracts.py` `src/pet_stay_features/feature_assembly/validation.py` `src/pet_stay_features/feature_assembly/service.py` | `tests/test_feature_assembly_entry.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 版本生效时间窗重叠控制 | 同命名空间两个特征视图生效时间窗发生交叠；直觉处理易导致：查询按插入顺序随机命中共存版本 | 采用半开区间 `[effective_from, effective_until)` 交集检查并阻断 | `src/pet_stay_features/view_version_bridge/bridge_registry.py:31` | `tests/test_view_version_bridge.py::TestViewVersionBridge::test_overlapping_half_open_windows_rejected` |
| 并发更新乐观锁冲突拦截 | 并发换版或陈旧提交覆盖当前生效视图；直觉处理易导致：后写入无条件覆盖导致版本回退 | SQLite WAL 事务内 CAS 校验 `expected_lock_version`，冲突返回 409 | `src/pet_stay_features/core/kennel_wal.py:223` | `tests/test_view_version_bridge.py::TestViewVersionBridge::test_stale_lock_version_promotion_rejected` |
| 单趟方差归约与零方差保护 | 大偏移遥测值方差灾难性抵消与常数特征除零；直觉处理易导致：朴素 `E[x^2]-E[x]^2` 出现负值开方 `NaN` 或零方差除零 | 单趟中心化 Welford 递推并将 `eps` 置于 `sqrt(var + eps)` 内 | `src/pet_stay_features/kennel_slice_reader/ping_parser.py:23` | `tests/test_kennel_slice_reader.py::TestKennelSliceReader::test_welford_large_offset_avoids_catastrophic_cancellation` |
| 时序防穿越与折外隔离 | 全量数据或验证集标签泄漏进品种目标编码；直觉处理易导致：验证集或同折样本标签改变训练集特征编码 | 严格排除 `is_val_or_future` 且对第 `k` 折仅聚合 `fold != k` 统计量 | `src/pet_stay_features/breed_oof_encoder/oof_target_encoder.py:32` | `tests/test_breed_oof_encoder.py::TestBreedOofEncoder::test_oof_excludes_validation_and_same_fold_labels` |
| 空集与零正样本安全评测 | 空总笼数、零历史入住或零支持折桶导致 `0/0` 崩溃；直觉处理易导致：直接除法抛出 `ZeroDivisionError` 或误判高转化 | 显式空桶保护并返回 `EMPTY_CAGE_BUCKET` / `ZERO_STAY_HISTORY` / 先验回退 | `src/pet_stay_features/late_ping_quarantine/quarantine_gate.py:76` | `tests/test_late_ping_quarantine.py::TestLatePingQuarantine::test_empty_cage_bucket_quarantined_without_crash` |
| 置信度校准与分布外拒识 | 异常高温/高延迟分布外门店以高置信度混入推荐；直觉处理易导致：未校准分数对极端噪声给出高概率放行 | 对角 Mahalanobis 距离门限配合温度缩放自由能 `E(x) > tau` 拒识 | `src/pet_stay_features/new_host_fallback/hierarchical_shrinkage.py:58` | `tests/test_new_host_fallback.py::TestNewHostFallback::test_ood_anomalous_host_triggers_calibrated_energy_rejection` |
| 单条与拼批推理结果一致性 | 含填充位拼批推理与单条 `batch=1` 特征输出不一致；直觉处理易导致：填充零行污染批均值方差并改变有效门店得分 | 解析与推理阶段严格屏蔽 `is_pad` 掩码并锁定单样本统计量 | `src/pet_stay_features/kennel_slice_reader/ping_parser.py:156` | `tests/test_kennel_slice_reader.py::TestKennelSliceReader::test_batch_one_vs_padded_batch_invariance` |
| 版本与参数变更缓存自动失效 | 视图升级、策略改动或血缘成环后复用陈旧快照缓存；直觉处理易导致：特征版本推进后仍命中旧版快照并产生血缘死循环 | 三色 DFS 检环并以 `SHA-256(code, view, schema, encoder, policy)` 自动失效旧缓存 | `src/pet_stay_features/snapshot_key_cache/digest_cache.py:14` | `tests/test_snapshot_key_cache.py::TestSnapshotKeyCache::test_view_promotion_evicts_stale_snapshot_cache` |
| 业务时刻无生效视图 | 业务时刻落在所有视图生效窗之外（或仅命中未生效已排期视图）；直觉处理易导致：回退借用当前 ACTIVE 视图，用错误世代字段服务现网 | 严格半开窗仲裁返回空，入口返回 `UNSERVABLE/NO_EFFECTIVE_VIEW` 并附全部候选窗；仲裁只认生效窗不认状态 | `src/pet_stay_features/view_version_bridge/bridge_registry.py` `src/pet_stay_features/feature_assembly/service.py` | `tests/test_feature_assembly_entry.py::TestBusinessTimeAssemblyEntry::test_no_covering_window_returns_unservable_without_borrowing_active` |
| 跨代迁移跳级套变换与坏户连带批处理 | 三代字段演进时跳过中间视图、把末代缩放偏移一次套到旧字段；或必填源特征缺失/空置率越界时补零继续打分并使整批失败 | 沿 `parent_view_id` 根→目标逐代执行仿射变换并记录阶段轨迹；装配前户级闸门仅拒该户（原因码+缺失字段），坏户不产包不入账，批次循环继续 | `src/pet_stay_features/view_version_bridge/bridge_registry.py` `src/pet_stay_features/feature_assembly/validation.py` `src/pet_stay_features/feature_assembly/service.py` | `tests/test_feature_assembly_entry.py::TestBusinessTimeAssemblyEntry::test_lineage_chain_applies_each_stage_scale_and_offset_in_order`、`test_missing_required_source_rejects_only_that_household`、`test_vacancy_rate_out_of_bounds_rejected_without_zero_fill` |

## 4. 核心不变式与一致性约束

- 批不变性不变量：`batch=1` 与包含 `is_pad=True` 填充行的混批推理输出误差 `< 1e-6`，且填充行不计入有效包与统计量。
- 隔离与零穿越不变量：OOF 编码绝不读取未来或验证折标签，已被隔离的 `QUARANTINED_OOD` / `QUARANTINED_EMPTY` 门店其 `allow_serving=False` 且 `ranking_score_hint == 0.0`。

## 5. 运行边界与非目标范围

- 当前在线特征包组装面向单机单库 SQLite WAL 特征视图调度，不包含跨多地域数据中心分布式一致性协议。
