"""Half-open interval validation, DAG lineage checking, and cross-generation bridging."""

from __future__ import annotations

import json
from typing import Mapping, Sequence

from pet_stay_features.core.kennel_wal import PetStayError, parse_utc_timestamp, stable_json_digest
from pet_stay_features.view_version_bridge.contracts import (
    BridgeApplicationReport,
    FeatureBridgeMapping,
    FeatureViewContract,
    WindowOverlapDiagnostic,
)


def compute_schema_digest(
    feature_fields: Sequence[str],
    bridges: Sequence[FeatureBridgeMapping],
    parent_view_id: str | None = None,
) -> str:
    """Produce deterministic SHA-256 digest over fields, bridges, and parent link."""
    canonical = {
        "feature_fields": list(feature_fields),
        "bridges": [b.to_dict() for b in bridges],
        "parent_view_id": parent_view_id,
    }
    return stable_json_digest(canonical)


def check_half_open_overlap(
    candidate_id: str,
    candidate_from: str,
    candidate_until: str,
    existing_views: Sequence[FeatureViewContract],
) -> list[WindowOverlapDiagnostic]:
    """Detect half-open [effective_from, effective_until) interval intersections."""
    c_start = parse_utc_timestamp(candidate_from)
    c_end = parse_utc_timestamp(candidate_until)
    if c_end <= c_start:
        raise PetStayError(
            "INVALID_VIEW_WINDOW",
            f"effective_until ({candidate_until}) must be strictly after effective_from ({candidate_from})",
            {"view_id": candidate_id},
        )
    conflicts: list[WindowOverlapDiagnostic] = []
    for existing in existing_views:
        if existing.view_id == candidate_id:
            continue
        e_start = parse_utc_timestamp(existing.effective_from)
        e_end = parse_utc_timestamp(existing.effective_until)
        overlap_start = max(c_start, e_start)
        overlap_end = min(c_end, e_end)
        if overlap_start < overlap_end:
            conflicts.append(
                WindowOverlapDiagnostic(
                    candidate_view_id=candidate_id,
                    conflicting_view_id=existing.view_id,
                    overlap_start=overlap_start.isoformat().replace("+00:00", "Z"),
                    overlap_end=overlap_end.isoformat().replace("+00:00", "Z"),
                )
            )
    return conflicts


def detect_lineage_cycle(
    candidate_view_id: str,
    parent_view_id: str | None,
    existing_parents: Mapping[str, str | None],
) -> list[str] | None:
    """Return cycle path if adding candidate_view_id -> parent_view_id closes a directed cycle."""
    if parent_view_id is None:
        return None
    if parent_view_id == candidate_view_id:
        return [candidate_view_id, candidate_view_id]
    adjacency = dict(existing_parents)
    adjacency[candidate_view_id] = parent_view_id
    visited: list[str] = [candidate_view_id]
    cursor: str | None = parent_view_id
    seen = {candidate_view_id}
    while cursor is not None:
        visited.append(cursor)
        if cursor in seen:
            idx = visited.index(cursor)
            return visited[idx:]
        seen.add(cursor)
        cursor = adjacency.get(cursor)
    return None


def apply_feature_bridges(
    contract: FeatureViewContract,
    raw_features: Mapping[str, float],
) -> BridgeApplicationReport:
    """Project raw or legacy feature values onto target FeatureViewContract."""
    bridged: dict[str, float] = {}
    applied_rules: list[str] = []
    missing_filled: list[str] = []

    bridge_by_target = {b.target_field: b for b in contract.bridges}
    for target_field in contract.feature_fields:
        if target_field in raw_features:
            bridged[target_field] = float(raw_features[target_field])
            continue
        rule = bridge_by_target.get(target_field)
        if rule is not None and rule.source_field in raw_features:
            src_val = float(raw_features[rule.source_field])
            bridged[target_field] = (src_val * rule.scale) + rule.offset
            applied_rules.append(f"{rule.source_field}->{rule.target_field}")
        elif rule is not None:
            bridged[target_field] = float(rule.default_value)
            missing_filled.append(target_field)
            applied_rules.append(f"default:{target_field}")
        else:
            bridged[target_field] = 0.0
            missing_filled.append(target_field)

    return BridgeApplicationReport(
        target_view_id=contract.view_id,
        target_version=contract.version_num,
        schema_digest=contract.schema_digest,
        bridged_features=bridged,
        applied_rules=tuple(applied_rules),
        missing_fields_filled=tuple(missing_filled),
    )


def row_to_view_contract(row: Mapping[str, object]) -> FeatureViewContract:
    """Deserialize a SQLite feature_views row into FeatureViewContract."""
    raw_fields = json.loads(str(row["schema_json"]))
    raw_bridges = json.loads(str(row["bridges_json"]))
    bridges = tuple(
        FeatureBridgeMapping(
            source_field=str(b["source_field"]),
            target_field=str(b["target_field"]),
            scale=float(b.get("scale", 1.0)),
            offset=float(b.get("offset", 0.0)),
            default_value=float(b.get("default_value", 0.0)),
            required=bool(b.get("required", True)),
        )
        for b in raw_bridges
    )
    return FeatureViewContract(
        view_id=str(row["view_id"]),
        namespace=str(row["namespace"]),
        version_num=int(row["version_num"]),
        status=str(row["status"]),
        lock_version=int(row["lock_version"]),
        effective_from=str(row["effective_from"]),
        effective_until=str(row["effective_until"]),
        feature_fields=tuple(str(f) for f in raw_fields),
        bridges=bridges,
        schema_digest=str(row["schema_digest"]),
        parent_view_id=str(row["parent_view_id"]) if row.get("parent_view_id") is not None else None,
    )
