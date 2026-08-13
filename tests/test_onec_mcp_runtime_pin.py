from __future__ import annotations

import io
import sys
import tarfile
from pathlib import Path, PurePosixPath

import pytest

import integrations.onec_mcp.bootstrap as bootstrap_module
from integrations.onec_mcp import OneCMcpSettings, OneCMcpTools
from integrations.onec_mcp.bootstrap import materialize
from tools.onec import CapabilityName

_ROOT = "Adam-Rubinstein-1C_mcp-pinned"
_LICENSE = b"MIT License\n\nPermission is hereby granted, free of charge, to any person obtaining a copy\n"
_FILES: dict[str, bytes] = {
    "LICENSE": _LICENSE,
    "requirements.txt": b"mcp>=1.2.0\n",
    "packages/shared/onec_mcp_shared/__init__.py": b"# shared\n",
    "packages/shared/onec_mcp_shared/adopt_check.py": b"# adopt\n",
    "packages/shared/onec_mcp_shared/config_root.py": b"# config\n",
    "packages/shared/onec_mcp_shared/server_run.py": b"# server\n",
    "packages/shared/onec_mcp_shared/session.py": b"# session\n",
    "packages/shared/onec_mcp_shared/work_gates.py": b"# gates\n",
    "packages/mcp-1c-files/server.py": b"# files\n",
    "packages/mcp-1c-dump/server.py": b"# dump\n",
    "packages/mcp-1c-load/server.py": b"# load\n",
}


def _install_fixture_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {
        PurePosixPath(path): bootstrap_module._git_blob_sha(data)
        for path, data in _FILES.items()
    }
    directories = frozenset(
        parent
        for path in expected
        for parent in path.parents
        if str(parent) != "."
    )
    monkeypatch.setattr(bootstrap_module, "_EXPECTED_BLOBS", expected)
    monkeypatch.setattr(bootstrap_module, "_EXPECTED_DIRECTORIES", directories)


def _archive() -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as bundle:
        for relative, data in _FILES.items():
            info = tarfile.TarInfo(f"{_ROOT}/{relative}")
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def _settings(tmp_path: Path, upstream: Path) -> OneCMcpSettings:
    source = tmp_path / "source"
    workspace = tmp_path / "workspace"
    source.mkdir()
    workspace.mkdir()
    return OneCMcpSettings(
        upstream_root=upstream,
        python_executable=Path(sys.executable).resolve(),
        source_root=source,
        workspace_root=workspace,
        evidence_root=tmp_path / "evidence",
    )


def test_default_runtime_revalidates_exact_materialization_before_use(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fixture_manifest(monkeypatch)
    upstream = materialize(
        tmp_path / "vendor" / "1C_mcp",
        http_get=lambda _url, _max_bytes: _archive(),
    )
    settings = _settings(tmp_path, upstream)
    assert OneCMcpTools(settings).capabilities().require(CapabilityName.SEARCH_CODE).available

    (upstream / "packages/mcp-1c-files/server.py").write_text("# tampered\n", encoding="utf-8")
    manifest = OneCMcpTools(settings).capabilities()
    search = manifest.get(CapabilityName.SEARCH_CODE)
    assert search is not None and not search.available
    assert "does not match pinned upstream blob" in (search.unavailable_reason or "")
