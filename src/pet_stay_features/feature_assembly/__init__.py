"""Business-time pet boarding feature assembly entry with replayable audit ledger."""

from pet_stay_features.feature_assembly.contracts import (
    ASSEMBLY_SERVABLE,
    ASSEMBLY_UNSERVABLE,
    AssemblyRequest,
    FeatureAssemblyResult,
    HostRejection,
    REASON_INVALID_SOURCE,
    REASON_MISSING_REQUIRED_SOURCE,
    REASON_NO_EFFECTIVE_VIEW,
    REASON_VACANCY_OUT_OF_RANGE,
    RESOLVE_PINNED,
    RESOLVE_WINDOW,
    SingleFeatureAssemblyResult,
    ViewResolution,
)
from pet_stay_features.feature_assembly.service import (
    FeatureAssemblyEntry,
    FeatureAssemblyService,
    assemble_feature_package,
    assemble_feature_packages,
    build_feature_assembly_entry,
)
from pet_stay_features.feature_assembly.validation import (
    DEFAULT_REQUIRED_SOURCE_FIELDS,
    SourceValidationIssue,
    validate_source_slice,
)

__all__ = [
    "ASSEMBLY_SERVABLE",
    "ASSEMBLY_UNSERVABLE",
    "AssemblyRequest",
    "DEFAULT_REQUIRED_SOURCE_FIELDS",
    "FeatureAssemblyEntry",
    "FeatureAssemblyResult",
    "FeatureAssemblyService",
    "HostRejection",
    "REASON_INVALID_SOURCE",
    "REASON_MISSING_REQUIRED_SOURCE",
    "REASON_NO_EFFECTIVE_VIEW",
    "REASON_VACANCY_OUT_OF_RANGE",
    "RESOLVE_PINNED",
    "RESOLVE_WINDOW",
    "SingleFeatureAssemblyResult",
    "SourceValidationIssue",
    "ViewResolution",
    "assemble_feature_package",
    "assemble_feature_packages",
    "build_feature_assembly_entry",
    "validate_source_slice",
]
