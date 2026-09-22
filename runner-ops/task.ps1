$ErrorActionPreference = "Stop"

$productSha = "fb48251dc446ae2c0c6f6efeeadb72b462096890"
$cacheRoot = Join-Path $env:LOCALAPPDATA "1c-ai-agent\private-cf-cache\4427c90493b7e38cbf04a9f76f8adaa626341c0ba2e0e165145909a6bb89049d-8.3.27.1644"
$runRoot = Join-Path $env:RUNNER_TEMP ("issue96-checkconfig-" + [guid]::NewGuid().ToString("N"))
$productRoot = Join-Path $runRoot "product"
$diagRoot = Join-Path $runRoot "diag"
New-Item -ItemType Directory -Path $runRoot | Out-Null
New-Item -ItemType Directory -Path $diagRoot | Out-Null

try {
  if (-not (Test-Path -LiteralPath (Join-Path $cacheRoot "source\Configuration.xml") -PathType Leaf)) {
    throw "Trusted source cache is unavailable."
  }
  if (-not (Test-Path -LiteralPath (Join-Path $cacheRoot "infobase\1Cv8.1CD") -PathType Leaf)) {
    throw "Trusted infobase cache is unavailable."
  }

  & git -C $env:GITHUB_WORKSPACE cat-file -e ($productSha + "^{commit}") 2>$null
  if ($LASTEXITCODE -ne 0) {
    & git -C $env:GITHUB_WORKSPACE fetch --no-tags --depth=1 origin $productSha
    if ($LASTEXITCODE -ne 0) { throw "Could not fetch exact product SHA." }
  }
  $savedPreference = $ErrorActionPreference
  $ErrorActionPreference = "Continue"
  & git -C $env:GITHUB_WORKSPACE worktree add --detach $productRoot $productSha 2>&1 | Write-Output
  $worktreeExit = $LASTEXITCODE
  $ErrorActionPreference = $savedPreference
  if ($worktreeExit -ne 0) { throw "Could not create exact product worktree." }
  $actual = (& git -C $productRoot rev-parse HEAD).Trim().ToLowerInvariant()
  if ($actual -ne $productSha) { throw "Product worktree SHA mismatch." }

  $pyPath = Join-Path $runRoot "probe.py"
  @'
import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PRODUCT = Path(os.environ["ISSUE96_PRODUCT"])
CACHE = Path(os.environ["ISSUE96_CACHE"])
RUN = Path(os.environ["ISSUE96_RUN"])
DIAG = Path(os.environ["ISSUE96_DIAG"])
sys.path.insert(0, str(PRODUCT))

from integrations.cc_1c_skills.bootstrap import materialize
from integrations.cc_1c_skills.forms import PinnedFormEditor
from integrations.onec_cli import AsyncOwnedProcessRunner
from integrations.onec_extension import OneCExtensionAdapter, OneCExtensionSettings
from tests.realistic.luna_form_task import _candidate_requests
from tests.realistic.private_tasks import prepare_source
from tools.onec import OperationControls, OperationStatus
from tools.forms import form_source_path, object_source_path

POWERSHELL = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
ONEC = Path(r"C:\Program Files\1cv8\8.3.27.1644\bin\1cv8.exe")
EXTENSION_NAME = "OneCAILunaCanary"

def emit(kind, payload):
    print(kind + "=" + json.dumps(payload, ensure_ascii=True, sort_keys=True), flush=True)

def run_ps(script, args, cwd):
    completed = subprocess.run(
        [str(POWERSHELL), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(script), *args],
        cwd=str(cwd),
        capture_output=True,
        text=False,
        timeout=180,
        check=False,
    )
    emit("PS_RESULT", {
        "script": script.name,
        "returncode": completed.returncode,
        "stdout_b64": base64.b64encode(completed.stdout[-16384:]).decode("ascii"),
        "stderr_b64": base64.b64encode(completed.stderr[-16384:]).decode("ascii"),
    })
    if completed.returncode != 0:
        raise RuntimeError(script.name + " failed")

async def select_request(source_root, skills_root):
    source = prepare_source(source_root)
    scan = _candidate_requests(source)
    emit("SCAN", {
        "form_files": scan.form_files,
        "parent_objects": scan.parent_objects,
        "explicit_defaults": scan.explicit_defaults,
        "candidates": len(scan.candidates),
    })
    scratch = RUN / "candidate"
    scratch.mkdir()
    editor = PinnedFormEditor(scratch, skills_root, AsyncOwnedProcessRunner())
    attempted = 0
    for _, target_path, request in scan.candidates:
        attempted += 1
        form_rel = Path(form_source_path(request.target, request.form_name).value)
        object_rel = Path(object_source_path(request.target).value)
        source_form = source_root / form_rel
        source_object = source_root / object_rel
        dest_form = scratch / form_rel
        dest_object = scratch / object_rel
        dest_form.parent.mkdir(parents=True, exist_ok=True)
        dest_object.parent.mkdir(parents=True, exist_ok=True)
        original = source_form.read_bytes()
        dest_form.write_bytes(original)
        dest_object.write_bytes(source_object.read_bytes())
        controls = OperationControls(timeout_seconds=120.0)
        first = await editor.add_bound_input_field(request, controls)
        if first.status is not OperationStatus.SUCCEEDED:
            dest_form.write_bytes(original)
            continue
        augmented = dest_form.read_bytes()
        dest_form.write_bytes(original)
        second = await editor.add_bound_input_field(request, controls)
        if second.status is not OperationStatus.SUCCEEDED:
            dest_form.write_bytes(original)
            continue
        repeated = dest_form.read_bytes()
        dest_form.write_bytes(original)
        if repeated != augmented:
            continue
        emit("SELECTED", {
            "attempted": attempted,
            "target_path": target_path,
            "target_reference": request.target.reference,
            "form_name": request.form_name,
            "attribute_name": request.attribute_name,
            "control_name": request.control_name,
        })
        return request
    raise RuntimeError("Could not reproduce managed-form candidate selection")

async def main():
    if not POWERSHELL.is_file() or not ONEC.is_file():
        raise RuntimeError("Required Windows executables are unavailable")
    cache_source = CACHE / "source"
    cache_infobase = CACHE / "infobase"
    skills = materialize(RUN / "cc-1c-skills")
    request = await select_request(cache_source, skills)

    config_before = hashlib.sha256((cache_source / "Configuration.xml").read_bytes()).hexdigest()
    object_rel = Path(object_source_path(request.target).value)
    form_rel = Path(form_source_path(request.target, request.form_name).value)
    object_before = hashlib.sha256((cache_source / object_rel).read_bytes()).hexdigest()
    form_before = hashlib.sha256((cache_source / form_rel).read_bytes()).hexdigest()

    extension = RUN / "extension"
    init_script = skills / ".claude" / "skills" / "cfe-init" / "scripts" / "cfe-init.ps1"
    borrow_script = skills / ".claude" / "skills" / "cfe-borrow" / "scripts" / "cfe-borrow.ps1"
    run_ps(init_script, [
        "-Name", EXTENSION_NAME,
        "-ConfigPath", str(cache_source),
        "-OutputDir", str(extension),
        "-Purpose", "Patch",
        "-NoRole",
    ], init_script.parent)
    run_ps(borrow_script, [
        "-ExtensionPath", str(extension),
        "-ConfigPath", str(cache_source),
        "-Object", request.target.reference + ".Form." + request.form_name,
        "-BorrowMainAttribute", "Form",
    ], borrow_script.parent)

    if hashlib.sha256((cache_source / "Configuration.xml").read_bytes()).hexdigest() != config_before:
        raise RuntimeError("cfe tools changed cached Configuration.xml")
    if hashlib.sha256((cache_source / object_rel).read_bytes()).hexdigest() != object_before:
        raise RuntimeError("cfe tools changed cached object metadata")
    if hashlib.sha256((cache_source / form_rel).read_bytes()).hexdigest() != form_before:
        raise RuntimeError("cfe tools changed cached form source")

    test_infobase = RUN / "infobase"
    shutil.copytree(cache_infobase, test_infobase)
    adapter = OneCExtensionAdapter(
        OneCExtensionSettings(
            infobase_path=test_infobase,
            source_root=extension,
            extension_name=EXTENSION_NAME,
            evidence_root=DIAG,
            executable=ONEC,
            disposable_test_infobase=True,
        )
    )
    controls = OperationControls(timeout_seconds=180.0)
    loaded = await adapter.reload_source(controls)
    emit("LOAD", {
        "status": loaded.status.value,
        "failure": None if loaded.failure is None else loaded.failure.kind.value,
        "message": None if loaded.failure is None else loaded.failure.message,
    })
    if loaded.status is not OperationStatus.SUCCEEDED:
        results = [loaded]
    else:
        checked = await adapter.check_configuration(controls)
        emit("CHECK", {
            "status": checked.status.value,
            "failure": None if checked.failure is None else checked.failure.kind.value,
            "message": None if checked.failure is None else checked.failure.message,
        })
        results = [loaded, checked]

    for result in results:
        for ev in result.evidence:
            path = Path(ev.location)
            if path.is_file():
                raw = path.read_bytes()
                emit("EVIDENCE", {
                    "kind": ev.kind.value,
                    "name": path.name,
                    "bytes": len(raw),
                    "tail_b64": base64.b64encode(raw[-32768:]).decode("ascii"),
                })
    if loaded.status is not OperationStatus.SUCCEEDED:
        return 21
    if results[-1].status is not OperationStatus.SUCCEEDED:
        return 22
    return 0

raise SystemExit(asyncio.run(main()))
'@ | Set-Content -LiteralPath $pyPath -Encoding ASCII

  $env:ISSUE96_PRODUCT = $productRoot
  $env:ISSUE96_CACHE = $cacheRoot
  $env:ISSUE96_RUN = $runRoot
  $env:ISSUE96_DIAG = $diagRoot
  & python $pyPath
  $probeExit = $LASTEXITCODE
  if ($probeExit -ne 0 -and $probeExit -ne 22) {
    throw "Focused Issue 96 probe failed before reproducing CheckConfig. exit=$probeExit"
  }
  if ($probeExit -eq 22) {
    Write-Output "EXPECTED_REPRO=checkconfig-failed"
  } else {
    Write-Output "EXPECTED_REPRO=checkconfig-passed"
  }
}
finally {
  Remove-Item Env:ISSUE96_PRODUCT -ErrorAction SilentlyContinue
  Remove-Item Env:ISSUE96_CACHE -ErrorAction SilentlyContinue
  Remove-Item Env:ISSUE96_RUN -ErrorAction SilentlyContinue
  Remove-Item Env:ISSUE96_DIAG -ErrorAction SilentlyContinue
  if (Test-Path -LiteralPath $productRoot) {
    & git -C $env:GITHUB_WORKSPACE worktree remove --force $productRoot 2>$null
  }
  if (Test-Path -LiteralPath $runRoot) {
    Remove-Item -LiteralPath $runRoot -Recurse -Force -ErrorAction SilentlyContinue
  }
}
