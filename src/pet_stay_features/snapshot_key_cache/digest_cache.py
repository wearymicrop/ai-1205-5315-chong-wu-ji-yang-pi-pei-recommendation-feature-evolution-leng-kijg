"""Config-digest cache key builder, stale eviction, and DAG cycle detector."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from pet_stay_features.core.kennel_wal import PetStayError, stable_json_digest
from pet_stay_features.snapshot_key_cache.contracts import (
    LineageValidationResult,
    SnapshotKeySpec,
)


def build_snapshot_key_spec(
    code_version: str,
    view_id: str,
    view_version: int,
    schema_digest: str,
    encoder_digest: str,
    policy_digest: str,
    host_id: str,
    input_payload: Mapping[str, Any],
) -> SnapshotKeySpec:
    """Compute SHA-256 config_digest and input-bound snapshot_key."""
    config_digest = stable_json_digest(
        {
            "code_version": code_version,
            "view_id": view_id,
            "view_version": int(view_version),
            "schema_digest": schema_digest,
            "encoder_digest": encoder_digest,
            "policy_digest": policy_digest,
        }
    )
    snapshot_key = stable_json_digest(
        {
            "config_digest": config_digest,
            "host_id": host_id,
            "input": dict(input_payload),
        }
    )
    return SnapshotKeySpec(
        code_version=code_version,
        view_id=view_id,
        view_version=int(view_version),
        schema_digest=schema_digest,
        encoder_digest=encoder_digest,
        policy_digest=policy_digest,
        config_digest=config_digest,
        snapshot_key=snapshot_key,
    )


def validate_feature_dag(dependencies: Mapping[str, Sequence[str]]) -> LineageValidationResult:
    """Run three-color DFS cycle detection and topological sort over feature lineage DAG."""
    state: dict[str, int] = {}
    stack: list[str] = []
    order: list[str] = []

    def dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack.append(node)
        for dep in sorted(dependencies.get(node, ())):
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                idx = stack.index(dep)
                return stack[idx:] + [dep]
            if dep_state == 0:
                cycle = dfs(dep)
                if cycle is not None:
                    return cycle
        stack.pop()
        state[node] = 2
        order.append(node)
        return None

    for node in sorted(dependencies):
        if state.get(node, 0) == 0:
            found_cycle = dfs(node)
            if found_cycle is not None:
                return LineageValidationResult(
                    acyclic=False,
                    topological_order=(),
                    cycle_path=tuple(found_cycle),
                )
    return LineageValidationResult(
        acyclic=True,
        topological_order=tuple(order),
        cycle_path=(),
    )


def assert_acyclic_lineage(dependencies: Mapping[str, Sequence[str]]) -> LineageValidationResult:
    """Validate lineage graph and raise PetStayError if any directed cycle exists."""
    res = validate_feature_dag(dependencies)
    if not res.acyclic:
        raise PetStayError(
            "LINEAGE_CYCLE_DETECTED",
            f"Feature computation graph contains cycle: {' -> '.join(res.cycle_path)}",
            {"cycle_path": list(res.cycle_path)},
        )
    return res
