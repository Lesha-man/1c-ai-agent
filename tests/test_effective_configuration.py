from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest

from integrations.effective_configuration import (
    EffectiveConfigurationError,
    EffectiveConfigurationManifest,
    ExistingExtensionInput,
    cleanup_existing_extension_snapshot,
    normalize_existing_extensions,
    parse_existing_extensions,
    prepare_existing_extension_snapshot,
    reopen_existing_extension_snapshot,
    source_tree_fingerprint,
)


def _source(root: Path, text: str = "Процедура Тест()\nКонецПроцедуры\n") -> Path:
    module = root / "CommonModules" / "Shared" / "Ext"
    module.mkdir(parents=True)
    (module / "Module.bsl").write_text(text, encoding="utf-8")
    return root


def _extension(root: Path, name: str, *, revision: str = "rev") -> ExistingExtensionInput:
    return ExistingExtensionInput(
        name,
        _source(root),
        f"fixture:{name}",
        revision,
    )


def test_manifest_orders_extensions_and_never_persists_local_paths(tmp_path: Path) -> None:
    beta = _extension(tmp_path / "private-beta", "Beta")
    alpha = _extension(tmp_path / "private-alpha", "Alpha")

    manifest = EffectiveConfigurationManifest("base-origin", "base-rev", (beta, alpha))
    payload = manifest.to_dict()
    extensions = cast(list[dict[str, object]], payload["extensions"])

    assert [item["name"] for item in extensions] == ["Alpha", "Beta"]
    serialized = json.dumps(payload, ensure_ascii=False)
    assert str(tmp_path) not in serialized
    assert len(manifest.fingerprint) == 64


@pytest.mark.parametrize(
    ("origin", "revision"),
    [
        (r"C:\private\customer", "release-42"),
        ("customer-export", "https://user:token@example.invalid/release"),
        ("user:token@example.invalid", "release-42"),
    ],
)
def test_provenance_identity_rejects_paths_and_credential_bearing_values(
    tmp_path: Path,
    origin: str,
    revision: str,
) -> None:
    source = _source(tmp_path / "extension")

    with pytest.raises(EffectiveConfigurationError, match="without paths or credentials"):
        ExistingExtensionInput("Existing", source, origin, revision)


def test_base_provenance_identity_is_sanitized() -> None:
    with pytest.raises(EffectiveConfigurationError, match="without paths or credentials"):
        EffectiveConfigurationManifest(r"C:\private\base", "release-42")


def test_source_fingerprint_changes_with_any_material_layer_change(tmp_path: Path) -> None:
    source = _source(tmp_path / "extension")
    before = source_tree_fingerprint(source)
    (source / "CommonModules" / "Shared" / "Ext" / "Module.bsl").write_text(
        "Процедура Тест()\n\tВозврат;\nКонецПроцедуры\n",
        encoding="utf-8",
    )
    after = source_tree_fingerprint(source)
    assert before != after


def test_duplicate_extension_names_are_rejected_case_insensitively(tmp_path: Path) -> None:
    first = _extension(tmp_path / "first", "Existing")
    second = _extension(tmp_path / "second", "existing")
    with pytest.raises(EffectiveConfigurationError, match="duplicate"):
        normalize_existing_extensions((first, second))


@pytest.mark.parametrize(
    ("active", "safe_mode", "message"),
    [
        (False, True, "inactive"),
        (True, False, "safe mode"),
    ],
)
def test_unsupported_attachment_security_state_fails_closed(
    tmp_path: Path,
    active: bool,
    safe_mode: bool,
    message: str,
) -> None:
    source = _source(tmp_path / "extension")
    with pytest.raises(EffectiveConfigurationError, match=message):
        ExistingExtensionInput(
            "Existing",
            source,
            "fixture",
            "rev",
            active=active,
            safe_mode=safe_mode,
        )


def test_declared_fingerprint_mismatch_fails_closed(tmp_path: Path) -> None:
    source = _source(tmp_path / "extension")
    with pytest.raises(EffectiveConfigurationError, match="fingerprint mismatch"):
        ExistingExtensionInput(
            "Existing",
            source,
            "fixture",
            "rev",
            source_fingerprint="0" * 64,
        )


def test_prepare_reopen_and_cleanup_preserve_exact_immutable_sources(tmp_path: Path) -> None:
    alpha = _extension(tmp_path / "alpha", "Alpha")
    beta = _extension(tmp_path / "beta", "Beta")
    destination = tmp_path / "run-owned-effective"

    prepared = prepare_existing_extension_snapshot((beta, alpha), destination)
    assert [item.name for item in prepared] == ["Alpha", "Beta"]
    assert all(item.source_root.is_relative_to(destination) for item in prepared)
    assert [item.source_fingerprint for item in prepared] == [
        alpha.source_fingerprint,
        beta.source_fingerprint,
    ]

    reopened = reopen_existing_extension_snapshot((alpha, beta), destination)
    assert [item.source_fingerprint for item in reopened] == [
        alpha.source_fingerprint,
        beta.source_fingerprint,
    ]

    cleanup_existing_extension_snapshot(destination)
    assert not destination.exists()


def test_reopen_rejects_changed_or_missing_snapshot_layer(tmp_path: Path) -> None:
    extension = _extension(tmp_path / "source", "Existing")
    destination = tmp_path / "effective"
    prepare_existing_extension_snapshot((extension,), destination)
    module = (
        destination / "Extensions" / "Existing" / "CommonModules" / "Shared" / "Ext" / "Module.bsl"
    )
    module.write_text("changed", encoding="utf-8")

    with pytest.raises(EffectiveConfigurationError, match="fingerprint mismatch"):
        reopen_existing_extension_snapshot((extension,), destination)


def test_parse_manifest_uses_relative_local_path_but_sanitizes_payload(tmp_path: Path) -> None:
    _source(tmp_path / "extension")
    parsed = parse_existing_extensions(
        [
            {
                "name": "Existing",
                "source_root": "extension",
                "source_origin": "customer-export",
                "source_revision": "release-42",
                "active": True,
                "safe_mode": True,
            }
        ],
        base=tmp_path,
    )
    assert parsed[0].source_root == tmp_path / "extension"
    assert "source_root" not in parsed[0].manifest_payload()


def test_source_tree_rejects_symlink_when_platform_supports_it(tmp_path: Path) -> None:
    source = _source(tmp_path / "source")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = source / "linked.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable")
    with pytest.raises(EffectiveConfigurationError, match="link/reparse"):
        source_tree_fingerprint(source)


def test_source_fingerprint_is_bounded_and_cancellable(tmp_path: Path) -> None:
    source = _source(tmp_path / "bounded")

    with pytest.raises(EffectiveConfigurationError, match="entry limit"):
        source_tree_fingerprint(source, max_entries=1)
    with pytest.raises(EffectiveConfigurationError, match="byte limit"):
        source_tree_fingerprint(source, max_bytes=1)
    with pytest.raises(EffectiveConfigurationError, match="cancelled"):
        source_tree_fingerprint(source, cancelled=lambda: True)


def test_extension_aliases_use_one_canonical_source_identity(tmp_path: Path) -> None:
    source = _source(tmp_path / "shared")
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(source, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlink creation is unavailable")

    direct = ExistingExtensionInput("Direct", source, "fixture:direct", "revision:direct")
    through_alias = ExistingExtensionInput("Alias", alias, "fixture:alias", "revision:alias")

    assert direct.source_root == through_alias.source_root
    with pytest.raises(EffectiveConfigurationError, match="must not overlap"):
        normalize_existing_extensions((direct, through_alias))
