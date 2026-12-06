"""Half-open interval validation, DAG lineage checking, and cross-generation bridging."""

from __future__ import annotations

import json
import math
from typing import Mapping, Sequence

from pet_stay_features.core.kennel_wal import PetStayError, parse_utc_timestamp, stable_json_digest
from pet_stay_features.view_version_bridge.contracts import (
    BridgeApplicationReport,
    ChainBridgeReport,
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


def select_view_at_business_time(
    business_time_utc: str,
    existing_views: Sequence[FeatureViewContract],
) -> FeatureViewContract | None:
    """Select the unique view governing a business moment purely by half-open window.

    Lifecycle status (legacy ``RETIRED`` / active ``ACTIVE`` / scheduled ``STAGED``) is
    deliberately ignored: a scheduled view whose ``[effective_from, effective_until)``
    contains the business moment governs, while any view not yet effective (or already
    expired) does not serve. Returns ``None`` when no window covers the moment; callers
    must surface an unservable result instead of borrowing the ACTIVE view.
    """
    target = parse_utc_timestamp(business_time_utc)
    matches = [
        view
        for view in existing_views
        if parse_utc_timestamp(view.effective_from) <= target < parse_utc_timestamp(view.effective_until)
    ]
    if not matches:
        return None
    # Registration invariant forbids overlapping windows in one namespace, so there is at
    # most one match. The tie-break only matters for explicitly overlap-exempt registrations:
    # the latest effective start (then highest version) wins deterministically.
    matches.sort(
        key=lambda v: (
            parse_utc_timestamp(v.effective_from),
            int(v.version_num),
            v.view_id,
        ),
        reverse=True,
    )
    return matches[0]


def build_view_lineage(
    target_view: FeatureViewContract,
    views_by_id: Mapping[str, FeatureViewContract],
) -> list[FeatureViewContract]:
    """Walk ``parent_view_id`` links from the target back to the root and return root->target.

    Every intermediate generation must be present: a broken parent link raises
    ``VIEW_LINEAGE_BROKEN`` so migration can never silently skip a stage and collapse
    several affine transforms into one hop.
    """
    chain_reversed: list[FeatureViewContract] = []
    cursor: FeatureViewContract | None = target_view
    seen: set[str] = set()
    while cursor is not None:
        if cursor.view_id in seen:
            raise PetStayError(
                "LINEAGE_CYCLE_DETECTED",
                f"Feature view lineage cycle detected at {cursor.view_id}",
                {"cycle_view_id": cursor.view_id},
            )
        seen.add(cursor.view_id)
        chain_reversed.append(cursor)
        parent_id = cursor.parent_view_id
        if not parent_id:
            break
        parent = views_by_id.get(parent_id)
        if parent is None:
            raise PetStayError(
                "VIEW_LINEAGE_BROKEN",
                (
                    f"View {cursor.view_id} (v{cursor.version_num}) declares parent {parent_id} "
                    "which is not registered; intermediate view cannot be skipped"
                ),
                {"view_id": cursor.view_id, "missing_parent_view_id": parent_id},
            )
        cursor = parent
    chain_reversed.reverse()
    return chain_reversed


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


def apply_lineage_bridges(
    raw_features: Mapping[str, float],
    target_view: FeatureViewContract,
    views_by_id: Mapping[str, FeatureViewContract],
) -> ChainBridgeReport:
    """Migrate features through every intermediate view in lineage order.

    Each stage applies only its own ``FeatureBridgeMapping`` affine transform
    ``out = source * scale + offset`` to the value carried from the previous generation.
    This prevents the failure mode where a v1->v3 direct hop applies the final scale/offset
    to the raw legacy field in one shot (skipping the v2 unit/calibration stage). The
    cumulative value map keeps both old and new field names available, so inputs carrying
    any generation's field are accepted (new-field passthrough is honored stage by stage).
    """
    chain = build_view_lineage(target_view, views_by_id)

    values: dict[str, float] = {}
    for key, val in raw_features.items():
        try:
            numeric = float(val)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if math.isfinite(numeric):
            values[str(key)] = numeric

    applied_rules: list[str] = []
    missing_filled: list[str] = []
    stage_trace: list[dict[str, object]] = []

    for stage in chain:
        stage_outputs: dict[str, float] = {}
        stage_rule_trace: list[dict[str, object]] = []
        bridge_by_target = {rule.target_field: rule for rule in stage.bridges}

        for target_field in stage.feature_fields:
            # The input (or an earlier lineage stage) already provides this generation's
            # field: keep it compatible with both legacy and new view field names.
            if target_field in values:
                stage_outputs[target_field] = values[target_field]
                continue

            rule = bridge_by_target.get(target_field)
            if rule is not None and rule.source_field in values:
                source_value = values[rule.source_field]
                output_value = source_value * rule.scale + rule.offset
                stage_outputs[target_field] = output_value
                label = f"{rule.source_field}->{target_field}@{stage.view_id}"
                applied_rules.append(label)
                stage_rule_trace.append(
                    {
                        "stage_view_id": stage.view_id,
                        "stage_version": stage.version_num,
                        "source_field": rule.source_field,
                        "target_field": target_field,
                        "scale": rule.scale,
                        "offset": rule.offset,
                        "source_value": round(source_value, 9),
                        "output_value": round(output_value, 9),
                    }
                )
            elif rule is not None:
                stage_outputs[target_field] = float(rule.default_value)
                missing_filled.append(target_field)
                applied_rules.append(f"default:{target_field}@{stage.view_id}")
            else:
                stage_outputs[target_field] = 0.0
                missing_filled.append(target_field)

        # Merge only after the whole stage is projected so sibling rules never chain
        # inside one view; transforms compose strictly across adjacent generations.
        values.update(stage_outputs)
        stage_trace.append(
            {
                "view_id": stage.view_id,
                "version_num": stage.version_num,
                "feature_fields": list(stage.feature_fields),
                "rules": stage_rule_trace,
            }
        )

    bridged = {
        field: round(float(values[field]), 6)
        for field in target_view.feature_fields
        if field in values
    }
    return ChainBridgeReport(
        target_view_id=target_view.view_id,
        target_version=target_view.version_num,
        schema_digest=target_view.schema_digest,
        bridged_features=bridged,
        applied_rules=tuple(applied_rules),
        missing_fields_filled=tuple(missing_filled),
        lineage_path=tuple(view.view_id for view in chain),
        stage_trace=tuple(stage_trace),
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
