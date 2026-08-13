from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

import pytest

import integrations.onec_mcp.bootstrap as bootstrap_module
from integrations.onec_mcp.adapter import REVISION_MARKER, UPSTREAM_REVISION
from integrations.onec_mcp.bootstrap import OneCMcpBootstrapError, materialize

_ROOT = "Adam-Rubinstein-1C_mcp-pinned"
_LICENSE = """MIT License

Copyright (c) upstream

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the \"Software\"), to deal
in the Software without restriction.
"""
_REQUIRED: dict[str, bytes] = {
    "LICENSE": _LICENSE.encode(),
    "requirements.txt": b"mcp>=1.2.0\n",
    "packages/shared/onec_mcp_shared/__init__.py": b"# shared\n",
    "packages/shared/onec_mcp_shared/adopt_check.py": b"# adopt\n",
    "packages/shared/onec_mcp_shared/config_root.py": b"# config\n",
    "packages/shared/onec_mcp_shared/server_run.py": b"# run\n",
    "packages/shared/onec_mcp_shared/session.py": b"# session\n",
    "packages/shared/onec_mcp_shared/work_gates.py": b"# gates\n",
    "packages/mcp-1c-files/server.py": b"# files\n",
    "packages/mcp-1c-dump/server.py": b"# dump\n",
    "packages/mcp-1c-load/server.py": b"# load\n",
}


def _install_fixture_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {
        PurePosixPath(path): bootstrap_module._git_blob_sha(data)
        for path, data in _REQUIRED.items()
    }
    directories = frozenset(
        parent
        for path in expected
        for parent in path.parents
        if str(parent) != "."
    )
    monkeypatch.setattr(bootstrap_module, "_EXPECTED_BLOBS", expected)
    monkeypatch.setattr(bootstrap_module, "_EXPECTED_DIRECTORIES", directories)


def _archive(
    files: Mapping[str, bytes] | None = None,
    *,
    symlink: str | None = None,
) -> bytes:
    payloads = dict(_REQUIRED if files is None else files)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as bundle:
        for relative, data in payloads.items():
            info = tarfile.TarInfo(f"{_ROOT}/{relative}")
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
        if symlink is not None:
            info = tarfile.TarInfo(f"{_ROOT}/{symlink}")
            info.type = tarfile.SYMTYPE
            info.linkname = "../../outside"
            bundle.addfile(info)
    return stream.getvalue()


def test_repository_pin_metadata_matches_bootstrap_manifest() -> None:
    metadata_path = Path(bootstrap_module.__file__).with_name("upstream.json")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert metadata["revision"] == UPSTREAM_REVISION
    assert metadata["expected_blobs"] == {
        path.as_posix(): sha for path, sha in bootstrap_module._EXPECTED_BLOBS.items()
    }


def test_materialize_validates_all_pinned_runtime_blobs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fixture_manifest(monkeypatch)
    destination = tmp_path / "vendor" / "1C_mcp"

    result = materialize(destination, http_get=lambda _url, _max_bytes: _archive())

    assert result == destination
    assert (destination / REVISION_MARKER).read_text(encoding="ascii").strip() == UPSTREAM_REVISION
    assert (destination / "LICENSE").read_text(encoding="utf-8") == _LICENSE
    assert (destination / "packages/mcp-1c-files/server.py").is_file()


def test_existing_pin_rejects_tampered_executable_without_downloading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fixture_manifest(monkeypatch)
    destination = tmp_path / "1C_mcp"
    materialize(destination, http_get=lambda _url, _max_bytes: _archive())
    (destination / "packages/mcp-1c-load/server.py").write_text(
        "# tampered\n",
        encoding="utf-8",
    )
    downloads = 0

    def forbidden_download(_url: str, _max_bytes: int) -> bytes:
        nonlocal downloads
        downloads += 1
        return b""

    with pytest.raises(OneCMcpBootstrapError, match="does not match pinned upstream blob"):
        materialize(destination, http_get=forbidden_download)

    assert downloads == 0


def test_existing_pin_rejects_marker_only_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fixture_manifest(monkeypatch)
    destination = tmp_path / "1C_mcp"
    destination.mkdir()
    (destination / REVISION_MARKER).write_text(UPSTREAM_REVISION + "\n", encoding="ascii")

    with pytest.raises(OneCMcpBootstrapError, match="missing required files"):
        materialize(destination, http_get=lambda _url, _max_bytes: b"should-not-download")


def test_materialize_rejects_auto_loaded_dotenv_and_cleans_partial_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fixture_manifest(monkeypatch)
    destination = tmp_path / "1C_mcp"
    files = {**_REQUIRED, "packages/mcp-1c-load/.env": b"PASSWORD=must-not-load\n"}

    with pytest.raises(OneCMcpBootstrapError, match="prohibited auto-loaded env"):
        materialize(destination, http_get=lambda _url, _max_bytes: _archive(files))

    assert not destination.exists()
    assert list(tmp_path.glob(".onec-mcp-*")) == []


def test_materialize_rejects_link_in_expected_runtime_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fixture_manifest(monkeypatch)
    files = dict(_REQUIRED)
    files.pop("packages/mcp-1c-files/server.py")

    with pytest.raises(OneCMcpBootstrapError, match="unsafe archive member type"):
        materialize(
            tmp_path / "1C_mcp",
            http_get=lambda _url, _max_bytes: _archive(
                files,
                symlink="packages/mcp-1c-files/server.py",
            ),
        )


def test_existing_materialization_rejects_symlinked_runtime_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fixture_manifest(monkeypatch)
    destination = tmp_path / "1C_mcp"
    materialize(destination, http_get=lambda _url, _max_bytes: _archive())
    target = destination / "packages/mcp-1c-files/server.py"
    outside = tmp_path / "outside.py"
    outside.write_text("# outside\n", encoding="utf-8")
    target.unlink()
    try:
        target.symlink_to(outside)
    except (NotImplementedError, OSError):
        pytest.skip("symlink creation is unavailable on this runner")

    with pytest.raises(OneCMcpBootstrapError, match="not a regular file"):
        materialize(destination, http_get=lambda _url, _max_bytes: b"should-not-download")


def test_existing_materialization_rejects_wrong_revision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fixture_manifest(monkeypatch)
    destination = tmp_path / "1C_mcp"
    materialize(destination, http_get=lambda _url, _max_bytes: _archive())
    (destination / REVISION_MARKER).write_text("0" * 40 + "\n", encoding="ascii")

    with pytest.raises(OneCMcpBootstrapError, match="does not match pin"):
        materialize(destination, http_get=lambda _url, _max_bytes: b"should-not-download")
