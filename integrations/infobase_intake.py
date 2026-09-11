from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from tools.onec import OperationControls

from .effective_configuration import ExistingExtensionInput, source_tree_fingerprint
from .onec_cli.process import AsyncOwnedProcessRunner, ProcessRequest, ProcessRunner

_CAPTURE_SCHEMA_VERSION = 1
_CAPTURE_MARKER = ".onec-ai-infobase-capture"
_CAPTURE_MARKER_VALUE = "onec-ai-infobase-capture-v1\n"
_CAPTURE_MANIFEST = "capture.json"
_IDENTIFIER = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё0-9_]{0,127}")
_SAFE_LABEL = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9 _.-]{0,127}")
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


class InfobaseIntakeError(RuntimeError):
    pass


class InfobaseTransport(str, Enum):
    FILE = "file"
    CLIENT_SERVER = "client_server"


class InfobasePurpose(str, Enum):
    DEV_TEST = "dev_test"
    PRODUCTION = "production"


@dataclass(frozen=True, slots=True)
class InfobaseCredentials:
    username: str = ""
    password: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        username = self.username.strip()
        if any(character in username for character in ("\x00", "\r", "\n")):
            raise ValueError("1C username contains an unsafe character")
        if any(character in self.password for character in ("\x00", "\r", "\n")):
            raise ValueError("1C password contains an unsafe character")
        if self.password and not username:
            raise ValueError("1C password requires an explicit username")
        object.__setattr__(self, "username", username)


@dataclass(frozen=True, slots=True)
class SelectedInfobase:
    display_name: str
    purpose: InfobasePurpose
    transport: InfobaseTransport
    file_path: Path | None = None
    client_server_ref: str | None = None

    def __post_init__(self) -> None:
        display_name = self.display_name.strip()
        if _SAFE_LABEL.fullmatch(display_name) is None:
            raise ValueError("selected infobase display name is invalid")
        if not isinstance(self.purpose, InfobasePurpose):
            raise TypeError("selected infobase purpose must be an InfobasePurpose")
        if not isinstance(self.transport, InfobaseTransport):
            raise TypeError("selected infobase transport must be an InfobaseTransport")
        object.__setattr__(self, "display_name", display_name)

        if self.transport is InfobaseTransport.FILE:
            if self.file_path is None or self.client_server_ref is not None:
                raise ValueError("file infobase requires only file_path")
            path = Path(os.path.realpath(os.path.abspath(self.file_path)))
            object.__setattr__(self, "file_path", path)
            return

        if self.file_path is not None or self.client_server_ref is None:
            raise ValueError("client-server infobase requires only client_server_ref")
        reference = self.client_server_ref.strip()
        if (
            not reference
            or len(reference) > 512
            or any(character in reference for character in ("\x00", "\r", "\n", '"'))
        ):
            raise ValueError("client-server infobase reference is invalid")
        object.__setattr__(self, "client_server_ref", reference)

    @property
    def destination_identity(self) -> str:
        endpoint = (
            str(self.file_path)
            if self.transport is InfobaseTransport.FILE
            else self.client_server_ref
        )
        payload = json.dumps(
            {
                "schema_version": 1,
                "transport": self.transport.value,
                "endpoint": endpoint,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def designer_connection_arguments(
        self,
        credentials: InfobaseCredentials,
    ) -> tuple[str, ...]:
        if self.transport is InfobaseTransport.FILE:
            assert self.file_path is not None
            connection = ("/F", str(self.file_path))
        else:
            assert self.client_server_ref is not None
            connection = ("/S", self.client_server_ref)
        if not credentials.username:
            return connection
        if credentials.password:
            return (*connection, "/N", credentials.username, "/P", credentials.password)
        return (*connection, "/N", credentials.username)


@dataclass(frozen=True, slots=True)
class ExtensionAttachmentState:
    name: str
    active: bool
    safe_mode: bool

    def __post_init__(self) -> None:
        name = self.name.strip()
        if _IDENTIFIER.fullmatch(name) is None:
            raise ValueError("extension attachment name must be one safe 1C identifier")
        if not isinstance(self.active, bool) or not isinstance(self.safe_mode, bool):
            raise TypeError("extension active/safe_mode state must be boolean")
        object.__setattr__(self, "name", name)


class ExtensionAttachmentInspector(Protocol):
    async def inspect(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        names: tuple[str, ...],
        controls: OperationControls,
    ) -> tuple[ExtensionAttachmentState, ...]: ...


@dataclass(frozen=True, slots=True)
class InfobaseIntakeSettings:
    onec_executable: Path
    capture_root: Path
    evidence_root: Path

    def __post_init__(self) -> None:
        executable = Path(os.path.realpath(os.path.abspath(self.onec_executable)))
        capture = Path(os.path.abspath(self.capture_root))
        evidence = Path(os.path.abspath(self.evidence_root))
        if not executable.is_file():
            raise ValueError("1C executable is unavailable")
        if capture == Path(capture.anchor) or evidence == Path(evidence.anchor):
            raise ValueError("intake paths cannot be filesystem roots")
        if _paths_overlap(capture, evidence):
            raise ValueError("capture and evidence roots must not overlap")
        object.__setattr__(self, "onec_executable", executable)
        object.__setattr__(self, "capture_root", capture)
        object.__setattr__(self, "evidence_root", evidence)


@dataclass(frozen=True, slots=True)
class PreparedInfobaseCapture:
    capture_root: Path
    display_name: str
    transport: InfobaseTransport
    destination_identity: str
    base_source_root: Path
    base_source_fingerprint: str
    extensions: tuple[ExistingExtensionInput, ...]
    capture_fingerprint: str
    schema_version: int = _CAPTURE_SCHEMA_VERSION

    @property
    def source_origin(self) -> str:
        return f"selected-infobase:{self.destination_identity[:24]}"

    @property
    def source_revision(self) -> str:
        return self.capture_fingerprint

    @property
    def manifest_path(self) -> Path:
        return self.capture_root / _CAPTURE_MANIFEST

    def manifest_payload(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "selected_infobase": {
                "display_name": self.display_name,
                "transport": self.transport.value,
                "destination_identity": self.destination_identity,
            },
            "base": {
                "relative_root": "base",
                "source_fingerprint": self.base_source_fingerprint,
            },
            "extensions": [
                {
                    "name": item.name,
                    "relative_root": f"extensions/{item.name}",
                    "source_origin": item.source_origin,
                    "source_revision": item.source_revision,
                    "source_fingerprint": item.source_fingerprint,
                    "active": item.active,
                    "safe_mode": item.safe_mode,
                }
                for item in self.extensions
            ],
            "capture_fingerprint": self.capture_fingerprint,
        }


class InfobaseIntake:
    """Read-only capture of one trusted DEV/TEST infobase into run-owned source state."""

    def __init__(
        self,
        settings: InfobaseIntakeSettings,
        *,
        runner: ProcessRunner | None = None,
        extension_inspector: ExtensionAttachmentInspector | None = None,
    ) -> None:
        self.settings = settings
        self._runner = runner or AsyncOwnedProcessRunner()
        self._extension_inspector = extension_inspector

    async def prepare(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        controls: OperationControls,
    ) -> PreparedInfobaseCapture:
        if selected.purpose is not InfobasePurpose.DEV_TEST:
            raise InfobaseIntakeError(
                "Product Alpha intake accepts only explicit DEV/TEST infobases"
            )
        self._validate_selected_file_infobase(selected)
        root = self.settings.capture_root
        if root.exists() or root.is_symlink():
            raise InfobaseIntakeError("capture root already exists; refusing to overwrite state")
        if not _real_directory(root.parent):
            raise InfobaseIntakeError("capture root parent is unavailable")
        if selected.transport is InfobaseTransport.FILE:
            assert selected.file_path is not None
            if _paths_overlap(selected.file_path, root) or _paths_overlap(
                selected.file_path,
                self.settings.evidence_root,
            ):
                raise InfobaseIntakeError(
                    "capture/evidence state must be outside the selected DEV/TEST infobase"
                )
        self.settings.evidence_root.mkdir(parents=True, exist_ok=True)
        try:
            root.mkdir()
            (root / _CAPTURE_MARKER).write_text(_CAPTURE_MARKER_VALUE, encoding="ascii")
            base = root / "base"
            extensions_root = root / "extensions"
            base.mkdir()
            extensions_root.mkdir()

            await self._dump_sources(
                selected,
                credentials,
                base,
                controls,
                all_extensions=False,
            )
            await self._dump_sources(
                selected,
                credentials,
                extensions_root,
                controls,
                all_extensions=True,
            )
            _require_hierarchical_source(base, "base configuration")
            names = _extension_names(extensions_root)
            states = await self._attachment_states(selected, credentials, names, controls)
            extensions = _captured_extensions(extensions_root, states)
            base_fingerprint = source_tree_fingerprint(base)
            capture_fingerprint = _capture_fingerprint(
                selected.destination_identity,
                base_fingerprint,
                extensions,
            )
            prepared = PreparedInfobaseCapture(
                root,
                selected.display_name,
                selected.transport,
                selected.destination_identity,
                base,
                base_fingerprint,
                extensions,
                capture_fingerprint,
            )
            _persist_manifest(prepared)
            self.reopen()
            return prepared
        except BaseException as exc:
            if root.exists() and _owned_capture_root(root):
                try:
                    self.cleanup()
                except (InfobaseIntakeError, OSError) as cleanup_exc:
                    exc.add_note(
                        f"owned infobase capture cleanup also failed: {type(cleanup_exc).__name__}"
                    )
            raise

    def reopen(self) -> PreparedInfobaseCapture:
        root = self.settings.capture_root
        if not _owned_capture_root(root):
            raise InfobaseIntakeError("capture ownership marker is missing or invalid")
        _validate_tree_without_links(root)
        path = root / _CAPTURE_MANIFEST
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise InfobaseIntakeError("capture manifest is unavailable or invalid") from exc
        prepared = _parse_manifest(root, raw)
        if source_tree_fingerprint(prepared.base_source_root) != prepared.base_source_fingerprint:
            raise InfobaseIntakeError("captured base source changed after intake")
        for extension in prepared.extensions:
            expected = extension.source_fingerprint
            if expected is None or source_tree_fingerprint(extension.source_root) != expected:
                raise InfobaseIntakeError(
                    f"captured extension '{extension.name}' changed after intake"
                )
        actual = _capture_fingerprint(
            prepared.destination_identity,
            prepared.base_source_fingerprint,
            prepared.extensions,
        )
        if actual != prepared.capture_fingerprint:
            raise InfobaseIntakeError("capture manifest fingerprint is stale or corrupt")
        return prepared

    def cleanup(self) -> None:
        root = self.settings.capture_root
        if not root.exists():
            return
        if not _owned_capture_root(root):
            raise InfobaseIntakeError("refusing cleanup of an unowned infobase capture")
        _validate_tree_without_links(root)
        shutil.rmtree(root)

    async def _attachment_states(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        names: tuple[str, ...],
        controls: OperationControls,
    ) -> tuple[ExtensionAttachmentState, ...]:
        if not names:
            return ()
        if self._extension_inspector is None:
            raise InfobaseIntakeError(
                "selected infobase contains configuration extensions but attachment state "
                "cannot be proven"
            )
        states = await self._extension_inspector.inspect(
            selected,
            credentials,
            names,
            controls,
        )
        if not isinstance(states, tuple):
            raise InfobaseIntakeError("extension attachment inspector returned an invalid result")
        by_name: dict[str, ExtensionAttachmentState] = {}
        for state in states:
            if not isinstance(state, ExtensionAttachmentState):
                raise InfobaseIntakeError(
                    "extension attachment inspector returned an invalid state"
                )
            key = state.name.casefold()
            if key in by_name:
                raise InfobaseIntakeError("extension attachment inspector returned duplicate names")
            by_name[key] = state
        expected = {name.casefold() for name in names}
        if set(by_name) != expected:
            raise InfobaseIntakeError(
                "dumped extension set differs from authoritative attachment state"
            )
        ordered = tuple(by_name[name.casefold()] for name in names)
        unsupported = [item.name for item in ordered if not item.active or not item.safe_mode]
        if unsupported:
            raise InfobaseIntakeError(
                "selected infobase contains an extension attachment state that Product Alpha "
                "cannot reproduce safely"
            )
        return ordered

    async def _dump_sources(
        self,
        selected: SelectedInfobase,
        credentials: InfobaseCredentials,
        destination: Path,
        controls: OperationControls,
        *,
        all_extensions: bool,
    ) -> None:
        label = "extensions" if all_extensions else "base"
        evidence = self.settings.evidence_root / f"dump-{label}-{uuid4().hex}"
        evidence.mkdir(parents=True)
        log = evidence / "onec.log"
        result = evidence / "onec.result"
        semantic: tuple[str, ...] = (
            "/DumpConfigToFiles",
            str(destination),
            *(("-AllExtensions",) if all_extensions else ()),
            "-Format",
            "Hierarchical",
        )
        request = ProcessRequest(
            self.settings.onec_executable,
            (
                "DESIGNER",
                *selected.designer_connection_arguments(credentials),
                *semantic,
                "/Out",
                str(log),
                "/DumpResult",
                str(result),
                "/DisableStartupDialogs",
            ),
        )
        outcome = await self._runner.run(request, controls)
        if outcome.cancelled:
            raise InfobaseIntakeError(f"selected infobase {label} capture was cancelled")
        if outcome.timed_out or not outcome.termination_confirmed:
            raise InfobaseIntakeError(
                f"selected infobase {label} capture did not terminate cleanly"
            )
        native = _native_result(result)
        if not outcome.started or outcome.exit_code != 0 or native != 0:
            raise InfobaseIntakeError(
                f"selected infobase {label} capture failed authoritative Designer export"
            )

    @staticmethod
    def _validate_selected_file_infobase(selected: SelectedInfobase) -> None:
        if selected.transport is not InfobaseTransport.FILE:
            return
        assert selected.file_path is not None
        root = selected.file_path
        if not _real_directory(root):
            raise InfobaseIntakeError("selected file infobase is unavailable or unsafe")
        database = root / "1Cv8.1CD"
        try:
            info = database.lstat()
        except OSError as exc:
            raise InfobaseIntakeError("selected file infobase does not contain 1Cv8.1CD") from exc
        if _link_like(info) or not stat.S_ISREG(info.st_mode):
            raise InfobaseIntakeError("selected 1Cv8.1CD must be a real file")


def _captured_extensions(
    root: Path,
    states: tuple[ExtensionAttachmentState, ...],
) -> tuple[ExistingExtensionInput, ...]:
    items: list[ExistingExtensionInput] = []
    for state in states:
        source = root / state.name
        _require_hierarchical_source(source, f"extension {state.name}")
        fingerprint = source_tree_fingerprint(source)
        items.append(
            ExistingExtensionInput(
                state.name,
                source,
                f"selected-infobase-extension:{state.name}",
                fingerprint,
                state.active,
                state.safe_mode,
                fingerprint,
            )
        )
    return tuple(items)


def _extension_names(root: Path) -> tuple[str, ...]:
    names: list[str] = []
    for child in sorted(root.iterdir(), key=lambda item: (item.name.casefold(), item.name)):
        try:
            info = child.lstat()
        except OSError as exc:
            raise InfobaseIntakeError("captured extension source cannot be inspected") from exc
        if _link_like(info) or not stat.S_ISDIR(info.st_mode):
            raise InfobaseIntakeError(
                "all-extension capture produced an unexpected non-directory entry"
            )
        if _IDENTIFIER.fullmatch(child.name) is None:
            raise InfobaseIntakeError("captured extension name is invalid")
        names.append(child.name)
    return tuple(names)


def _require_hierarchical_source(root: Path, label: str) -> None:
    if not _real_directory(root):
        raise InfobaseIntakeError(f"{label} source was not materialized")
    configuration = root / "Configuration.xml"
    try:
        info = configuration.lstat()
    except OSError as exc:
        raise InfobaseIntakeError(f"{label} source lacks Configuration.xml") from exc
    if _link_like(info) or not stat.S_ISREG(info.st_mode):
        raise InfobaseIntakeError(f"{label} Configuration.xml is unsafe")


def _capture_fingerprint(
    destination_identity: str,
    base_fingerprint: str,
    extensions: tuple[ExistingExtensionInput, ...],
) -> str:
    payload = {
        "destination_identity": destination_identity,
        "base_source_fingerprint": base_fingerprint,
        "extensions": [item.manifest_payload() for item in extensions],
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _persist_manifest(prepared: PreparedInfobaseCapture) -> None:
    path = prepared.manifest_path
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    encoded = (
        json.dumps(
            prepared.manifest_payload(),
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    try:
        with temporary.open("xb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise InfobaseIntakeError("could not persist infobase capture manifest") from exc
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _parse_manifest(root: Path, raw: object) -> PreparedInfobaseCapture:
    if not isinstance(raw, dict) or raw.get("schema_version") != _CAPTURE_SCHEMA_VERSION:
        raise InfobaseIntakeError("capture manifest schema is invalid")
    selected = raw.get("selected_infobase")
    base = raw.get("base")
    extensions = raw.get("extensions")
    capture_fingerprint = raw.get("capture_fingerprint")
    if not isinstance(selected, dict) or not isinstance(base, dict) or not isinstance(
        extensions, list
    ):
        raise InfobaseIntakeError("capture manifest structure is invalid")
    display_name = selected.get("display_name")
    destination_identity = selected.get("destination_identity")
    transport_raw = selected.get("transport")
    base_relative = base.get("relative_root")
    base_fingerprint = base.get("source_fingerprint")
    if (
        not isinstance(display_name, str)
        or _SAFE_LABEL.fullmatch(display_name) is None
        or not _digest(destination_identity)
        or base_relative != "base"
        or not _digest(base_fingerprint)
        or not _digest(capture_fingerprint)
    ):
        raise InfobaseIntakeError("capture manifest identity is invalid")
    try:
        transport = InfobaseTransport(transport_raw)
    except (TypeError, ValueError) as exc:
        raise InfobaseIntakeError("capture manifest transport is invalid") from exc

    parsed_extensions: list[ExistingExtensionInput] = []
    for value in extensions:
        if not isinstance(value, dict):
            raise InfobaseIntakeError("capture manifest extension entry is invalid")
        name = value.get("name")
        relative = value.get("relative_root")
        origin = value.get("source_origin")
        revision = value.get("source_revision")
        fingerprint = value.get("source_fingerprint")
        active = value.get("active")
        safe_mode = value.get("safe_mode")
        if (
            not isinstance(name, str)
            or _IDENTIFIER.fullmatch(name) is None
            or relative != f"extensions/{name}"
            or not isinstance(origin, str)
            or not origin
            or not isinstance(revision, str)
            or not revision
            or not _digest(fingerprint)
            or active is not True
            or safe_mode is not True
        ):
            raise InfobaseIntakeError("capture manifest extension state is invalid")
        source = root / "extensions" / name
        try:
            parsed_extensions.append(
                ExistingExtensionInput(
                    name,
                    source,
                    origin,
                    revision,
                    True,
                    True,
                    fingerprint,
                )
            )
        except (TypeError, ValueError) as exc:
            raise InfobaseIntakeError("capture manifest extension is invalid") from exc

    return PreparedInfobaseCapture(
        root,
        display_name,
        transport,
        destination_identity,
        root / "base",
        base_fingerprint,
        tuple(parsed_extensions),
        capture_fingerprint,
    )


def _native_result(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8-sig").strip()
        return int(text) if text else None
    except (OSError, UnicodeError, ValueError):
        return None


def _digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _owned_capture_root(root: Path) -> bool:
    if not _real_directory(root):
        return False
    marker = root / _CAPTURE_MARKER
    try:
        info = marker.lstat()
        if _link_like(info) or not stat.S_ISREG(info.st_mode):
            return False
        return marker.read_text(encoding="ascii") == _CAPTURE_MARKER_VALUE
    except (OSError, UnicodeError):
        return False


def _validate_tree_without_links(root: Path) -> None:
    pending = [root]
    while pending:
        directory = pending.pop()
        if not _real_directory(directory):
            raise InfobaseIntakeError("captured source contains an unsafe directory")
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            raise InfobaseIntakeError("captured source cannot be inspected") from exc
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise InfobaseIntakeError("captured source entry cannot be inspected") from exc
            if _link_like(info):
                raise InfobaseIntakeError("captured source contains a link/reparse point")
            if stat.S_ISDIR(info.st_mode):
                pending.append(Path(entry.path))
            elif not stat.S_ISREG(info.st_mode):
                raise InfobaseIntakeError("captured source contains a non-file entry")


def _real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _link_like(info)


def _link_like(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


__all__ = [
    "ExtensionAttachmentInspector",
    "ExtensionAttachmentState",
    "InfobaseCredentials",
    "InfobaseIntake",
    "InfobaseIntakeError",
    "InfobaseIntakeSettings",
    "InfobasePurpose",
    "InfobaseTransport",
    "PreparedInfobaseCapture",
    "SelectedInfobase",
]
