from __future__ import annotations

from .resolution_bsl import (
    DependencyReference,
    dependency_identifiers,
    dependency_references,
    member_definition_lines,
)
from .resolution_paths import (
    canonical_common_module_path,
    match_sort_key,
    matching_common_modules,
    resolve_source_resource,
)

__all__ = [
    "DependencyReference",
    "canonical_common_module_path",
    "dependency_identifiers",
    "dependency_references",
    "match_sort_key",
    "matching_common_modules",
    "member_definition_lines",
    "resolve_source_resource",
]
