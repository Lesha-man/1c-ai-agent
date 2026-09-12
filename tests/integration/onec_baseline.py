from __future__ import annotations

import hashlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

_SHA256_CHUNK = 8 * 1024 * 1024


class OneCTestBaselineError(RuntimeError):
    """A shared real-1C test baseline is unavailable, stale, or copied incorrectly."""


@dataclass(frozen=True, slots=True)
class OneCTestBaseline:
    executable: Path
    infobase_path: Path
    tree_fingerprint: str

    @classmethod
    def capture(cls, executable: Path, infobase_path: Path) -> OneCTestBaseline:
        executable = Path(os.path.abspath(executable))
        infobase = Path(os.path.abspath(infobase_path))
        if not executable.is_file():
            raise OneCTestBaselineError("1C executable for shared baseline is unavailable")
        return cls(executable, infobase, _tree_fingerprint(infobase))

    def assert_pristine(self) -> None:
        if _tree_fingerprint(self.infobase_path) != self.tree_fingerprint:
            raise OneCTestBaselineError("shared real-1C baseline changed after verification")

    def clone_to(self, target_infobase: Path) -> Path:
        """Copy the verified baseline into one fresh test-owned infobase and attest bytes."""

        self.assert_pristine()
        target = Path(os.path.abspath(target_infobase))
        baseline = self.infobase_path
        if target.exists() or target.is_symlink():
            raise OneCTestBaselineError("shared baseline clone target must be fresh")
        if target == baseline or baseline in target.parents or target in baseline.parents:
            raise OneCTestBaselineError(
                "shared baseline clone target overlaps the immutable baseline"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copytree(baseline, target, copy_function=shutil.copy2)
            if _tree_fingerprint(target) != self.tree_fingerprint:
                raise OneCTestBaselineError(
                    "shared baseline clone differs from verified bytes"
                )
        except BaseException:
            if target.exists() and not target.is_symlink():
                shutil.rmtree(target, ignore_errors=True)
            raise
        return target


def _tree_fingerprint(root: Path) -> str:
    try:
        root.lstat()
    except OSError as exc:
        raise OneCTestBaselineError("shared real-1C baseline is unavailable") from exc
    if root.is_symlink() or not root.is_dir():
        raise OneCTestBaselineError("shared real-1C baseline must be a real directory")

    digest = hashlib.sha256()
    found_database = False
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        if path.is_symlink():
            raise OneCTestBaselineError("shared real-1C baseline contains a symbolic link")
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            digest.update(b"D\0")
            digest.update(relative.encode("utf-8"))
            digest.update(b"\0")
            continue
        if not path.is_file():
            raise OneCTestBaselineError("shared real-1C baseline contains an unsupported entry")
        if relative.casefold() == "1cv8.1cd":
            found_database = True
        digest.update(b"F\0")
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        try:
            with path.open("rb") as stream:
                while chunk := stream.read(_SHA256_CHUNK):
                    digest.update(chunk)
        except OSError as exc:
            raise OneCTestBaselineError(
                "shared real-1C baseline cannot be fingerprinted"
            ) from exc
        digest.update(b"\0")
    if not found_database:
        raise OneCTestBaselineError("shared real-1C baseline has no 1Cv8.1CD")
    return digest.hexdigest()


__all__ = ["OneCTestBaseline", "OneCTestBaselineError"]
