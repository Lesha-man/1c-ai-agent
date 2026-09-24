from pathlib import Path


def test_python_ci_checks_exact_pr_head() -> None:
    workflow = (
        Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
    ).read_text(encoding="utf-8")

    exact_ref = "ref: ${{ github.event.pull_request.head.sha || github.sha }}"
    exact_env = "EXPECTED_SHA: ${{ github.event.pull_request.head.sha || github.sha }}"
    assert exact_ref in workflow
    assert exact_env in workflow
    assert "git rev-parse HEAD" in workflow
    assert "Python CI checkout does not match the expected exact commit." in workflow
