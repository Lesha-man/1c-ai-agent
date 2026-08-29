from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "ci" / "run-private-realistic-paid.ps1"


def _bootstrap(text: str) -> str:
    match = re.search(r'^\s*\$candidateBootstrap = "([^"]+)"\s*$', text, re.MULTILINE)
    assert match is not None
    return match.group(1)


def test_candidate_bootstrap_uses_isolated_python_before_job_gate() -> None:
    text = RUNNER.read_text(encoding="utf-8")
    start = text.index('$phase = "candidate-execution"')
    end = text.index('$phase = "broker-budget-read"', start)
    block = text[start:end]

    isolated = block.index('"-I"')
    no_site = block.index('"-S"', isolated)
    command = block.index('"-c", (ConvertTo-NativeArgument $candidateBootstrap)', no_site)
    assign = block.index("$candidateJob.Assign($candidateProcess)", command)
    gate = block.index("[IO.FileMode]::CreateNew", assign)

    assert isolated < no_site < command < assign < gate
    assert "site.main();sys.path.insert(0,os.getcwd())" in block


def test_candidate_controlled_python_modules_cannot_run_before_gate(tmp_path: Path) -> None:
    text = RUNNER.read_text(encoding="utf-8")
    bootstrap = _bootstrap(text)
    gate = tmp_path / "job-assigned.ready"
    candidate_marker = tmp_path / "candidate-ran.txt"
    poison_marker = tmp_path / "poison-imported.txt"

    for name in ("os.py", "runpy.py", "site.py"):
        (tmp_path / name).write_text(
            "from pathlib import Path\n"
            f"Path({str(poison_marker)!r}).write_text('poison', encoding='ascii')\n",
            encoding="utf-8",
        )
    candidate = tmp_path / "candidate.py"
    candidate.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "Path(sys.argv[1]).write_text('ran', encoding='ascii')\n",
        encoding="utf-8",
    )

    environment = dict(os.environ)
    environment["ONEC_CANDIDATE_JOB_GATE"] = str(gate)
    environment["PYTHONPATH"] = str(tmp_path)
    environment["PYTHONHOME"] = str(tmp_path)
    process = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", bootstrap, str(candidate), str(candidate_marker)],
        cwd=tmp_path,
        env=environment,
    )
    try:
        time.sleep(0.3)
        assert process.poll() is None
        assert not poison_marker.exists()
        assert not candidate_marker.exists()
        gate.write_text("assigned", encoding="ascii")
        assert process.wait(timeout=10) == 0
        assert candidate_marker.read_text(encoding="ascii") == "ran"
        assert not poison_marker.exists()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
