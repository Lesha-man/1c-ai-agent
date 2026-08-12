from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath

UPSTREAM_REPOSITORY = "Nikolay-Shirokov/cc-1c-skills"
PINNED_REVISION = "fddaca37e7ca1054be980e7438f2f71330540fd3"
REVISION_MARKER = ".cc-1c-skills-revision"

_SKILL_ROOTS = (
    PurePosixPath(".claude/skills"),
    PurePosixPath(".agents/skills"),
    PurePosixPath(".codex/skills"),
    PurePosixPath("skills"),
)
_DEFAULT_MAX_SKILL_BYTES = 128 * 1024
_DEFAULT_MAX_RESOURCE_BYTES = 2 * 1024 * 1024
_DEFAULT_MAX_RESOURCES = 256
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

DirectoryIdentity = tuple[int, int]


class SkillCatalogErrorKind(str, Enum):
    MATERIALIZATION_INVALID = "materialization_invalid"
    MALFORMED_SKILL = "malformed_skill"
    DUPLICATE_SKILL = "duplicate_skill"
    SIZE_LIMIT = "size_limit"
    NOT_FOUND = "not_found"
    UNSAFE_RESOURCE = "unsafe_resource"


class SkillCatalogError(RuntimeError):
    def __init__(
        self,
        kind: SkillCatalogErrorKind,
        message: str,
        *,
        path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.path = path


@dataclass(frozen=True, slots=True)
class SkillProvenance:
    repository: str
    revision: str
    source_path: str
    sha256: str


@dataclass(frozen=True, slots=True)
class SkillDescriptor:
    skill_id: str
    name: str
    description: str
    tags: tuple[str, ...]
    prerequisites: tuple[str, ...]
    source_path: str
    resources: tuple[str, ...]
    provenance: SkillProvenance


@dataclass(frozen=True, slots=True)
class LoadedResource:
    path: str
    text: str
    sha256: str


@dataclass(frozen=True, slots=True)
class LoadedSkill:
    descriptor: SkillDescriptor
    instruction: str
    resources: tuple[LoadedResource, ...]
    context_bytes: int


class SkillCatalog:
    """Read-only catalog over one materialized, pinned cc-1c-skills checkout."""

    def __init__(
        self,
        root: Path,
        *,
        max_skill_bytes: int = _DEFAULT_MAX_SKILL_BYTES,
        max_resource_bytes: int = _DEFAULT_MAX_RESOURCE_BYTES,
        max_resources: int = _DEFAULT_MAX_RESOURCES,
    ) -> None:
        if max_skill_bytes <= 0 or max_resource_bytes <= 0 or max_resources <= 0:
            raise ValueError("catalog bounds must be positive")
        self._root = Path(os.path.abspath(os.fspath(root)))
        self._max_skill_bytes = max_skill_bytes
        self._max_resource_bytes = max_resource_bytes
        self._max_resources = max_resources
        self._directory_identities: dict[str, DirectoryIdentity] = {}
        self._validate_materialization()
        self._skills = self._discover()

    @property
    def root(self) -> Path:
        return self._root

    def list(self) -> tuple[SkillDescriptor, ...]:
        return tuple(self._skills[key] for key in sorted(self._skills))

    def get(self, skill_id: str) -> SkillDescriptor:
        try:
            return self._skills[skill_id]
        except KeyError as exc:
            raise SkillCatalogError(
                SkillCatalogErrorKind.NOT_FOUND,
                f"unknown cc-1c skill: {skill_id}",
            ) from exc

    def search(
        self,
        query: str,
        *,
        tags: tuple[str, ...] = (),
    ) -> tuple[SkillDescriptor, ...]:
        normalized = query.casefold().strip()
        requested_tags = {tag.casefold() for tag in tags}
        matches: list[SkillDescriptor] = []
        for descriptor in self.list():
            haystack = " ".join(
                (
                    descriptor.skill_id,
                    descriptor.name,
                    descriptor.description,
                    *descriptor.tags,
                )
            ).casefold()
            if normalized and normalized not in haystack:
                continue
            if requested_tags and not requested_tags.issubset(
                {tag.casefold() for tag in descriptor.tags}
            ):
                continue
            matches.append(descriptor)
        return tuple(matches)

    def load(
        self,
        skill_id: str,
        *,
        resources: tuple[str, ...] = (),
        max_context_bytes: int = 256 * 1024,
    ) -> LoadedSkill:
        if max_context_bytes <= 0:
            raise ValueError("max_context_bytes must be positive")
        normalized_resources = tuple(_normalize_relative_resource(item) for item in resources)
        if len(normalized_resources) != len(set(normalized_resources)):
            raise ValueError("resources must not contain duplicate normalized paths")

        descriptor = self.get(skill_id)
        skill_dir = self._safe_path(PurePosixPath(descriptor.source_path).parent)
        instruction_path = skill_dir / "SKILL.md"
        instruction_bytes = self._read_regular(
            instruction_path,
            max_bytes=min(self._max_skill_bytes, max_context_bytes),
            kind=SkillCatalogErrorKind.MALFORMED_SKILL,
        )
        instruction_digest = hashlib.sha256(instruction_bytes).hexdigest()
        if instruction_digest != descriptor.provenance.sha256:
            raise SkillCatalogError(
                SkillCatalogErrorKind.MALFORMED_SKILL,
                f"skill instructions changed since catalog discovery: {descriptor.source_path}",
                path=descriptor.source_path,
            )
        instruction = self._decode_text(instruction_bytes, descriptor.source_path)
        total = len(instruction_bytes)

        allowed = set(descriptor.resources)
        loaded_resources: list[LoadedResource] = []
        for normalized in normalized_resources:
            if normalized not in allowed:
                raise SkillCatalogError(
                    SkillCatalogErrorKind.NOT_FOUND,
                    f"resource is not part of skill {skill_id}: {normalized}",
                    path=normalized,
                )
            remaining = max_context_bytes - total
            if remaining <= 0:
                raise SkillCatalogError(
                    SkillCatalogErrorKind.SIZE_LIMIT,
                    f"selected cc-1c skill context exceeds {max_context_bytes} bytes",
                )
            resource_path = skill_dir.joinpath(*PurePosixPath(normalized).parts)
            data = self._read_regular(
                resource_path,
                max_bytes=min(self._max_resource_bytes, remaining),
                kind=SkillCatalogErrorKind.UNSAFE_RESOURCE,
            )
            loaded_resources.append(
                LoadedResource(
                    path=normalized,
                    text=self._decode_text(data, normalized),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )
            total += len(data)

        return LoadedSkill(
            descriptor=descriptor,
            instruction=instruction,
            resources=tuple(loaded_resources),
            context_bytes=total,
        )

    def load_context(
        self,
        skill_ids: tuple[str, ...],
        *,
        resources: Mapping[str, tuple[str, ...]] | None = None,
        max_context_bytes: int = 512 * 1024,
    ) -> tuple[LoadedSkill, ...]:
        if max_context_bytes <= 0:
            raise ValueError("max_context_bytes must be positive")
        if len(skill_ids) != len(set(skill_ids)):
            raise ValueError("skill_ids must not contain duplicates")
        selected = resources or {}
        loaded: list[LoadedSkill] = []
        remaining = max_context_bytes
        for skill_id in skill_ids:
            if remaining <= 0:
                raise SkillCatalogError(
                    SkillCatalogErrorKind.SIZE_LIMIT,
                    f"selected cc-1c context exceeds {max_context_bytes} bytes",
                )
            skill = self.load(
                skill_id,
                resources=selected.get(skill_id, ()),
                max_context_bytes=remaining,
            )
            loaded.append(skill)
            remaining -= skill.context_bytes
        return tuple(loaded)

    def _validate_materialization(self) -> None:
        info = self._lstat(
            self._root,
            SkillCatalogErrorKind.MATERIALIZATION_INVALID,
            "cc-1c-skills root is unavailable",
        )
        self._record_directory(self._root, info, SkillCatalogErrorKind.MATERIALIZATION_INVALID)

        marker = self._root / REVISION_MARKER
        marker_bytes = self._read_regular(
            marker,
            max_bytes=128,
            kind=SkillCatalogErrorKind.MATERIALIZATION_INVALID,
        )
        try:
            revision = marker_bytes.decode("ascii").strip()
        except UnicodeError as exc:
            raise SkillCatalogError(
                SkillCatalogErrorKind.MATERIALIZATION_INVALID,
                f"{REVISION_MARKER} must contain ASCII revision data",
                path=REVISION_MARKER,
            ) from exc
        if revision != PINNED_REVISION:
            raise SkillCatalogError(
                SkillCatalogErrorKind.MATERIALIZATION_INVALID,
                f"expected cc-1c-skills revision {PINNED_REVISION}, got {revision or '<empty>'}",
                path=REVISION_MARKER,
            )

    def _discover(self) -> dict[str, SkillDescriptor]:
        discovered: dict[str, SkillDescriptor] = {}
        found_root = False
        for relative_root in _SKILL_ROOTS:
            skill_root = self._safe_path(relative_root)
            if not self._record_existing_directory_chain(skill_root):
                continue
            found_root = True
            try:
                children = sorted(skill_root.iterdir(), key=lambda item: item.name.casefold())
            except OSError as exc:
                raise SkillCatalogError(
                    SkillCatalogErrorKind.MATERIALIZATION_INVALID,
                    f"cannot enumerate skill root {relative_root.as_posix()}: {exc}",
                    path=relative_root.as_posix(),
                ) from exc
            for child in children:
                if child.name.startswith("."):
                    continue
                child_info = self._lstat(
                    child,
                    SkillCatalogErrorKind.UNSAFE_RESOURCE,
                    "cannot inspect skill entry",
                )
                if not stat.S_ISDIR(child_info.st_mode):
                    if _is_link_like(child, child_info):
                        raise SkillCatalogError(
                            SkillCatalogErrorKind.UNSAFE_RESOURCE,
                            f"skill entry is a link/reparse point: {self._relative(child)}",
                            path=self._relative(child),
                        )
                    continue
                self._record_directory(child, child_info, SkillCatalogErrorKind.UNSAFE_RESOURCE)
                skill_file = child / "SKILL.md"
                try:
                    skill_file.lstat()
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise SkillCatalogError(
                        SkillCatalogErrorKind.MALFORMED_SKILL,
                        f"cannot inspect skill metadata {self._relative(skill_file)}: {exc}",
                        path=self._relative(skill_file),
                    ) from exc
                descriptor = self._descriptor(child, skill_file)
                previous = discovered.get(descriptor.skill_id)
                if previous is not None:
                    if not self._duplicate_package_matches(previous, descriptor, child):
                        raise SkillCatalogError(
                            SkillCatalogErrorKind.DUPLICATE_SKILL,
                            f"platform skill copies differ for {descriptor.skill_id}",
                        )
                    continue
                discovered[descriptor.skill_id] = descriptor
        if not found_root or not discovered:
            raise SkillCatalogError(
                SkillCatalogErrorKind.MATERIALIZATION_INVALID,
                "materialized cc-1c-skills revision contains no supported skill root",
            )
        return discovered

    def _duplicate_package_matches(
        self,
        previous: SkillDescriptor,
        current: SkillDescriptor,
        current_dir: Path,
    ) -> bool:
        if (
            previous.provenance.sha256 != current.provenance.sha256
            or previous.resources != current.resources
            or previous.description != current.description
        ):
            return False
        previous_dir = self._safe_path(PurePosixPath(previous.source_path).parent)
        for resource in previous.resources:
            relative = PurePosixPath(resource)
            previous_data = self._read_regular(
                previous_dir.joinpath(*relative.parts),
                max_bytes=self._max_resource_bytes,
                kind=SkillCatalogErrorKind.UNSAFE_RESOURCE,
            )
            current_data = self._read_regular(
                current_dir.joinpath(*relative.parts),
                max_bytes=self._max_resource_bytes,
                kind=SkillCatalogErrorKind.UNSAFE_RESOURCE,
            )
            if hashlib.sha256(previous_data).digest() != hashlib.sha256(current_data).digest():
                return False
        return True

    def _descriptor(self, skill_dir: Path, skill_file: Path) -> SkillDescriptor:
        data = self._read_regular(
            skill_file,
            max_bytes=self._max_skill_bytes,
            kind=SkillCatalogErrorKind.MALFORMED_SKILL,
        )
        source_path = self._relative(skill_file)
        metadata = _parse_frontmatter(self._decode_text(data, source_path), source_path)
        skill_id = metadata["name"].strip()
        description = metadata["description"].strip()
        if not _is_safe_skill_id(skill_id) or not description:
            raise SkillCatalogError(
                SkillCatalogErrorKind.MALFORMED_SKILL,
                f"invalid skill metadata in {source_path}",
                path=source_path,
            )
        resources = self._list_resources(skill_dir)
        return SkillDescriptor(
            skill_id=skill_id,
            name=skill_id,
            description=description,
            tags=_derive_tags(skill_id),
            prerequisites=_derive_prerequisites(resources),
            source_path=source_path,
            resources=resources,
            provenance=SkillProvenance(
                repository=UPSTREAM_REPOSITORY,
                revision=PINNED_REVISION,
                source_path=source_path,
                sha256=hashlib.sha256(data).hexdigest(),
            ),
        )

    def _list_resources(self, skill_dir: Path) -> tuple[str, ...]:
        resources: list[str] = []

        def raise_walk_error(exc: OSError) -> None:
            raise SkillCatalogError(
                SkillCatalogErrorKind.UNSAFE_RESOURCE,
                f"cannot enumerate skill resources: {exc}",
                path=self._relative(skill_dir),
            ) from exc

        for current, dir_names, file_names in os.walk(
            skill_dir,
            followlinks=False,
            onerror=raise_walk_error,
        ):
            current_path = Path(current)
            current_info = self._lstat(
                current_path,
                SkillCatalogErrorKind.UNSAFE_RESOURCE,
                "cannot inspect skill resource directory",
            )
            self._record_directory(
                current_path,
                current_info,
                SkillCatalogErrorKind.UNSAFE_RESOURCE,
            )
            for name in dir_names:
                candidate = current_path / name
                info = self._lstat(
                    candidate,
                    SkillCatalogErrorKind.UNSAFE_RESOURCE,
                    "cannot inspect skill resource directory",
                )
                self._record_directory(
                    candidate,
                    info,
                    SkillCatalogErrorKind.UNSAFE_RESOURCE,
                )
            for name in file_names:
                candidate = current_path / name
                if candidate == skill_dir / "SKILL.md":
                    continue
                info = self._lstat(
                    candidate,
                    SkillCatalogErrorKind.UNSAFE_RESOURCE,
                    "cannot inspect skill resource",
                )
                if not stat.S_ISREG(info.st_mode) or _is_link_like(candidate, info):
                    raise SkillCatalogError(
                        SkillCatalogErrorKind.UNSAFE_RESOURCE,
                        f"skill resource is not a regular non-link file: {self._relative(candidate)}",
                        path=self._relative(candidate),
                    )
                resources.append(candidate.relative_to(skill_dir).as_posix())
                if len(resources) > self._max_resources:
                    raise SkillCatalogError(
                        SkillCatalogErrorKind.SIZE_LIMIT,
                        f"skill exceeds {self._max_resources} resources: {skill_dir.name}",
                    )
        return tuple(sorted(resources))

    def _safe_path(self, relative: PurePosixPath) -> Path:
        if relative.is_absolute() or ".." in relative.parts:
            raise SkillCatalogError(
                SkillCatalogErrorKind.UNSAFE_RESOURCE,
                f"unsafe cc-1c relative path: {relative}",
            )
        candidate = self._root.joinpath(*relative.parts)
        try:
            candidate.relative_to(self._root)
        except ValueError as exc:
            raise SkillCatalogError(
                SkillCatalogErrorKind.UNSAFE_RESOURCE,
                f"cc-1c path escapes materialized root: {relative}",
            ) from exc
        return candidate

    def _read_regular(
        self,
        path: Path,
        *,
        max_bytes: int,
        kind: SkillCatalogErrorKind,
    ) -> bytes:
        self._validate_ancestor_chain(path.parent, kind)
        info = self._lstat(path, kind, "cannot inspect cc-1c resource")
        if not stat.S_ISREG(info.st_mode) or _is_link_like(path, info):
            raise SkillCatalogError(
                kind,
                f"cc-1c resource must be a regular non-link file: {self._relative(path)}",
                path=self._relative(path),
            )
        if info.st_size > max_bytes:
            raise SkillCatalogError(
                SkillCatalogErrorKind.SIZE_LIMIT,
                f"cc-1c resource exceeds {max_bytes} bytes: {self._relative(path)}",
                path=self._relative(path),
            )
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise SkillCatalogError(
                kind,
                f"cannot open {self._relative(path)} safely: {exc}",
                path=self._relative(path),
            ) from exc
        try:
            opened = os.fstat(fd)
            self._validate_ancestor_chain(path.parent, kind)
            current = self._lstat(path, kind, "cannot revalidate cc-1c resource")
            if (
                not stat.S_ISREG(opened.st_mode)
                or not stat.S_ISREG(current.st_mode)
                or _is_link_like(path, current)
                or _identity(opened) != _identity(info)
                or _identity(opened) != _identity(current)
            ):
                raise SkillCatalogError(
                    kind,
                    f"cc-1c resource changed identity before read: {self._relative(path)}",
                    path=self._relative(path),
                )
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, min(1024 * 1024, max_bytes + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    raise SkillCatalogError(
                        SkillCatalogErrorKind.SIZE_LIMIT,
                        f"cc-1c resource exceeds {max_bytes} bytes: {self._relative(path)}",
                        path=self._relative(path),
                    )
            return b"".join(chunks)
        finally:
            os.close(fd)

    def _record_existing_directory_chain(self, directory: Path) -> bool:
        try:
            relative = directory.relative_to(self._root)
        except ValueError as exc:
            raise SkillCatalogError(
                SkillCatalogErrorKind.UNSAFE_RESOURCE,
                f"directory escapes cc-1c root: {directory}",
            ) from exc
        current = self._root
        for part in relative.parts:
            current = current / part
            try:
                info = current.lstat()
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise SkillCatalogError(
                    SkillCatalogErrorKind.MATERIALIZATION_INVALID,
                    f"cannot inspect skill-root ancestor {self._relative(current)}: {exc}",
                    path=self._relative(current),
                ) from exc
            self._record_directory(
                current,
                info,
                SkillCatalogErrorKind.MATERIALIZATION_INVALID,
            )
        return True

    def _record_directory(
        self,
        path: Path,
        info: os.stat_result,
        kind: SkillCatalogErrorKind,
    ) -> None:
        if not stat.S_ISDIR(info.st_mode) or _is_link_like(path, info):
            raise SkillCatalogError(
                kind,
                f"cc-1c directory must be real and non-link: {self._relative(path)}",
                path=self._relative(path),
            )
        key = self._directory_key(path)
        identity = _identity(info)
        previous = self._directory_identities.get(key)
        if previous is not None and previous != identity:
            raise SkillCatalogError(
                kind,
                f"cc-1c directory identity changed during discovery: {self._relative(path)}",
                path=self._relative(path),
            )
        self._directory_identities[key] = identity

    def _validate_ancestor_chain(self, parent: Path, kind: SkillCatalogErrorKind) -> None:
        try:
            relative = parent.relative_to(self._root)
        except ValueError as exc:
            raise SkillCatalogError(
                kind,
                f"cc-1c resource parent escapes materialized root: {parent}",
            ) from exc
        current = self._root
        chain = [current]
        for part in relative.parts:
            current = current / part
            chain.append(current)
        for directory in chain:
            key = self._directory_key(directory)
            expected = self._directory_identities.get(key)
            if expected is None:
                raise SkillCatalogError(
                    kind,
                    f"cc-1c directory was not part of catalog discovery: {self._relative(directory)}",
                    path=self._relative(directory),
                )
            info = self._lstat(directory, kind, "cannot revalidate cc-1c directory")
            if (
                not stat.S_ISDIR(info.st_mode)
                or _is_link_like(directory, info)
                or _identity(info) != expected
            ):
                raise SkillCatalogError(
                    kind,
                    f"cc-1c directory identity changed after discovery: {self._relative(directory)}",
                    path=self._relative(directory),
                )

    def _directory_key(self, path: Path) -> str:
        relative = path.relative_to(self._root)
        return relative.as_posix() if relative.parts else "."

    @staticmethod
    def _decode_text(data: bytes, path: str) -> str:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillCatalogError(
                SkillCatalogErrorKind.MALFORMED_SKILL,
                f"cc-1c context resource is not UTF-8 text: {path}",
                path=path,
            ) from exc

    def _lstat(
        self,
        path: Path,
        kind: SkillCatalogErrorKind,
        message: str,
    ) -> os.stat_result:
        try:
            return path.lstat()
        except OSError as exc:
            raise SkillCatalogError(
                kind,
                f"{message}: {self._relative(path)}: {exc}",
                path=self._relative(path),
            ) from exc

    def _relative(self, path: Path) -> str:
        try:
            return path.relative_to(self._root).as_posix()
        except ValueError:
            return str(path)


def _identity(info: os.stat_result) -> DirectoryIdentity:
    return int(info.st_dev), int(info.st_ino)


def _is_link_like(path: Path, info: os.stat_result) -> bool:
    return (
        stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
        or path.is_symlink()
    )


def _parse_frontmatter(text: str, path: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillCatalogError(
            SkillCatalogErrorKind.MALFORMED_SKILL,
            f"skill has no frontmatter: {path}",
            path=path,
        )
    metadata: dict[str, str] = {}
    closed = False
    for line in lines[1:]:
        if line.strip() == "---":
            closed = True
            break
        if not line or line[:1].isspace() or ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key in {"name", "description"}:
            metadata[key] = value.strip().strip('"').strip("'")
    if not closed or "name" not in metadata or "description" not in metadata:
        raise SkillCatalogError(
            SkillCatalogErrorKind.MALFORMED_SKILL,
            f"skill frontmatter is incomplete: {path}",
            path=path,
        )
    return metadata


def _is_safe_skill_id(value: str) -> bool:
    return bool(value) and all(
        char.isascii() and (char.isalnum() or char in "-_") for char in value
    )


def _derive_tags(skill_id: str) -> tuple[str, ...]:
    lower = skill_id.casefold()
    tags = {part for part in lower.replace("_", "-").split("-") if part}
    prefix_tags = {
        "cf": "configuration",
        "cfe": "extension",
        "db": "database",
        "epf": "processor",
        "form": "form",
        "meta": "metadata",
        "web": "web-test",
        "bsl": "bsl",
    }
    mapped = prefix_tags.get(lower.split("-", 1)[0])
    if mapped:
        tags.add(mapped)
    return tuple(sorted(tags))


def _derive_prerequisites(resources: tuple[str, ...]) -> tuple[str, ...]:
    prerequisites: set[str] = set()
    if any(resource.casefold().endswith(".ps1") for resource in resources):
        prerequisites.add("powershell")
    if any(resource.casefold().endswith(".py") for resource in resources):
        prerequisites.add("python")
    return tuple(sorted(prerequisites))


def _normalize_relative_resource(value: str) -> str:
    normalized = PurePosixPath(value.replace("\\", "/"))
    if not value or normalized.is_absolute() or ".." in normalized.parts or str(normalized) == ".":
        raise SkillCatalogError(
            SkillCatalogErrorKind.UNSAFE_RESOURCE,
            f"resource path must be safe and relative: {value!r}",
            path=value,
        )
    return normalized.as_posix()
