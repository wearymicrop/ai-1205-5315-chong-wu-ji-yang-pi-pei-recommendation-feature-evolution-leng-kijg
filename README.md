> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# pet_stay_features — 宠物寄养匹配推荐线上特征版本演进与缺失兜底引擎

面向宠物寄养平台实时召回与精排系统的纯 Python 3.11 标准库后端服务：将寄养门店实时空笼行为遥测切片解析并采用 Welford 单趟在线归约稳定标准化，通过半开时间窗契约与乐观锁推进特征视图版本并自动完成跨代字段桥接，结合严格折外平滑目标编码、新店冷启层级收缩与迟到/分布外门店隔离，生成哈希防陈旧缓存键保护的精排特征包与可回放审计台账。

## 模块结构

- `src/pet_stay_features/core/kennel_wal.py`：SQLite WAL 持久化、策略加载、乐观锁事务与特征视图/台账存储
- `src/pet_stay_features/kennel_slice_reader/`：实时空笼遥测解析、批内有效掩码切片与 Welford 在线标准化
- `src/pet_stay_features/view_version_bridge/`：特征视图版本注册、半开生效时间窗仲裁与跨代字段映射桥接
- `src/pet_stay_features/late_ping_quarantine/`：迟到水位隔离、零空笼桶保护与多维分布外门店拒识
- `src/pet_stay_features/breed_oof_encoder/`：严格折外（OOF）贝叶斯平滑犬猫品种目标编码器与零样本兜底
- `src/pet_stay_features/new_host_fallback/`：新店冷启层级收缩兜底、温度校准置信度与 OOD 拒识放行门
- `src/pet_stay_features/snapshot_key_cache/`：依赖图环路检查与基于视图/策略/编码器摘要的缓存失效键管理
- `src/pet_stay_features/pet_feature_ledger/`：精排特征包组装、WAL 落账与跨特征版本回放核验
- `src/pet_stay_features/feature_assembly/`：**业务时刻特征装配入口**——按 `[effective_from, effective_until)` 仅依生效窗仲裁旧版/现役/已排期视图，无窗即返回 `UNSERVABLE`（不借用现役视图）；沿父视图血缘逐代顺序套用缩放/偏移；必填源特征缺失或空置率越界仅拒该户（不补零打分、不连带整批），并写装配审计台账
- `src/pet_stay_features/cli.py`：`demo`、`degraded`、`assemble`、`assemble-at`、`replay` 命令行接口
- `src/pet_stay_features/server.py`：`ThreadingHTTPServer` 多路由 JSON HTTP 服务（端口 `18415`）

## 业务时刻装配语义（`feature_assembly`）

```python
from pet_stay_features.cli import PetStayEngine

engine = PetStayEngine("pet_stay.sqlite3", "configs/pet_stay_policy.json")
entry = engine.feature_assembly

# 业务时刻 2027-06-01：只按生效窗选中当时生效的视图（可能仍是 STAGED 已排期视图）
outcome = entry.assemble_one(host_slice_dict, business_time_utc="2027-06-01T10:00:00Z")
if outcome.packet is not None:
    packet = outcome.packet          # 精排特征包，已落 feature_ledger，可 replay
else:
    rejection = outcome.rejection    # MISSING_REQUIRED_SOURCE_FEATURE / VACANCY_RATE_OUT_OF_RANGE

# 批量：坏户进入 rejections，好户照常产出 packets，互不连带
batch = entry.assemble_batch(slice_list, business_time_utc="2026-12-05T10:00:00Z")
# 无任何视图窗覆盖业务时刻：batch.status == "UNSERVABLE"，reason_code == "NO_EFFECTIVE_VIEW"
```

- 视图仲裁**只看生效窗**，不看 `STAGED/ACTIVE/RETIRED` 状态；未到 `effective_from` 的已排期视图不服务现网。
- 三代视图 `v1(vacancy_rate) -> v2(vacancy_pct, ×100) -> v3(occupancy_index, ×0.1+0.25)` 会沿血缘逐代变换，不会跳过中间视图把末代缩放/偏移一次性套到旧字段；输入携带任意一代字段名均兼容。
- 每条精排包写入同一 SQLite WAL 台账（信封含 `business_time_utc` 与 `assembly_bridge=lineage`），`engine.ledger.replay_entry(ledger_id)` 可逐字回放；拒户与不可服务决策写入 `assembly_audit` 审计表。
- CLI：`python -m pet_stay_features.cli --db <db> assemble-at --host-id h1 --business-time 2026-06-01T10:00:00Z`，或 `assemble-at --input-json request.json`（支持 `slices` 批量）。HTTP：`POST /api/features/assemble-at`（别名 `/api/assembly/assemble`），审计 `GET /api/assembly/audit`。

## 快速运行

```bash
# 运行全部单元测试（Python 3.11 纯标准库）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行标准演示与异常退化场景 CLI
PYTHONPATH=src python3 -m pet_stay_features.cli demo
PYTHONPATH=src python3 -m pet_stay_features.cli degraded

# 启动 HTTP 服务
PYTHONPATH=src python3 -m pet_stay_features.server --host 127.0.0.1 --port 18415
```
