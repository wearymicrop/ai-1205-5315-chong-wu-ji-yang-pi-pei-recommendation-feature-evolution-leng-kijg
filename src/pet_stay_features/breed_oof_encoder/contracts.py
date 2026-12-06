"""Data contracts for strict Out-of-Fold breed x cage_tier target encoding."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class OOFStayRecord:
    """Historical pet stay training or held-out validation record."""

    stay_id: str
    fold_id: int
    breed_group: str
    cage_tier: str
    stay_days: int
    booked: int
    is_val_or_future: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OOFEncodedRow:
    """Single row OOF encoded target feature computed strictly from out-of-fold stats."""

    stay_id: str
    fold_id: int
    group_key: str
    encoded_score: float
    out_of_fold_support: int
    fallback_tier: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OOFEncoderArtifact:
    """Fitted OOF target encoder state and immutable SHA-256 parameter digest."""

    global_prior: float
    smoothing_m: float
    num_folds: int
    group_stats: dict[str, tuple[int, int]]
    breed_stats: dict[str, tuple[int, int]]
    oof_rows: tuple[OOFEncodedRow, ...]
    encoder_digest: str
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "global_prior": self.global_prior,
            "smoothing_m": self.smoothing_m,
            "num_folds": self.num_folds,
            "group_stats": {k: list(v) for k, v in self.group_stats.items()},
            "breed_stats": {k: list(v) for k, v in self.breed_stats.items()},
            "oof_rows": [r.to_dict() for r in self.oof_rows],
            "encoder_digest": self.encoder_digest,
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class BreedEncodingResult:
    """Inference-time OOF smoothed breed encoding score for a boarding host."""

    host_id: str
    group_key: str
    breed_oof_score: float
    support_count: int
    fallback_tier: str
    encoder_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
