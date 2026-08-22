from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Final
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "onec" / "TestConfiguration"

_SAFE_NAME: Final = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_REPARSE: Final = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
_ONEC_EMPTY: Final = "onec-empty"
_ONEC_LOADED: Final = "onec-loaded"
_ONEC_READY: Final = "onec-ready"
_ENTERPRISE_SKILLS: Final = "enterprise-cc-skills"
_ENTERPRISE_RUNTIME: Final = "enterprise-runtime"


class SeedError(RuntimeError):
    """Fail-closed error for immutable run-owned CI preparation."""


@dataclass(frozen=True, slots=True)
class TreeManifest:
    fingerprint: str
    file_count: int
    total_bytes: int


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))


def _is_link(path: Path) -> bool:
    info = path.lstat()
    attributes = int(getattr(info, "st_file_attributes", 0))
    return path.is_symlink() or bool(attributes & _REPARSE)


def _require_real_directory(path: Path, label: str) -> None:
    if not path.is_dir() or _is_link(path):
        raise SeedError(f"{label} must be a real directory without links/reparse points")


def _strict_child(path: Path, parent: Path) -> bool:
    return path != parent and parent in path.parents


def _remove_tree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=False)


def tree_manifest(root: Path) -> TreeManifest:
    root = _absolute(root)
    _require_real_directory(root, "seed tree")
    digest = hashlib.sha256()
    file_count = 0
    total_bytes = 0
    for item in sorted(root.rglob("*"), key=lambda path: path.relative_to(root).as_posix()):
        if _is_link(item):
            raise SeedError("seed tree contains a link/reparse point")
        relative = item.relative_to(root).as_posix()
        if item.is_dir():
            digest.update(f"D\0{relative}\0".encode())
            continue
        if not item.is_file():
            raise SeedError("seed tree contains an unsupported filesystem entry")
        before = item.stat()
        item_digest = hashlib.sha256()
        with item.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                item_digest.update(chunk)
        after = item.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise SeedError("seed tree changed while it was being fingerprinted")
        digest.update(f"F\0{relative}\0{before.st_size}\0".encode())
        digest.update(item_digest.digest())
        file_count += 1
        total_bytes += before.st_size
    return TreeManifest(digest.hexdigest(), file_count, total_bytes)


class RunOwnedSeedStore:
    """Immutable directory seeds scoped to one real-1C pytest session."""

    def __init__(
        self,
        root: Path,
        diagnostics_root: Path,
        *,
        allowed_consumer_roots: tuple[Path, ...],
    ) -> None:
        self.root = _absolute(root)
        self.diagnostics_root = _absolute(diagnostics_root)
        if self.root.exists() or self.root.is_symlink():
            raise SeedError("seed root must not already exist")
        _require_real_directory(self.root.parent, "seed root parent")
        if self.diagnostics_root == self.root or _strict_child(self.diagnostics_root, self.root):
            raise SeedError("seed diagnostics must be outside the disposable seed root")
        self._allowed = tuple(_absolute(path) for path in allowed_consumer_roots)
        if not self._allowed:
            raise SeedError("seed store requires an explicit consumer allowlist")
        self._id = uuid4().hex
        self._records: dict[str, TreeManifest] = {}
        self._consumers: set[Path] = set()
        self._build_seconds: dict[str, float] = {}
        self._clone_seconds: dict[str, float] = {}
        self._clone_counts: dict[str, int] = {}
        self._closed = False
        self.diagnostics_root.mkdir(parents=True, exist_ok=True)
        try:
            self.root.mkdir()
            (self.root / ".onec-ai-ci-seed-store").write_text(self._id, encoding="utf-8")
            (self.root / "seeds").mkdir()
            (self.root / "build").mkdir()
            self._write_summary()
        except OSError:
            if self.root.exists() and not self.root.is_symlink():
                _remove_tree(self.root)
            raise

    def _check_open(self) -> None:
        marker = self.root / ".onec-ai-ci-seed-store"
        if self._closed or not marker.is_file() or marker.read_text().strip() != self._id:
            raise SeedError("seed store ownership is missing or invalid")

    def _seed_path(self, name: str) -> Path:
        if not _SAFE_NAME.fullmatch(name):
            raise SeedError("unsafe seed name")
        return self.root / "seeds" / name

    def register_consumer_root(self, root: Path) -> None:
        self._check_open()
        root = _absolute(root)
        _require_real_directory(root, "seed consumer root")
        allowed = next(
            (candidate for candidate in self._allowed if _strict_child(root, candidate)),
            None,
        )
        if allowed is None:
            raise SeedError("seed consumer root is outside the run-owned allowlist")
        _require_real_directory(allowed, "seed consumer allowlist root")
        current = root
        while current != allowed:
            if _is_link(current):
                raise SeedError("seed consumer path contains a link/reparse point")
            current = current.parent
        marker = root / ".onec-ai-ci-seed-consumer"
        if marker.exists() and (
            not marker.is_file() or marker.is_symlink() or marker.read_text().strip() != self._id
        ):
            raise SeedError("seed consumer marker is invalid")
        if not marker.exists():
            marker.write_text(self._id, encoding="utf-8")
        self._consumers.add(root)

    def has(self, name: str) -> bool:
        return name in self._records

    def verify(self, name: str) -> None:
        self._check_open()
        expected = self._records.get(name)
        if expected is None:
            raise SeedError(f"seed {name!r} is not prepared")
        try:
            actual = tree_manifest(self._seed_path(name))
        except (OSError, SeedError) as exc:
            raise SeedError(f"seed {name!r} is missing or stale") from exc
        if actual != expected:
            raise SeedError(f"seed {name!r} is missing or stale")

    def adopt(self, name: str, source: Path, *, build_seconds: float) -> None:
        self._check_open()
        source = _absolute(source)
        if not _strict_child(source, self.root / "build"):
            raise SeedError("only store-owned build output may become a seed")
        destination = self._seed_path(name)
        if name in self._records or destination.exists():
            raise SeedError(f"seed {name!r} already exists")
        source.replace(destination)
        self._records[name] = tree_manifest(destination)
        self._build_seconds[name] = build_seconds
        self._write_summary()

    def capture(self, name: str, source: Path) -> None:
        self._check_open()
        destination = self._seed_path(name)
        if name in self._records or destination.exists():
            raise SeedError(f"seed {name!r} already exists")
        expected = tree_manifest(source)
        started = perf_counter()
        try:
            shutil.copytree(source, destination, copy_function=shutil.copyfile, symlinks=False)
            actual = tree_manifest(destination)
            if actual != expected:
                raise SeedError(f"seed {name!r} does not match captured source")
        except (OSError, SeedError):
            if destination.exists():
                _remove_tree(destination)
            raise
        self._records[name] = actual
        self._build_seconds[name] = perf_counter() - started
        self._write_summary()

    def _copy(self, name: str, destination: Path) -> None:
        self.verify(name)
        expected = self._records[name]
        try:
            shutil.copytree(
                self._seed_path(name),
                destination,
                copy_function=shutil.copyfile,
                symlinks=False,
            )
            if tree_manifest(destination) != expected:
                raise SeedError(f"clone of seed {name!r} is not exact")
        except (OSError, SeedError) as exc:
            if destination.exists():
                _remove_tree(destination)
            if isinstance(exc, SeedError):
                raise
            raise SeedError(f"seed {name!r} could not be cloned: {exc}") from exc

    def clone(self, name: str, destination: Path) -> None:
        self._check_open()
        destination = _absolute(destination)
        if destination.parent not in self._consumers:
            raise SeedError("seed destination parent is not a registered run-owned consumer")
        if destination.exists() or destination.is_symlink():
            raise SeedError("seed destination must not already exist")
        started = perf_counter()
        self._copy(name, destination)
        elapsed = perf_counter() - started
        self._clone_counts[name] = self._clone_counts.get(name, 0) + 1
        self._clone_seconds[name] = self._clone_seconds.get(name, 0.0) + elapsed
        self._write_summary()

    def clone_for_build(self, name: str, destination: Path) -> None:
        destination = _absolute(destination)
        if not _strict_child(destination, self.root / "build"):
            raise SeedError("internal clone escaped seed build root")
        self._copy(name, destination)

    def matches(self, name: str, path: Path) -> bool:
        self.verify(name)
        path = _absolute(path)
        if path.is_symlink():
            raise SeedError(f"seed candidate path for {name!r} is unsafe or unreadable")
        if not path.exists():
            return False
        try:
            actual = tree_manifest(path)
        except (OSError, SeedError) as exc:
            raise SeedError(f"seed candidate path for {name!r} is unsafe or unreadable") from exc
        return actual == self._records[name]

    def replace_matching(self, expected: str, replacement: str, path: Path) -> bool:
        path = _absolute(path)
        if path.parent not in self._consumers or not self.matches(expected, path):
            return False
        _remove_tree(path)
        self.clone(replacement, path)
        return True

    def close(self) -> None:
        if self._closed:
            return
        failure: Exception | None = None
        try:
            for name in tuple(self._records):
                self.verify(name)
        except (OSError, SeedError) as exc:
            failure = exc

        owned = False
        try:
            marker = self.root / ".onec-ai-ci-seed-store"
            if not marker.is_file() or marker.read_text().strip() != self._id:
                raise SeedError("refusing cleanup without the exact seed ownership marker")
            owned = True
        except (OSError, SeedError) as exc:
            failure = failure or exc

        if owned:
            try:
                self._write_summary()
            except OSError as exc:
                failure = failure or exc
            try:
                _remove_tree(self.root)
            except OSError as exc:
                failure = failure or exc

        self._closed = True
        if failure is not None:
            raise SeedError(f"seed verification/cleanup failed: {failure}") from failure

    def _write_summary(self) -> None:
        payload = {
            "schema_version": 1,
            "profiles": {
                name: {
                    "fingerprint": manifest.fingerprint,
                    "file_count": manifest.file_count,
                    "total_bytes": manifest.total_bytes,
                    "build_seconds": round(self._build_seconds.get(name, 0.0), 3),
                    "clone_count": self._clone_counts.get(name, 0),
                    "clone_seconds": round(self._clone_seconds.get(name, 0.0), 3),
                }
                for name, manifest in sorted(self._records.items())
            },
        }
        (self.diagnostics_root / "seed-session-summary.json").write_text(
            json.dumps(payload, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )


def _read_native_result(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16").strip()
    return data.decode("utf-8-sig").strip()


def _kill_owned_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    else:
        process.kill()
    process.wait(timeout=15)


def _run_process(
    command: list[str],
    *,
    timeout: float,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _kill_owned_process_tree(process)
        raise SeedError("owned seed preparation process timed out") from exc
    if process.returncode is None:
        raise SeedError("owned seed preparation process exited without a return code")
    return process.returncode, stdout, stderr


class _CiSeedSession:
    def __init__(
        self,
        root: Path,
        diagnostics_root: Path,
        *,
        allowed_consumer_roots: tuple[Path, ...],
    ) -> None:
        self.store = RunOwnedSeedStore(
            root,
            diagnostics_root,
            allowed_consumer_roots=allowed_consumer_roots,
        )
        self.diagnostics = _absolute(diagnostics_root)
        self.fixture_manifest = tree_manifest(FIXTURE)
        self.executable: Path | None = None
        self.lock = threading.RLock()

    def _bind_executable(self, executable: Path) -> Path:
        executable = _absolute(executable)
        if not executable.is_file() or _is_link(executable):
            raise SeedError("1C seed executable is missing or unsafe")
        if self.executable is None:
            self.executable = executable
        elif self.executable != executable:
            raise SeedError("1C seed session cannot mix platform executables")
        if tree_manifest(FIXTURE) != self.fixture_manifest:
            raise SeedError("repository fixture changed during the seed session")
        return executable

    def _onec_phase(
        self,
        executable: Path,
        arguments: tuple[str, ...],
        phase: str,
    ) -> None:
        evidence = self.diagnostics / "onec-seeds"
        evidence.mkdir(parents=True, exist_ok=True)
        log = evidence / f"{phase}.log"
        result = evidence / f"{phase}.result"
        code, stdout, stderr = _run_process(
            [
                str(executable),
                *arguments,
                "/Out",
                str(log),
                "/DumpResult",
                str(result),
                "/DisableStartupDialogs",
            ],
            timeout=180,
            cwd=ROOT,
        )
        native = _read_native_result(result) if result.is_file() else "<missing>"
        if code != 0 or native != "0":
            tail = (
                log.read_text(encoding="utf-8", errors="replace")[-4000:] if log.is_file() else ""
            )
            raise SeedError(
                f"{phase} failed: process={code}; native={native}; "
                f"stdout={stdout[-1000:]}; stderr={stderr[-1000:]}; out={tail}"
            )

    def ensure_onec(self, profile: str, executable: Path) -> None:
        with self.lock:
            executable = self._bind_executable(executable)
            if self.store.has(profile):
                self.store.verify(profile)
                return
            build = self.store.root / "build" / f"{profile}-{uuid4().hex}"
            build.mkdir()
            infobase = build / "infobase"
            started = perf_counter()
            try:
                if profile == _ONEC_EMPTY:
                    self._onec_phase(
                        executable,
                        ("CREATEINFOBASE", f"File={infobase};"),
                        "00-seed-empty",
                    )
                elif profile == _ONEC_LOADED:
                    self.ensure_onec(_ONEC_EMPTY, executable)
                    self.store.clone_for_build(_ONEC_EMPTY, infobase)
                    self._onec_phase(
                        executable,
                        (
                            "DESIGNER",
                            "/F",
                            str(infobase),
                            "/LoadConfigFromFiles",
                            str(FIXTURE),
                            "-Format",
                            "Hierarchical",
                        ),
                        "10-seed-loaded",
                    )
                elif profile == _ONEC_READY:
                    self.ensure_onec(_ONEC_LOADED, executable)
                    self.store.clone_for_build(_ONEC_LOADED, infobase)
                    self._onec_phase(
                        executable,
                        ("DESIGNER", "/F", str(infobase), "/UpdateDBCfg"),
                        "20-seed-ready",
                    )
                else:
                    raise SeedError(f"unknown 1C seed profile {profile!r}")
                if not (infobase / "1Cv8.1CD").is_file():
                    raise SeedError(f"1C seed {profile!r} did not produce a database")
                self.store.adopt(
                    profile,
                    infobase,
                    build_seconds=perf_counter() - started,
                )
            finally:
                if build.exists():
                    _remove_tree(build)

    def ensure_enterprise(self, prepare_script: Path) -> None:
        with self.lock:
            if self.store.has(_ENTERPRISE_RUNTIME):
                self.store.verify(_ENTERPRISE_RUNTIME)
                self.store.verify(_ENTERPRISE_SKILLS)
                return
            prepare_script = _absolute(prepare_script)
            if not prepare_script.is_file() or _is_link(prepare_script):
                raise SeedError("Enterprise preparation script is missing or unsafe")
            build = self.store.root / "build" / f"enterprise-{uuid4().hex}"
            build.mkdir()
            powershell = shutil.which("powershell.exe") or shutil.which("powershell")
            if powershell is None:
                raise SeedError("PowerShell is required for Enterprise runtime seed")
            allowed_environment = {
                "APPDATA",
                "COMSPEC",
                "HOME",
                "HOMEDRIVE",
                "HOMEPATH",
                "LOCALAPPDATA",
                "PATH",
                "PATHEXT",
                "SYSTEMROOT",
                "TEMP",
                "TMP",
                "USERPROFILE",
                "WINDIR",
            }
            env = {
                key: value
                for key, value in os.environ.items()
                if key.upper() in allowed_environment
            }
            started = perf_counter()
            try:
                code, stdout, stderr = _run_process(
                    [
                        powershell,
                        "-NoProfile",
                        "-File",
                        str(prepare_script),
                        "-RunRoot",
                        str(build),
                    ],
                    timeout=600,
                    cwd=ROOT,
                    env=env,
                )
                safe_stdout = stdout.replace(str(build), "<seed-root>").replace(
                    str(ROOT), "<repo-root>"
                )
                safe_stderr = stderr.replace(str(build), "<seed-root>").replace(
                    str(ROOT), "<repo-root>"
                )
                (self.diagnostics / "enterprise-seed-bootstrap.txt").write_text(
                    f"exit_code={code}\nstdout:\n{safe_stdout[-4000:]}\n"
                    f"stderr:\n{safe_stderr[-4000:]}\n",
                    encoding="utf-8",
                )
                if code != 0:
                    raise SeedError(f"Enterprise runtime seed failed with exit code {code}")
                elapsed = perf_counter() - started
                self.store.adopt(
                    _ENTERPRISE_SKILLS,
                    build / "cc-1c-skills",
                    build_seconds=elapsed,
                )
                self.store.adopt(
                    _ENTERPRISE_RUNTIME,
                    build / "enterprise-runtime",
                    build_seconds=elapsed,
                )
            finally:
                if build.exists():
                    _remove_tree(build)

    def materialize_enterprise(self, run_root: Path, prepare_script: Path) -> None:
        self.ensure_enterprise(prepare_script)
        self.store.register_consumer_root(run_root)
        for seed, target_name in (
            (_ENTERPRISE_SKILLS, "cc-1c-skills"),
            (_ENTERPRISE_RUNTIME, "enterprise-runtime"),
        ):
            target = run_root / target_name
            if target.exists():
                if not self.store.matches(seed, target):
                    raise SeedError(f"existing {target_name!r} does not match immutable seed")
                continue
            self.store.clone(seed, target)


_GLOBAL_LOCK = threading.RLock()
_GLOBAL: _CiSeedSession | None = None


def configure_ci_seed_session(
    root: Path,
    diagnostics_root: Path,
    *,
    allowed_consumer_roots: tuple[Path, ...],
) -> None:
    global _GLOBAL
    with _GLOBAL_LOCK:
        if _GLOBAL is not None:
            raise SeedError("CI seed session is already configured")
        _GLOBAL = _CiSeedSession(
            root,
            diagnostics_root,
            allowed_consumer_roots=allowed_consumer_roots,
        )


def close_ci_seed_session() -> None:
    global _GLOBAL
    with _GLOBAL_LOCK:
        session = _GLOBAL
        _GLOBAL = None
    if session is not None:
        session.store.close()


def _phase_target(arguments: tuple[str, ...]) -> Path | None:
    if "/F" not in arguments:
        return None
    index = arguments.index("/F")
    return Path(arguments[index + 1]) if index + 1 < len(arguments) else None


def _write_seed_evidence(diagnostics: Path, phase: str, profile: str) -> None:
    diagnostics.mkdir(parents=True, exist_ok=True)
    (diagnostics / f"{phase}.log").write_text(
        f"ci_seed_clone={profile}\nsource=repository-controlled\n",
        encoding="utf-8",
    )
    (diagnostics / f"{phase}.result").write_text("0\n", encoding="utf-8")


def try_seed_setup_phase(
    executable: Path,
    arguments: tuple[str, ...] | list[str],
    diagnostics: Path,
    phase: str,
) -> bool:
    """Use a seed only for exact pristine fixture bootstrap phases."""
    with _GLOBAL_LOCK:
        session = _GLOBAL
    if session is None:
        return False
    argv = tuple(arguments)
    if len(argv) >= 2 and argv[0].upper() == "CREATEINFOBASE":
        connection = argv[1]
        if not connection.startswith("File=") or not connection.endswith(";"):
            return False
        create_target = Path(connection[5:-1])
        session.store.register_consumer_root(_absolute(create_target).parent)
        session.ensure_onec(_ONEC_EMPTY, executable)
        session.store.clone(_ONEC_EMPTY, create_target)
        _write_seed_evidence(diagnostics, phase, _ONEC_EMPTY)
        return True

    target = _phase_target(argv)
    if target is None:
        return False
    if "/LoadConfigFromFiles" in argv:
        index = argv.index("/LoadConfigFromFiles")
        if index + 1 >= len(argv):
            return False
        source = _absolute(Path(argv[index + 1]))
        if source != _absolute(FIXTURE) or tree_manifest(source) != session.fixture_manifest:
            return False
        session.ensure_onec(_ONEC_LOADED, executable)
        replaced = session.store.replace_matching(_ONEC_EMPTY, _ONEC_LOADED, target)
        if replaced:
            _write_seed_evidence(diagnostics, phase, _ONEC_LOADED)
        return replaced

    if "/UpdateDBCfg" in argv:
        session.ensure_onec(_ONEC_READY, executable)
        replaced = session.store.replace_matching(_ONEC_LOADED, _ONEC_READY, target)
        if replaced:
            _write_seed_evidence(diagnostics, phase, _ONEC_READY)
        return replaced
    return False


def try_materialize_enterprise_runtime(
    run_root: Path,
    prepare_script: Path,
    diagnostics: Path,
) -> bool:
    with _GLOBAL_LOCK:
        session = _GLOBAL
    if session is None:
        return False
    session.materialize_enterprise(run_root, prepare_script)
    diagnostics.mkdir(parents=True, exist_ok=True)
    (diagnostics / "20-enterprise-runtime.txt").write_text(
        "exit_code=0\nsource=run-owned-session-seed\n",
        encoding="utf-8",
    )
    return True
