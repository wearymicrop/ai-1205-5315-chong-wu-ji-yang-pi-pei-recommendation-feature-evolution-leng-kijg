"""New boarding host cold-start hierarchical shrinkage and OOD calibration gate."""

from pet_stay_features.new_host_fallback.contracts import (
    ColdStartFallbackResult,
    HierarchicalPriorTable,
)
from pet_stay_features.new_host_fallback.service import NewHostFallbackService

__all__ = [
    "ColdStartFallbackResult",
    "HierarchicalPriorTable",
    "NewHostFallbackService",
]
