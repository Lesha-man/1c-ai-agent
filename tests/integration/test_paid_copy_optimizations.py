from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_seeded_source_copy_uses_multithreaded_bounded_robocopy_on_windows() -> None:
    text = (ROOT / "tests" / "realistic" / "private_tasks.py").read_text(encoding="utf-8")

    assert 'shutil.which("robocopy") if os.name == "nt" else None' in text
    assert '"/MT:16"' in text
    assert "timeout=_COPY_TIMEOUT_SECONDS" in text
    assert "if result.returncode > 7:" in text


def test_baseline_infobase_clone_uses_multithreaded_robocopy_on_windows() -> None:
    text = (ROOT / "integrations" / "disposable_onec.py").read_text(encoding="utf-8")

    assert "_copy_tree_fast(baseline, self.infobase_path)" in text
    assert 'shutil.which("robocopy") if os.name == "nt" else None' in text
    assert '"/MT:16"' in text
    assert "if completed.returncode > 7:" in text
