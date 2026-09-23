from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import stat
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from time import monotonic, sleep
from typing import Protocol
from uuid import uuid4

from tools.onec import OperationControls, OperationResult, OperationStatus

from .effective_configuration import (
    EffectiveConfigurationError,
    ExistingExtensionInput,
    normalize_existing_extensions,
    source_tree_fingerprint,
)
from .onec_cli import ConfigurationCheckProfile, OneCCliAdapter, OneCCliSettings
from .onec_cli.process import AsyncOwnedProcessRunner, ProcessRequest, ProcessRunner
from .onec_extension import OneCExtensionAdapter, OneCExtensionSettings

_MARKER = ".onec-ai-disposable-test"
_MARKER_VALUE = "onec-ai-disposable-test-v1\n"
_READY_MARKER = ".onec-ai-ready"
_READY_BASE_VALUE = "onec-ai-disposable-test-ready-v3:base-checkconfig\n"
_READY_PREFIX = "onec-ai-disposable-test-ready-v3:"
_REPARSE_POINT = 0x400
_COPY_CHUNK_BYTES = 8 * 1024 * 1024
_CLEANUP_SHARING_VIOLATION = 32
_CLEANUP_RETRY_SECONDS = 2.0
_CLEANUP_RETRY_SLEEP_SECONDS = 0.05


class DisposableOneCError(RuntimeError):
    pass


class _DatabaseVerifier(Protocol):
    async def check_configuration(self, controls: OperationControls) -> OperationResult[None]: ...

    async def update_database(self, controls: OperationControls) -> OperationResult[None]: ...


class _ExtensionRestorer(Protocol):
    async def reload_source(self, controls: OperationControls) -> OperationResult[None]: ...

    async def check_configuration(self, controls: OperationControls) -> OperationResult[None]: ...

    async def update_database(self, controls: OperationControls) -> OperationResult[None]: ...


@dataclass(frozen=True, slots=True)
class DisposableOneCSettings:
    onec_executable: Path
    source_root: Path
    run_root: Path
    evidence_root: Path
    preexisting_extensions: tuple[ExistingExtensionInput, ...] = ()
    configuration_check_profile: ConfigurationCheckProfile = ConfigurationCheckProfile.STRICT

    def __post_init__(self) -> None:
        executable = Path(os.path.abspath(self.onec_executable))
        source = Path(os.path.abspath(self.source_root))
        run = Path(os.path.abspath(self.run_root))
        evidence = Path(os.path.abspath(self.evidence_root))
        if not executable.is_file():
            raise ValueError(f"1C executable is unavailable: {executable}")
        if not source.is_dir():
            raise ValueError(f"1C source root is unavailable: {source}")
        if run == Path(run.anchor) or evidence == Path(evidence.anchor):
            raise ValueError("disposable 1C paths cannot be filesystem roots")
        if _paths_overlap(run, source):
            raise ValueError("disposable 1C run root must not overlap source root")
        if _paths_overlap(evidence, run):
            raise ValueError("1C evidence root must not overlap disposable run root")
        try:
            extensions = normalize_existing_extensions(self.preexisting_extensions)
        except EffectiveConfigurationError as exc:
            raise ValueError(str(exc)) from None
        for extension in extensions:
            if _paths_overlap(extension.source_root, source):
                raise ValueError(
                    "pre-existing extension source must be separate from the base source"
                )
            if _paths_overlap(extension.source_root, run):
                raise ValueError(
                    "pre-existing extension source must be outside the disposable run root"
                )
            if _paths_overlap(extension.source_root, evidence):
                raise ValueError("pre-existing extension source must be outside the evidence root")
        object.__setattr__(self, "onec_executable", executable)
        object.__setattr__(self, "source_root", source)
        object.__setattr__(self, "run_root", run)
        object.__setattr__(self, "evidence_root", evidence)
        if not isinstance(self.configuration_check_profile, ConfigurationCheckProfile):
            raise TypeError("configuration_check_profile must be a ConfigurationCheckProfile")
        object.__setattr__(self, "preexisting_extensions", extensions)


class DisposableOneCEnvironment:
    """Task-owned file infobase reconstructed from the complete immutable effective baseline."""

    def __init__(
        self,
        settings: DisposableOneCSettings,
        *,
        runner: ProcessRunner | None = None,
        cli_factory: Callable[[OneCCliSettings], _DatabaseVerifier] = OneCCliAdapter,
        extension_factory: Callable[
            [OneCExtensionSettings], _ExtensionRestorer
        ] = OneCExtensionAdapter,
        validated_extension_identity: bool = False,
    ) -> None:
        if not isinstance(validated_extension_identity, bool):
            raise TypeError("validated extension identity flag must be a boolean")
        self.settings = settings
        self._runner = runner or AsyncOwnedProcessRunner()
        self._cli_factory = cli_factory
        self._extension_factory = extension_factory
        self._reuse_validated_extension_identity = (
            validated_extension_identity or not settings.preexisting_extensions
        )

    @property
    def infobase_path(self) -> Path:
        return self.settings.run_root / "infobase"

    async def ensure(
        self,
        controls: OperationControls,
        *,
        recreate: bool = False,
    ) -> bool:
        """Ensure a ready owned TEST; return True only when this call built a fresh one."""

        if recreate and self.settings.run_root.exists():
            self.cleanup()
        if self.settings.run_root.exists():
            self._validate_owned_root()
            try:
                self._validate_ready_existing()
                return False
            except DisposableOneCError:
                self.cleanup()
        await self._create(controls)
        return True

    async def recreate(self, controls: OperationControls) -> bool:
        return await self.ensure(controls, recreate=True)

    async def clone_from_baseline(
        self,
        baseline_infobase: Path,
        controls: OperationControls,
    ) -> bool:
        """Materialize a fresh owned TEST by copying a trusted ready file infobase."""

        run = self.settings.run_root
        if run.exists() or run.is_symlink():
            raise DisposableOneCError("baseline clone requires a fresh disposable run root")
        parent = run.parent
        if not parent.is_dir():
            raise DisposableOneCError(f"disposable run-root parent is unavailable: {parent}")
        baseline = Path(os.path.abspath(baseline_infobase))
        try:
            info = baseline.lstat()
        except OSError as exc:
            raise DisposableOneCError("trusted baseline infobase is unavailable") from exc
        if _is_reparse(info) or stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise DisposableOneCError("trusted baseline infobase must be a real directory")
        if any(
            _paths_overlap(baseline, other)
            for other in (
                self.settings.source_root,
                self.settings.run_root,
                self.settings.evidence_root,
            )
        ):
            raise DisposableOneCError("trusted baseline infobase overlaps mutable task state")
        _validate_tree_without_links(baseline)
        baseline_file = baseline / "1Cv8.1CD"
        try:
            baseline_file_info = baseline_file.lstat()
        except OSError as exc:
            raise DisposableOneCError("trusted baseline 1Cv8.1CD is unavailable") from exc
        if (
            _is_reparse(baseline_file_info)
            or stat.S_ISLNK(baseline_file_info.st_mode)
            or not stat.S_ISREG(baseline_file_info.st_mode)
        ):
            raise DisposableOneCError("trusted baseline 1Cv8.1CD must be a real file")

        self.settings.evidence_root.mkdir(parents=True, exist_ok=True)
        copy_cancel = threading.Event()
        try:
            run.mkdir()
            (run / _MARKER).write_text(_MARKER_VALUE, encoding="ascii")
            copy_task = asyncio.create_task(
                asyncio.to_thread(
                    _copy_tree_fast,
                    baseline,
                    self.infobase_path,
                    controls=controls,
                    local_cancel=copy_cancel,
                )
            )
            try:
                await asyncio.shield(copy_task)
            except asyncio.CancelledError:
                copy_cancel.set()
                try:
                    await asyncio.shield(copy_task)
                except (asyncio.CancelledError, OSError, TimeoutError):
                    pass
                raise
            copied = self.infobase_path / "1Cv8.1CD"
            if not copied.is_file() or copied.is_symlink():
                raise DisposableOneCError("baseline clone did not materialize 1Cv8.1CD")
            await self._run_phase(
                "disable-support",
                (
                    "DESIGNER",
                    "/F",
                    str(self.infobase_path),
                    "/ManageCfgSupport",
                    "-disableSupport",
                    "-force",
                    "/DisableStartupDialogs",
                ),
                controls,
            )
            await self._attest_base_configuration(controls)
            await self._restore_preexisting_extensions(controls)
            self._validate_extension_sources()
            self._write_ready_marker()
            self._validate_ready_existing()
            return True
        except BaseException as exc:
            if run.exists() and self._is_owned_existing():
                try:
                    self.cleanup()
                except (DisposableOneCError, OSError) as cleanup_exc:
                    exc.add_note(
                        f"owned baseline clone cleanup also failed: {type(cleanup_exc).__name__}"
                    )
            raise

    def validate_immutable_sources(self) -> None:
        """Revalidate immutable extension bytes at an explicit trust boundary."""

        self._validate_extension_sources(force=True)

    async def _create(self, controls: OperationControls) -> None:
        run = self.settings.run_root
        parent = run.parent
        if not parent.is_dir():
            raise DisposableOneCError(f"disposable run-root parent is unavailable: {parent}")
        self.settings.evidence_root.mkdir(parents=True, exist_ok=True)
        try:
            run.mkdir()
            (run / _MARKER).write_text(_MARKER_VALUE, encoding="ascii")
            await self._run_phase(
                "create-infobase",
                ("CREATEINFOBASE", f"File={self.infobase_path};"),
                controls,
            )
            if not (self.infobase_path / "1Cv8.1CD").is_file():
                raise DisposableOneCError("fresh 1C infobase was not materialized")
            await self._run_phase(
                "load-source",
                (
                    "DESIGNER",
                    "/F",
                    str(self.infobase_path),
                    "/LoadConfigFromFiles",
                    str(self.settings.source_root),
                    "-Format",
                    "Hierarchical",
                    "/DisableStartupDialogs",
                ),
                controls,
            )
            cli = self._cli_factory(
                OneCCliSettings(
                    infobase_path=self.infobase_path,
                    evidence_root=self.settings.evidence_root / "initial-update",
                    executable=self.settings.onec_executable,
                    disposable_test_infobase=True,
                    configuration_check_profile=self.settings.configuration_check_profile,
                )
            )
            update = await cli.update_database(controls)
            if update.status is not OperationStatus.SUCCEEDED:
                raise DisposableOneCError(
                    "fresh disposable 1C infobase failed authoritative initial UpdateDBCfg"
                )
            await self._require_base_check(cli, controls)
            await self._restore_preexisting_extensions(controls)
            self._write_ready_marker()
        except BaseException as exc:
            if run.exists() and self._is_owned_existing():
                try:
                    self.cleanup()
                except (DisposableOneCError, OSError) as cleanup_exc:
                    exc.add_note(
                        f"owned disposable TEST cleanup also failed: {type(cleanup_exc).__name__}"
                    )
            raise

    async def _attest_base_configuration(self, controls: OperationControls) -> None:
        cli = self._cli_factory(
            OneCCliSettings(
                infobase_path=self.infobase_path,
                evidence_root=self.settings.evidence_root / "baseline-check",
                executable=self.settings.onec_executable,
                disposable_test_infobase=True,
                configuration_check_profile=self.settings.configuration_check_profile,
            )
        )
        await self._require_base_check(cli, controls)

    @staticmethod
    async def _require_base_check(
        cli: _DatabaseVerifier,
        controls: OperationControls,
    ) -> None:
        checked = await cli.check_configuration(controls)
        if checked.status is OperationStatus.CANCELLED:
            raise asyncio.CancelledError("fresh disposable 1C baseline CheckConfig was cancelled")
        if checked.status is not OperationStatus.SUCCEEDED:
            raise DisposableOneCError(
                "fresh disposable 1C baseline failed authoritative CheckConfig"
            )

    async def _restore_preexisting_extensions(self, controls: OperationControls) -> None:
        for extension in self.settings.preexisting_extensions:
            self._validate_extension_source(extension)
            adapter = self._extension_factory(
                OneCExtensionSettings(
                    infobase_path=self.infobase_path,
                    source_root=extension.source_root,
                    extension_name=extension.name,
                    evidence_root=self.settings.evidence_root
                    / "preexisting-extensions"
                    / extension.name,
                    executable=self.settings.onec_executable,
                    disposable_test_infobase=True,
                    configuration_check_profile=self.settings.configuration_check_profile,
                )
            )
            loaded = await adapter.reload_source(controls)
            self._require_extension_success(extension, "load", loaded)
            checked = await adapter.check_configuration(controls)
            self._require_extension_success(extension, "CheckConfig", checked)
            updated = await adapter.update_database(controls)
            self._require_extension_success(extension, "UpdateDBCfg", updated)
            verified = await adapter.check_configuration(controls)
            self._require_extension_success(extension, "post-update CheckConfig", verified)
            self._validate_extension_source(extension)

    @staticmethod
    def _require_extension_success(
        extension: ExistingExtensionInput,
        phase: str,
        result: OperationResult[None],
    ) -> None:
        if result.status is OperationStatus.SUCCEEDED:
            return
        if result.status is OperationStatus.CANCELLED:
            raise asyncio.CancelledError(
                f"pre-existing extension restore cancelled during {phase}: {extension.name}"
            )
        raise DisposableOneCError(
            f"pre-existing extension '{extension.name}' failed authoritative {phase}"
        )

    def _validate_extension_sources(self, *, force: bool = False) -> None:
        if self._reuse_validated_extension_identity and not force:
            return
        for extension in self.settings.preexisting_extensions:
            self._validate_extension_source(extension)

    @staticmethod
    def _validate_extension_source(extension: ExistingExtensionInput) -> None:
        expected = extension.source_fingerprint
        if expected is None:
            raise DisposableOneCError(
                f"pre-existing extension '{extension.name}' has no source fingerprint"
            )
        try:
            actual = source_tree_fingerprint(extension.source_root)
        except EffectiveConfigurationError as exc:
            raise DisposableOneCError(
                f"pre-existing extension '{extension.name}' source is unavailable or unsafe"
            ) from exc
        if actual != expected:
            raise DisposableOneCError(
                f"pre-existing extension '{extension.name}' source changed after capture"
            )

    async def _run_phase(
        self,
        phase: str,
        arguments: tuple[str, ...],
        controls: OperationControls,
    ) -> None:
        phase_root = self.settings.evidence_root / "bootstrap"
        phase_root.mkdir(parents=True, exist_ok=True)
        log_path = phase_root / f"{phase}.log"
        result_path = phase_root / f"{phase}.result"
        outcome = await self._runner.run(
            ProcessRequest(
                self.settings.onec_executable,
                (
                    *arguments,
                    "/Out",
                    str(log_path),
                    "/DumpResult",
                    str(result_path),
                ),
                cwd=self.settings.source_root,
            ),
            controls,
        )
        if outcome.cancelled:
            raise asyncio.CancelledError(f"1C bootstrap phase {phase} was cancelled")
        if outcome.timed_out or not outcome.termination_confirmed:
            raise DisposableOneCError(f"1C bootstrap phase {phase} did not terminate cleanly")
        native = _read_native_result(result_path)
        if not outcome.started or outcome.exit_code != 0 or native != "0":
            raise DisposableOneCError(
                f"1C bootstrap phase {phase} failed (process={outcome.exit_code}, native={native})"
            )

    def _ready_value(self) -> str:
        if not self.settings.preexisting_extensions:
            return _READY_BASE_VALUE
        payload = [item.manifest_payload() for item in self.settings.preexisting_extensions]
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return _READY_PREFIX + hashlib.sha256(encoded).hexdigest() + "\n"

    def _write_ready_marker(self) -> None:
        destination = self.settings.run_root / _READY_MARKER
        temp = self.settings.run_root / f".{_READY_MARKER}.{uuid4().hex}.tmp"
        try:
            with temp.open("xb") as stream:
                stream.write(self._ready_value().encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, destination)
        except OSError as exc:
            raise DisposableOneCError("could not persist disposable TEST readiness marker") from exc
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _is_owned_existing(self) -> bool:
        marker = self.settings.run_root / _MARKER
        try:
            info = marker.lstat()
            return (
                stat.S_ISREG(info.st_mode)
                and not _is_reparse(info)
                and marker.read_text(encoding="ascii") == _MARKER_VALUE
            )
        except (OSError, UnicodeError):
            return False

    def _validate_owned_root(self) -> None:
        run = self.settings.run_root
        try:
            info = run.lstat()
        except OSError as exc:
            raise DisposableOneCError(f"disposable TEST root is unavailable: {exc}") from exc
        if _is_reparse(info) or not stat.S_ISDIR(info.st_mode) or not self._is_owned_existing():
            raise DisposableOneCError("disposable TEST ownership marker is missing or invalid")

    def _validate_ready_existing(self) -> None:
        self._validate_owned_root()
        ready = self.settings.run_root / _READY_MARKER
        try:
            ready_info = ready.lstat()
            ready_value = ready.read_text(encoding="ascii")
        except (OSError, UnicodeError) as exc:
            raise DisposableOneCError("owned disposable TEST bootstrap is incomplete") from exc
        if (
            _is_reparse(ready_info)
            or not stat.S_ISREG(ready_info.st_mode)
            or ready_value != self._ready_value()
        ):
            raise DisposableOneCError("owned disposable TEST readiness marker is invalid")
        try:
            infobase = (self.infobase_path / "1Cv8.1CD").lstat()
        except OSError as exc:
            raise DisposableOneCError("owned disposable TEST infobase is missing") from exc
        if _is_reparse(infobase) or not stat.S_ISREG(infobase.st_mode):
            raise DisposableOneCError("owned disposable TEST infobase is unsafe")
        self._validate_extension_sources()

    def cleanup(self) -> None:
        run = self.settings.run_root
        if not run.exists():
            return
        self._validate_owned_root()
        _validate_tree_without_links(run)
        deadline = monotonic() + _CLEANUP_RETRY_SECONDS
        while True:
            try:
                shutil.rmtree(run)
                return
            except PermissionError as exc:
                if (
                    getattr(exc, "winerror", None) != _CLEANUP_SHARING_VIOLATION
                    or monotonic() >= deadline
                ):
                    raise
                sleep(_CLEANUP_RETRY_SLEEP_SECONDS)
                if not run.exists():
                    return


@dataclass(frozen=True, slots=True)
class _CopyBudget:
    controls: OperationControls
    timeout_deadline: float | None
    local_cancel: threading.Event

    @classmethod
    def start(
        cls,
        controls: OperationControls,
        local_cancel: threading.Event,
    ) -> _CopyBudget:
        timeout_deadline = (
            None if controls.timeout_seconds is None else monotonic() + controls.timeout_seconds
        )
        return cls(controls, timeout_deadline, local_cancel)

    def check(self) -> None:
        cancellation = self.controls.cancellation
        if self.local_cancel.is_set() or (cancellation is not None and cancellation.is_cancelled):
            raise asyncio.CancelledError("baseline clone copy was cancelled")
        if self.timeout_deadline is not None and monotonic() >= self.timeout_deadline:
            raise TimeoutError("baseline clone copy exhausted its operation timeout")
        deadline = self.controls.deadline
        if deadline is not None and datetime.now(deadline.tzinfo) >= deadline:
            raise TimeoutError("baseline clone copy exhausted its operation deadline")


def _copy_tree_fast(
    source: Path,
    destination: Path,
    *,
    controls: OperationControls,
    local_cancel: threading.Event,
) -> None:
    budget = _CopyBudget.start(controls, local_cancel)
    budget.check()
    robocopy = shutil.which("robocopy") if os.name == "nt" else None
    if robocopy is None:
        shutil.copytree(
            source,
            destination,
            symlinks=False,
            copy_function=lambda src, dst: _copy_file_cooperative(src, dst, budget),
        )
        budget.check()
        return

    process = subprocess.Popen(
        (
            robocopy,
            str(source),
            str(destination),
            "/E",
            "/COPY:DAT",
            "/DCOPY:DAT",
            "/R:1",
            "/W:1",
            "/MT:16",
            "/NFL",
            "/NDL",
            "/NJH",
            "/NJS",
            "/NP",
        ),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        while True:
            budget.check()
            returncode = process.poll()
            if returncode is not None:
                break
            sleep(0.05)
    except BaseException:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2.0)
        raise
    if returncode > 7:
        raise OSError(f"robocopy failed with exit code {returncode}")


def _copy_file_cooperative(source: str, destination: str, budget: _CopyBudget) -> str:
    budget.check()
    with open(source, "rb") as incoming, open(destination, "wb") as outgoing:
        while True:
            budget.check()
            chunk = incoming.read(_COPY_CHUNK_BYTES)
            if not chunk:
                break
            outgoing.write(chunk)
    shutil.copystat(source, destination)
    budget.check()
    return destination


def _validate_tree_without_links(root: Path) -> None:
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if _is_reparse(info) or stat.S_ISLNK(info.st_mode):
                    raise DisposableOneCError(f"tree contains an unsafe link: {entry.path}")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))


def _paths_overlap(left: Path, right: Path) -> bool:
    left_real = Path(os.path.realpath(os.path.abspath(left)))
    right_real = Path(os.path.realpath(os.path.abspath(right)))
    return (
        left_real == right_real
        or left_real in right_real.parents
        or right_real in left_real.parents
    )


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _read_native_result(path: Path) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return "<missing>"
    try:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return data.decode("utf-16").strip()
        return data.decode("utf-8-sig").strip()
    except UnicodeError:
        return "<malformed>"


__all__ = [
    "DisposableOneCEnvironment",
    "DisposableOneCError",
    "DisposableOneCSettings",
]
