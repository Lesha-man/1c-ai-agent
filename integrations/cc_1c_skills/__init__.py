"""Provider-neutral access to the pinned cc-1c-skills catalog."""

from .catalog import (
    PINNED_REVISION,
    UPSTREAM_REPOSITORY,
    LoadedSkill,
    SkillCatalog,
    SkillCatalogError,
    SkillCatalogErrorKind,
    SkillDescriptor,
    SkillProvenance,
)

__all__ = [
    "PINNED_REVISION",
    "UPSTREAM_REPOSITORY",
    "LoadedSkill",
    "SkillCatalog",
    "SkillCatalogError",
    "SkillCatalogErrorKind",
    "SkillDescriptor",
    "SkillProvenance",
]
