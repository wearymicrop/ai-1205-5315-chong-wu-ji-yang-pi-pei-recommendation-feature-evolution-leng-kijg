# 规格契约 · `pet_stay_features`

## 1. 子包依赖与单向有向无环图（DAG）

1. `kennel_slice_reader` → 仅依赖 `core.kennel_wal`。输入原始遥测批或单条样本（支持可选 `is_pad` 掩码），输出 `TelemetrySliceBatch` 与 Welford 在线标准化向量。
2. `view_version_bridge` → 仅依赖 `core.kennel_wal`。管理特征视图契约 `[effective_from, effective_until)` 半开区间与乐观锁状态迁移，输出 `ViewBridgePlan` 与迁移后特征字典。
3. `late_ping_quarantine` → 依赖 `core.kennel_wal`、`kennel_slice_reader.contracts`。执行迟到水位判定、空笼/零分母安全保护与基于斜向 Mahalanobis 距离的 OOD 异常门店隔离。
4. `breed_oof_encoder` → 依赖 `core.kennel_wal`、`kennel_slice_reader.contracts`、`view_version_bridge.contracts`。基于严格折外分组（仅用 `fold != k` 统计）拟合贝叶斯平滑目标编码并输出 `BreedEncodingResult`。
5. `new_host_fallback` → 依赖 `core.kennel_wal`、`kennel_slice_reader.contracts`、`late_ping_quarantine.contracts`、`breed_oof_encoder.contracts`。对低样本新店执行城市×笼型层级经验贝叶斯收缩，结合温度校准自由能判定 OOD 拒识。
6. `snapshot_key_cache` → 依赖 `core.kennel_wal`、`view_version_bridge.service`。检验特征血缘有向无环图并维护基于 `SHA-256(code_version, view_version, schema_digest, encoder_digest, policy_digest)` 的快照缓存。
7. `pet_feature_ledger` → 依赖各业务子包公开 `service`/`contracts`，汇总输出 `RankingFeaturePacket`，写入不可变 WAL 账本并提供跨版本回放漂移核验。
8. `feature_assembly`（业务时刻装配入口）→ 依赖 `pet_feature_ledger.service`、`view_version_bridge.service`、`core.kennel_wal`、`kennel_slice_reader.contracts`。按业务时刻仅依半开生效窗仲裁视图（严格选择，无窗返回 `UNSERVABLE/NO_EFFECTIVE_VIEW`，不借用 ACTIVE），执行必填源特征与空置率边界闸门，沿父视图血缘逐代套用仿射桥接，并以 `assembly_audit` 表记录批级/拒户/不可服务决策。

## 2. 核心数学与数值不变量

- **Welford 单趟在线方差**：递推 $\delta = x_i - \mu_{i-1}$，$\mu_i = \mu_{i-1} + \delta / i$，$M_{2,i} = M_{2,i-1} + \delta (x_i - \mu_i)$，标准化分母为 $\sqrt{\max(M_2 / n, 0) + \varepsilon}$，避免大偏移（如 `1e5 + 1e-4`）相减抵消或零方差除零。
- **严格折外目标编码（OOF）**：对第 $k$ 折样本分组 $(b, c)$，编码值 $e_k = \frac{S_{-k} + m \cdot \bar{y}_{-k}}{N_{-k} + m}$，其中 $S_{-k}, N_{-k}, \bar{y}_{-k}$ 严格排除当前折与未知未来测试集；若 $N_{-k}=0$ 则安全回退全局先验 $\bar{y}_{-k}$。
- **新店冷启层级收缩**：当门店样本数 $n < n_{\min}$，融合权重 $\alpha = \frac{n}{n + m_{\text{cold}}}$，输出 $\hat{p}_{\text{host}} = \alpha \cdot \bar{y}_{\text{host}} + (1 - \alpha) \cdot p_{\text{city,tier}}$。
- **批不变性（Batch Invariance）**：单条推理（`batch=1`）与混杂填充位的多条拼批推理（`batch=N`）在非掩码位置的输出特征误差 `< 1e-6`。
- **缓存失效键**：`snapshot_key = SHA256(code_version, view_version, schema_digest, encoder_digest, policy_digest)`，任一视图版本或策略变更即自动失效重算。

## 3. 异常与隔离原因码表

| 原因码 | 触发场景 |
|---|---|
| `VIEW_WINDOW_OVERLAP` | 同一命名空间两版特征视图半开生效区间 `[effective_from, effective_until)` 重叠 |
| `STALE_LOCK_CONFLICT` | 视图换版提交的 `expected_lock_version` 与库内当前锁版本不匹配 |
| `LATE_PING_WATERMARK` | 遥测时间戳早于水位线减去最大允许迟到窗口 |
| `EMPTY_CAGE_BUCKET` | 门店总笼位数为 0 或训练折内某分类桶样本数为 0 |
| `OOD_HOST_REJECTED` | 门店传感器或响应特征偏移超出 OOD 距离/自由能门限 |
| `LINEAGE_CYCLE_DETECTED` | 特征视图跨代桥接或派生血缘图存在有向环 |
| `STALE_SNAPSHOT_EVICTED` | 视图版本或编码器参数摘要变更导致旧特征快照键失效 |
| `NO_EFFECTIVE_VIEW` | 业务时刻不被任何旧版/现役/已排期视图的半开生效窗覆盖；入口返回 `UNSERVABLE`，禁止借用 ACTIVE 视图 |
| `MISSING_REQUIRED_SOURCE_FEATURE` | 装配前必填源特征缺失或为 `null`/空串；该户被拒，不补零打分 |
| `VACANCY_RATE_OUT_OF_RANGE` | 显式 `vacancy_rate` 或由 `vacant_cages/total_cages` 计算的空置率超出 `[vacancy_rate_min, vacancy_rate_max]`（默认 `[0,1]`，含 `total_cages<=0`、负数、`vacant>total`）；该户被拒 |
| `VIEW_LINEAGE_BROKEN` | 目标视图声明的 `parent_view_id` 未注册，中间视图缺失，禁止跳过血缘逐代变换 |
| `INVALID_BUSINESS_TIME` | 业务时刻时间戳无法解析或为空 |

## 4. 业务时刻装配与跨代迁移不变量

- **仅按生效窗仲裁**：`select_view_at(business_time)` 在同命名空间全部视图中选取满足 `effective_from <= business_time < effective_until` 的唯一视图，完全不参考 `status`（`STAGED/ACTIVE/RETIRED`）；无匹配返回 `None`，入口产出 `status=UNSERVABLE`、`reason_code=NO_EFFECTIVE_VIEW`，且不读取 `get_active_view()` 兜底。
- **血缘逐代仿射迁移**：设血缘根→目标为 `V1 -> V2 -> ... -> Vk`，第 `j` 代桥接对其目标字段执行 $x_{j} = x_{j-1}\cdot s_j + o_j$（$s_j,o_j$ 为该代 `FeatureBridgeMapping` 的 `scale/offset`），累计值字典同时保留历代字段名；禁止用一条 `V1->Vk` 规则把全部缩放偏移一次套完。迁移轨迹（每代源值/输出值/规则标签）进入包诊断与台账信封，回放时按同一血缘重算。
- **户级隔离闸门**：必填源特征与空置率校验在解析/打分之前执行；失败户进入 `FeatureAssemblyResult.rejections`（含原因码与缺失字段），不产生 `RankingFeaturePacket`、不写特征台账、不参与缓存；同批其余户正常装配，批处理不因单户异常中断。
- **双时间语义**：`business_time_utc` 决定视图仲裁与台账业务时刻；`watermark_utc`（缺省等于业务时刻）仅用于迟到水位判定，二者可不同。
- **台账可回放**：业务时刻入口产出的包在 `feature_ledger.packet_json` 中追加 `business_time_utc` 与 `assembly_bridge="lineage"`；`replay_entry` 据此固定原记录视图并以逐代桥接重放，漂移核验仍为 `EXACT_REPLAY_MATCH`。批级、拒户与不可服务决策另写入 `assembly_audit` 表。
