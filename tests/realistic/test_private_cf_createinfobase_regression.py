from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "smoke-private-cf-source.ps1"


def test_private_cf_createinfobase_matches_proven_platform_argument_shape() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    create = text[
        text.index('$phase = "00-create-infobase"') : text.index(
            'Invoke-DesignerPhase "10-load-cf"'
        )
    ]

    assert '"/Out", $createLog' in create
    assert '"/DumpResult", $createResult' in create
    assert '"/Out", "`"$createLog`""' not in create
    assert '"/DumpResult", "`"$createResult`""' not in create
    assert "$createNative = Get-NativeResult $createResult" in create
    assert "process_exit=$createExit dump_result=$createNative" in create


def test_private_cf_createinfobase_diagnostics_are_copied_before_owned_cleanup() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    copier = text[
        text.index("function Copy-CreateInfobaseDiagnostics") : text.index(
            "function Remove-OwnedRunRoot"
        )
    ]
    copy_call = text.index("Copy-CreateInfobaseDiagnostics", text.index("try {"))
    catch_start = text.rfind("catch {", 0, copy_call)
    finally_start = text.index("finally {", copy_call)
    catch = text[catch_start:finally_start]

    assert catch_start >= 0
    assert '"00-create-infobase.log"' in copier
    assert '"00-create-infobase.result"' in copier
    assert "Copy-Item -LiteralPath $source" in copier
    assert catch.index("Copy-CreateInfobaseDiagnostics") < catch.index("Remove-OwnedRunRoot")
    assert "create_infobase_exit_code = $createExit" in text
    assert "create_infobase_result = $createNative" in text
    assert "$resolvedCf" not in copier
