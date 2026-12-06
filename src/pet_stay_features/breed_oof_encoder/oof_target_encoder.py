"""Strict Out-of-Fold Bayesian m-estimate target encoding without leakage."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Mapping, Sequence

from pet_stay_features.breed_oof_encoder.contracts import (
    BreedEncodingResult,
    OOFEncodedRow,
    OOFEncoderArtifact,
    OOFStayRecord,
)
from pet_stay_features.core.kennel_wal import stable_json_digest


def coerce_stay_record(raw: OOFStayRecord | Mapping[str, Any]) -> OOFStayRecord:
    """Convert raw dict or OOFStayRecord into validated OOFStayRecord."""
    if isinstance(raw, OOFStayRecord):
        return raw
    return OOFStayRecord(
        stay_id=str(raw["stay_id"]),
        fold_id=int(raw["fold_id"]),
        breed_group=str(raw["breed_group"]).strip().upper(),
        cage_tier=str(raw["cage_tier"]).strip().upper(),
        stay_days=max(1, int(raw.get("stay_days", 1))),
        booked=1 if int(raw.get("booked", 0)) > 0 else 0,
        is_val_or_future=bool(raw.get("is_val_or_future", False)),
    )


def fit_oof_target_encoder(
    records: Sequence[OOFStayRecord | Mapping[str, Any]],
    smoothing_m: float = 12.0,
    num_folds: int = 5,
) -> OOFEncoderArtifact:
    """Fit Bayesian-smoothed OOF target encoder using ONLY non-validation training folds."""
    parsed = [coerce_stay_record(r) for r in records]
    train_rows = [r for r in parsed if not r.is_val_or_future]
    diagnostics: list[str] = []

    if not train_rows:
        diagnostics.append("EMPTY_TRAINING_SET")
        digest = stable_json_digest({"global_prior": 0.5, "m": smoothing_m, "folds": num_folds, "groups": {}})
        return OOFEncoderArtifact(
            global_prior=0.5,
            smoothing_m=smoothing_m,
            num_folds=num_folds,
            group_stats={},
            breed_stats={},
            oof_rows=(),
            encoder_digest=digest,
            diagnostics=tuple(diagnostics),
        )

    total_n = len(train_rows)
    total_y = sum(r.booked for r in train_rows)
    global_prior = total_y / float(total_n)

    fold_totals: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    group_totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    breed_totals: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    group_fold: dict[tuple[str, int], list[int]] = defaultdict(lambda: [0, 0])
    breed_fold: dict[tuple[str, int], list[int]] = defaultdict(lambda: [0, 0])

    for row in train_rows:
        gkey = f"{row.breed_group}::{row.cage_tier}"
        fold_totals[row.fold_id][0] += 1
        fold_totals[row.fold_id][1] += row.booked
        group_totals[gkey][0] += 1
        group_totals[gkey][1] += row.booked
        breed_totals[row.breed_group][0] += 1
        breed_totals[row.breed_group][1] += row.booked
        group_fold[(gkey, row.fold_id)][0] += 1
        group_fold[(gkey, row.fold_id)][1] += row.booked
        breed_fold[(row.breed_group, row.fold_id)][0] += 1
        breed_fold[(row.breed_group, row.fold_id)][1] += row.booked

    oof_rows: list[OOFEncodedRow] = []
    for row in train_rows:
        gkey = f"{row.breed_group}::{row.cage_tier}"
        f_cnt, f_sum = fold_totals[row.fold_id]
        excl_total_n = total_n - f_cnt
        excl_total_y = total_y - f_sum

        if excl_total_n <= 0:
            prior_excl = 0.5
            if "SINGLE_FOLD_PRIOR_FALLBACK" not in diagnostics:
                diagnostics.append("SINGLE_FOLD_PRIOR_FALLBACK")
        else:
            prior_excl = excl_total_y / float(excl_total_n)

        g_all_n, g_all_y = group_totals[gkey]
        gf_n, gf_y = group_fold[(gkey, row.fold_id)]
        excl_gn = g_all_n - gf_n
        excl_gy = g_all_y - gf_y

        if excl_gn > 0:
            encoded = (excl_gy + smoothing_m * prior_excl) / (excl_gn + smoothing_m)
            support = excl_gn
            tier = "GROUP_OOF"
        else:
            b_all_n, b_all_y = breed_totals[row.breed_group]
            bf_n, bf_y = breed_fold[(row.breed_group, row.fold_id)]
            excl_bn = b_all_n - bf_n
            excl_by = b_all_y - bf_y
            if excl_bn > 0:
                encoded = (excl_by + smoothing_m * prior_excl) / (excl_bn + smoothing_m)
                support = excl_bn
                tier = "BREED_OOF_FALLBACK"
            else:
                encoded = prior_excl
                support = 0
                tier = "GLOBAL_PRIOR_OOF"
                if "EMPTY_OOF_BUCKET" not in diagnostics:
                    diagnostics.append("EMPTY_OOF_BUCKET")

        oof_rows.append(
            OOFEncodedRow(
                stay_id=row.stay_id,
                fold_id=row.fold_id,
                group_key=gkey,
                encoded_score=round(encoded, 8),
                out_of_fold_support=support,
                fallback_tier=tier,
            )
        )

    group_frozen = {k: (v[0], v[1]) for k, v in sorted(group_totals.items())}
    breed_frozen = {k: (v[0], v[1]) for k, v in sorted(breed_totals.items())}
    digest = stable_json_digest(
        {
            "global_prior": round(global_prior, 8),
            "smoothing_m": smoothing_m,
            "num_folds": num_folds,
            "group_stats": group_frozen,
            "breed_stats": breed_frozen,
        }
    )
    return OOFEncoderArtifact(
        global_prior=global_prior,
        smoothing_m=smoothing_m,
        num_folds=num_folds,
        group_stats=group_frozen,
        breed_stats=breed_frozen,
        oof_rows=tuple(oof_rows),
        encoder_digest=digest,
        diagnostics=tuple(diagnostics),
    )


def score_host_with_oof(
    artifact: OOFEncoderArtifact,
    host_id: str,
    breed_group: str,
    cage_tier: str,
) -> BreedEncodingResult:
    """Compute smoothed inference encoding for a host using fitted training-only OOF artifact."""
    b_norm = breed_group.strip().upper()
    c_norm = cage_tier.strip().upper()
    gkey = f"{b_norm}::{c_norm}"
    m = artifact.smoothing_m
    prior = artifact.global_prior

    if gkey in artifact.group_stats:
        cnt, pos = artifact.group_stats[gkey]
        score = (pos + m * prior) / (cnt + m)
        tier = "GROUP_TRAIN"
        support = cnt
    elif b_norm in artifact.breed_stats:
        cnt, pos = artifact.breed_stats[b_norm]
        score = (pos + m * prior) / (cnt + m)
        tier = "BREED_FALLBACK"
        support = cnt
    else:
        score = prior
        tier = "GLOBAL_PRIOR"
        support = 0

    return BreedEncodingResult(
        host_id=host_id,
        group_key=gkey,
        breed_oof_score=round(score, 8),
        support_count=support,
        fallback_tier=tier,
        encoder_digest=artifact.encoder_digest,
    )
