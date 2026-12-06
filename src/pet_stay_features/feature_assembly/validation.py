"""Pre-scoring source gates for the business-time feature assembly entry.

Two hard rules are enforced before any feature is scored:

1. Every required source field must be present and non-null. Missing fields are never
   silently replaced by zeros and fed into the ranker.
2. The vacancy rate (``vacant_cages / total_cages`` or an explicit ``vacancy_rate``)
   must lie inside the configured plausible interval (default ``[0.0, 1.0]``).

A failed gate rejects only the affected household; the batch loop continues with the
remaining hosts.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from pet_stay_features.feature_assembly.contracts import (
    REASON_INVALID_SOURCE,
    REASON_MISSING_REQUIRED_SOURCE,
    REASON_VACANCY_OUT_OF_RANGE,
)
from pet_stay_features.kennel_slice_reader.contracts import KennelSlice

#: Source fields without which the ranking package cannot be produced truthfully.
#: Categorical fields (city/tier/breed) keep their documented safe defaults and have
#: dedicated fallback encoders, so they are not part of the hard numeric gate.
DEFAULT_REQUIRED_SOURCE_FIELDS: tuple[str, ...] = (
    "host_id",
    "vacant_cages",
    "total_cages",
    "response_sec",
    "temp_c",
    "humidity_pct",
    "stay_count",
    "booked_count",
    "ping_ts",
)

_NUMERIC_SOURCE_FIELDS: tuple[str, ...] = (
    "response_sec",
    "temp_c",
    "humidity_pct",
    "stay_count",
    "booked_count",
)


@dataclass(frozen=True)
class SourceValidationIssue:
    """Machine-readable validation failure for one raw household record."""

    reason_code: str
    message: str
    missing_fields: tuple[str, ...]
    observed: dict[str, Any]

    def to_rejection_kwargs(self) -> dict[str, Any]:
        return {
            "reason_code": self.reason_code,
            "message": self.message,
            "missing_fields": self.missing_fields,
            "observed": dict(self.observed),
        }


def _present(raw: Mapping[str, Any], field_name: str) -> bool:
    return field_name in raw and raw[field_name] is not None


def _coerce_finite_float(value: Any) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def validate_source_slice(
    raw_slice: KennelSlice | Mapping[str, Any],
    *,
    vacancy_rate_min: float = 0.0,
    vacancy_rate_max: float = 1.0,
    required_fields: Sequence[str] = DEFAULT_REQUIRED_SOURCE_FIELDS,
) -> SourceValidationIssue | None:
    """Return a :class:`SourceValidationIssue` when the household must be rejected.

    Returns ``None`` when the record is safe to hand to the feature pipeline.
    """
    raw = raw_slice.to_dict() if isinstance(raw_slice, KennelSlice) else raw_slice
    if not isinstance(raw, Mapping):
        return SourceValidationIssue(
            REASON_INVALID_SOURCE,
            f"source slice must be a mapping, got {type(raw_slice).__name__}",
            (),
            {"type": type(raw_slice).__name__},
        )

    required = tuple(required_fields)
    missing_fields = tuple(
        field_name for field_name in required if not _present(raw, field_name)
    )
    observed: dict[str, Any] = {
        key: raw.get(key)
        for key in ("host_id", "vacancy_rate", "vacant_cages", "total_cages")
        if key in raw
    }

    # Vacancy gate takes precedence when a vacancy signal is present but impossible;
    # an absent vacancy signal is reported together with the missing required fields.
    if _present(raw, "vacancy_rate"):
        rate = _coerce_finite_float(raw["vacancy_rate"])
        if rate is None or rate < vacancy_rate_min or rate > vacancy_rate_max:
            return SourceValidationIssue(
                REASON_VACANCY_OUT_OF_RANGE,
                (
                    f"vacancy_rate={raw['vacancy_rate']!r} is outside "
                    f"[{vacancy_rate_min}, {vacancy_rate_max}]"
                ),
                missing_fields,
                {**observed, "vacancy_rate": raw["vacancy_rate"]},
            )
    elif _present(raw, "vacant_cages") and _present(raw, "total_cages"):
        vacant = _coerce_finite_float(raw["vacant_cages"])
        total = _coerce_finite_float(raw["total_cages"])
        if vacant is None or total is None:
            return SourceValidationIssue(
                REASON_VACANCY_OUT_OF_RANGE,
                "vacant_cages/total_cages must be finite numbers",
                missing_fields,
                observed,
            )
        if total <= 0 or vacant < 0:
            return SourceValidationIssue(
                REASON_VACANCY_OUT_OF_RANGE,
                f"invalid cage counts vacant_cages={vacant}, total_cages={total} "
                "(total must be positive and vacant non-negative)",
                missing_fields,
                {**observed, "vacant_cages": vacant, "total_cages": total},
            )
        rate = vacant / total
        if rate < vacancy_rate_min or rate > vacancy_rate_max:
            return SourceValidationIssue(
                REASON_VACANCY_OUT_OF_RANGE,
                (
                    f"computed vacancy_rate={rate:.6f} (vacant={vacant:g}, total={total:g}) "
                    f"is outside [{vacancy_rate_min}, {vacancy_rate_max}]"
                ),
                missing_fields,
                {**observed, "vacancy_rate": round(rate, 9)},
            )

    if missing_fields:
        return SourceValidationIssue(
            REASON_MISSING_REQUIRED_SOURCE,
            f"missing required source feature(s): {', '.join(missing_fields)}",
            missing_fields,
            observed,
        )

    host_id = str(raw.get("host_id", "")).strip()
    if not host_id:
        return SourceValidationIssue(
            REASON_MISSING_REQUIRED_SOURCE,
            "host_id is empty; cannot assemble a household feature package",
            ("host_id",),
            observed,
        )

    for field_name in _NUMERIC_SOURCE_FIELDS:
        if field_name in raw and raw[field_name] is not None:
            if _coerce_finite_float(raw[field_name]) is None:
                return SourceValidationIssue(
                    REASON_INVALID_SOURCE,
                    f"source feature '{field_name}' is not a finite number: {raw[field_name]!r}",
                    (field_name,),
                    {**observed, field_name: raw[field_name]},
                )

    ping_ts = raw.get("ping_ts")
    if ping_ts is not None and not str(ping_ts).strip():
        return SourceValidationIssue(
            REASON_MISSING_REQUIRED_SOURCE,
            "ping_ts is empty",
            ("ping_ts",),
            observed,
        )

    return None
