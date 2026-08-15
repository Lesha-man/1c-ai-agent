from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from tools.onec import OperationControls, OperationResult, OperationStatus

from .onec_cli import OneCCliAdapter, OneCCliSettings
from .onec_cli.process import AsyncOwnedProcessRunner, ProcessRequest, ProcessRunner

_MARKER = ".onec-ai-disposable-test"
_MARKER_VALUE = "onec-ai-disposable-test-v1\n"
_READY_MARKER = ".onec-ai-ready"
_READY_VALUE = "onec-ai-disposable-test-ready-v1\n"
_REPARSE_POINT = 0x400


class DisposableOneCError(RuntimeError):
    pass


class _DatabaseUpdater(Protocol):
    async def update_database(self, controls: OperationControls) -> OperationResult[None]: ...


@dataclass(frozen=True, slots=True)
class DisposableOneCSettings:
    onec_executable: Path
    source_root: Path
    run_root: Path
    evidence_root: Path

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
        if run == source or run in source.parents or source in run.parents:
            raise ValueError("disposable 1C run root must not overlap source root")
        if evidence == run or evidence in run.parents or run in evidence.parents:
            raise ValueError("1C evidence root must not overlap disposable run root")
        object.__setattr__(self, "onec_executable", executable)
        object.__setattr__(self, "source_root", source)
        object.__setattr__(self, "run_root", run)
        object.__setattr__(self, "evidence_root", evidence)


class DisposableOneCEnvironment:
    """Task-owned file infobase seeded from source files and recreated after ambiguity."""

    def __init__(
        self,
        settings: DisposableOneCSettings,
        *,
        runner: ProcessRunner | None = None,
        cli_factory: Callable[[OneCCliSettings], _DatabaseUpdater] = OneCCliAdapter,
    ) -> None:
        self.settings = settings
        self._runner = runner or AsyncOwnedProcessRunner()
        self._cli_factory = cli_factory

    @property
    def infobase_path(self) -> Path:
        return self.settings.run_root / "infobase"

    async def ensure(
        self,
        controls: OperationControls,
        *,
        recreate: bool = False,
    ) -> None:
        if recreate and self.settings.run_root.exists():
            self.cleanup()
        if self.settings.run_root.exists():
            self._validate_owned_root()
            try:
                self._validate_ready_existing()
                return
            except DisposableOneCError:
                # A safely owned run without the post-UpdateDBCfg readiness marker is a torn
                # bootstrap, not a reusable TEST. Delete only the proven-owned tree and rebuild.
                self.cleanup()
        await self._create(controls)

    async def recreate(self, controls: OperationControls) -> None:
        await self.ensure(controls, recreate=True)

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
                )
            )
            update = await cli.update_database(controls)
            if update.status is not OperationStatus.SUCCEEDED:
                raise DisposableOneCError(
                    "fresh disposable 1C infobase failed authoritative initial UpdateDBCfg"
                )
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
            raise DisposableOneCError(f"1C bootstrap phase {phase} was cancelled")
        if outcome.timed_out or not outcome.termination_confirmed:
            raise DisposableOneCError(f"1C bootstrap phase {phase} did not terminate cleanly")
        native = _read_native_result(result_path)
        if not outcome.started or outcome.exit_code != 0 or native != "0":
            raise DisposableOneCError(
                f"1C bootstrap phase {phase} failed (process={outcome.exit_code}, native={native})"
            )

    def _write_ready_marker(self) -> None:
        destination = self.settings.run_root / _READY_MARKER
        temp = self.settings.run_root / f".{_READY_MARKER}.{uuid4().hex}.tmp"
        try:
            with temp.open("xb") as stream:
                stream.write(_READY_VALUE.encode("ascii"))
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
            or ready_value != _READY_VALUE
        ):
            raise DisposableOneCError("owned disposable TEST readiness marker is invalid")
        try:
            infobase = (self.infobase_path / "1Cv8.1CD").lstat()
        except OSError as exc:
            raise DisposableOneCError("owned disposable TEST infobase is missing") from exc
        if _is_reparse(infobase) or not stat.S_ISREG(infobase.st_mode):
            raise DisposableOneCError("owned disposable TEST infobase is unsafe")

    def cleanup(self) -> None:
        run = self.settings.run_root
        if not run.exists():
            return
        self._validate_owned_root()
        _validate_tree_without_links(run)
        shutil.rmtree(run)


def _validate_tree_without_links(root: Path) -> None:
    pending = [root]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if _is_reparse(info) or stat.S_ISLNK(info.st_mode):
                    raise DisposableOneCError(
                        f"refusing cleanup because disposable TEST contains a link: {entry.path}"
                    )
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))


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
