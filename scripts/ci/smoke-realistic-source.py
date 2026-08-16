from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from integrations.disposable_onec import DisposableOneCEnvironment, DisposableOneCSettings
from integrations.onec_cli import OneCCliAdapter, OneCCliSettings, resolve_onec_executable
from tests.realistic.provenance import attest_source_checkout
from tools.onec import OperationControls, OperationStatus

_CONTROLS = OperationControls(timeout_seconds=900.0)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Load the exact pinned realistic 1C source into a fresh disposable TEST infobase "
            "and require an authoritative Designer configuration check."
        )
    )
    parser.add_argument("--source-checkout", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--onec-executable", type=Path)
    return parser


async def _run(args: argparse.Namespace) -> int:
    source_root = attest_source_checkout(args.source_checkout)
    executable, reason = resolve_onec_executable(args.onec_executable)
    if executable is None:
        raise RuntimeError(reason or "1C executable is unavailable")

    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.mkdir(exist_ok=False)
    run_root = output / "onec-run"
    evidence_root = output / "evidence"
    environment = DisposableOneCEnvironment(
        DisposableOneCSettings(executable, source_root, run_root, evidence_root)
    )
    summary: dict[str, object] = {
        "source_checkout": str(args.source_checkout.resolve()),
        "source_root": str(source_root),
        "onec_executable": str(executable),
        "fresh_test": False,
        "designer_check": "not-run",
        "cleanup": "not-run",
    }
    try:
        created = await environment.ensure(_CONTROLS)
        summary["fresh_test"] = created
        if not created:
            raise RuntimeError("realistic source smoke did not create a fresh TEST infobase")
        cli = OneCCliAdapter(
            OneCCliSettings(
                infobase_path=environment.infobase_path,
                evidence_root=evidence_root / "designer-check",
                executable=executable,
                disposable_test_infobase=True,
            )
        )
        checked = await cli.check_configuration(_CONTROLS)
        summary["designer_check"] = checked.status.value
        if checked.status is not OperationStatus.SUCCEEDED:
            raise RuntimeError("realistic source failed authoritative Designer verification")
        attest_source_checkout(args.source_checkout)
        return 0
    finally:
        try:
            if run_root.exists():
                environment.cleanup()
            summary["cleanup"] = "success"
        except Exception as exc:  # noqa: BLE001
            summary["cleanup"] = f"failed:{type(exc).__name__}"
            raise
        finally:
            (output / "summary.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )


def main() -> int:
    return asyncio.run(_run(_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
