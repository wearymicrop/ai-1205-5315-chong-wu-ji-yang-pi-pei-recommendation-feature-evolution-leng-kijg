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
- `src/pet_stay_features/cli.py`：`demo`、`degraded`、`assemble`、`replay` 命令行接口
- `src/pet_stay_features/server.py`：`ThreadingHTTPServer` 多路由 JSON HTTP 服务（端口 `18415`）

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
