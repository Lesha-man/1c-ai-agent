from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_seeded_source_copy_uses_multithreaded_bounded_robocopy_on_windows() -> None:
    text = (ROOT / "tests" / "realistic" / "private_tasks.py").read_text(encoding="utf-8")

    assert 'shutil.which("robocopy") if os.name == "nt" else None' in text
    assert '"/MT:16"' in text
    assert "timeout=copy_timeout" in text
    assert "copy_timeout = min(copy_timeout, timeout_seconds)" in text
    assert "if result.returncode > 7:" in text


def test_realistic_runner_reuses_one_prepared_source_index() -> None:
    text = (ROOT / "tests" / "realistic" / "runner.py").read_text(encoding="utf-8")

    assert "source = prepare_source(source_checkout)" in text
    assert "tasks = derive_tasks(source)" in text
    assert "pristine = snapshot_tree(source, content_paths=content_paths)" in text
    assert "seeded_target = materialize_seeded_task(" in text
    assert 'timeout_seconds=deadline.require_remaining("source materialization")' in text
    assert "seeded[target_path] = seeded_target" in text
    assert "seeded = snapshot_tree(workspace_root" not in text


def test_baseline_infobase_clone_uses_multithreaded_bounded_robocopy_on_windows() -> None:
    text = (ROOT / "integrations" / "disposable_onec.py").read_text(encoding="utf-8")

    assert "_copy_tree_fast(" in text
    assert "timeout_seconds=controls.timeout_seconds" in text
    assert 'shutil.which("robocopy") if os.name == "nt" else None' in text
    assert '"/MT:16"' in text
    assert "timeout=timeout_seconds" in text
    assert "if completed.returncode > 7:" in text
