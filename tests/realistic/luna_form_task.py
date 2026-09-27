from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Any, cast

from agent._planner_state import apply_plan
from agent.form_intent import semantic_form_reference
from agent.planner import (
    ExpectedMutationClass,
    Plan,
    PlanChangeClass,
    PlannedResource,
    PlannedResourceKind,
    PlanStep,
    PlanStepKind,
    VerificationStep,
)
from agent.state import AcceptanceCriterion, TaskState, TaskStatus, VerificationKind
from integrations.cc_1c_skills.forms import PinnedFormEditor
from integrations.cc_1c_skills.support_policy import SupportedMetadataPolicyRunner
from integrations.onec_cli import AsyncOwnedProcessRunner
from tools.forms import AddBoundInputFieldRequest
from tools.onec import CapabilityName, ConfigurationTarget, OperationControls, OperationStatus

from .private_tasks import PrivateSourceIndex, RealisticTaskPackError, prepare_source, snapshot_tree

FORM_CANARY_TASK_ID = "realistic-luna-form-canary"
FORM_CANARY_CONTROL = "LunaCanaryField"
FORM_CANARY_SECONDS = 1320.0
_MAX_FORM_BYTES = 512 * 1024
_FORM_PATH = re.compile(
    r"^(?P<directory>Catalogs|Documents)/(?P<object>[^/]+)/Forms/(?P<form>[^/]+)/Ext/Form\.xml$"
)
_OBJECT_TYPES = {"Catalogs": ("Catalog", "Description"), "Documents": ("Document", "Date")}


@dataclass(frozen=True, slots=True)
class _CandidateScan:
    candidates: tuple[tuple[int, str, AddBoundInputFieldRequest], ...]
    form_files: int
    parent_objects: int
    explicit_defaults: int


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1]


def _child(parent: ET.Element | None, name: str) -> ET.Element | None:
    if parent is None:
        return None
    return next((item for item in parent if _local(item.tag) == name), None)


def _child_text(parent: ET.Element | None, name: str) -> str | None:
    item = _child(parent, name)
    if item is None or item.text is None:
        return None
    text = item.text.strip()
    return text or None


def _object_element(data: bytes, object_type: str) -> ET.Element | None:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    if _local(root.tag) == object_type:
        return root
    return next((item for item in root if _local(item.tag) == object_type), None)


def _explicit_default_form(
    object_path: Path,
    *,
    object_type: str,
    object_name: str,
) -> str | None:
    try:
        target = _object_element(object_path.read_bytes(), object_type)
    except OSError:
        return None
    properties = _child(target, "Properties")
    value = _child_text(properties, "DefaultObjectForm")
    prefix = f"{object_type}.{object_name}.Form."
    if value is None or not value.startswith(prefix):
        return None
    form_name = value.removeprefix(prefix)
    if not form_name or "." in form_name or "/" in form_name or "\\" in form_name:
        return None
    return form_name


def _candidate_requests(source: PrivateSourceIndex) -> _CandidateScan:
    candidates: list[tuple[int, str, AddBoundInputFieldRequest]] = []
    default_forms: dict[tuple[str, str], str | None] = {}
    form_files = 0
    for entry in source.files:
        match = _FORM_PATH.fullmatch(entry.relative)
        if match is None or entry.size <= 0 or entry.size > _MAX_FORM_BYTES:
            continue
        form_files += 1
        directory = match.group("directory")
        object_type, attribute = _OBJECT_TYPES[directory]
        object_name = match.group("object")
        form_name = match.group("form")
        key = (directory, object_name)
        if key not in default_forms:
            default_forms[key] = _explicit_default_form(
                source.root / directory / f"{object_name}.xml",
                object_type=object_type,
                object_name=object_name,
            )
        if default_forms[key] != form_name:
            continue
        try:
            request = AddBoundInputFieldRequest(
                ConfigurationTarget(object_type, object_name),
                form_name,
                FORM_CANARY_CONTROL,
                attribute,
            )
        except ValueError:
            continue
        preference = 0 if object_type == "Catalog" else 1
        candidates.append((preference * _MAX_FORM_BYTES + entry.size, entry.relative, request))
    return _CandidateScan(
        tuple(sorted(candidates, key=lambda item: (item[0], item[1].casefold()))),
        form_files,
        len(default_forms),
        sum(value is not None for value in default_forms.values()),
    )


def _result_failure_class(result: Any) -> str:
    failure = getattr(result, "failure", None)
    kind = getattr(failure, "kind", None)
    value = getattr(kind, "value", None)
    if isinstance(value, str) and value:
        return value
    status = getattr(result, "status", None)
    status_value = getattr(status, "value", None)
    return status_value if isinstance(status_value, str) and status_value else "unknown"


def _bounded_log_text(value: Any, *, limit: int = 512) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit] if text else "none"


def _result_failure_detail(result: Any) -> str:
    failure = getattr(result, "failure", None)
    message = _bounded_log_text(getattr(failure, "message", None))
    diagnostics: list[str] = []
    for diagnostic in tuple(getattr(result, "diagnostics", ()))[:2]:
        code = _bounded_log_text(getattr(diagnostic, "code", None), limit=128)
        detail = _bounded_log_text(getattr(diagnostic, "message", None))
        diagnostics.append(f"{code}:{detail}")
    diagnostic_text = " | ".join(diagnostics) if diagnostics else "none"
    return f"failure={message} diagnostics={diagnostic_text}"


def _task_from_augmented_form(
    *,
    target_path: str,
    request: AddBoundInputFieldRequest,
    original: bytes,
    augmented: bytes,
) -> dict[str, Any]:
    try:
        before = augmented.decode("utf-8-sig")
        after = original.decode("utf-8-sig")
    except UnicodeError as exc:
        raise RealisticTaskPackError("managed-form canary source is not UTF-8") from exc
    before_bytes = before.encode("utf-8")
    after_bytes = after.encode("utf-8")
    if not before or not after or before == after:
        raise RealisticTaskPackError("managed-form canary augmentation did not change Form.xml")
    if (
        augmented.count(before_bytes) != 1
        or augmented.replace(before_bytes, after_bytes, 1) != original
    ):
        raise RealisticTaskPackError("managed-form canary cannot be seeded byte-exactly")
    reference = semantic_form_reference(request)
    return {
        "task_id": FORM_CANARY_TASK_ID,
        "family": "form",
        "request": (
            f"В управляемой форме `{request.form_name}` объекта "
            f"`{request.target.object_type}.{request.target.name}` отсутствует поле ввода "
            f"`{request.control_name}`, связанное с существующим реквизитом "
            f"`{request.attribute_name}`. Добавьте это поле семантическим редактором формы. "
            f"Точный целевой ресурс: `{reference}`. После изменения загрузите форму в TEST, "
            "выполните проверку конфигурации и подтвердите в 1С:Предприятии, что поле реально "
            "видимо и доступно для ввода. Не используйте generic write_text для Form.xml."
        ),
        "target_path": target_path,
        "allowed_paths": [target_path],
        "mutation": {"before": before, "after": after},
        "budget": {"max_attempts": 1, "max_seconds": FORM_CANARY_SECONDS},
        "form": {
            "object_type": request.target.object_type,
            "object_name": request.target.name,
            "form_name": request.form_name,
            "control_name": request.control_name,
            "attribute_name": request.attribute_name,
            "resource_reference": reference,
        },
    }


async def prepare_form_canary_task(
    source: PrivateSourceIndex,
    *,
    skills_root: Path,
    terra_tasks: tuple[dict[str, Any], ...],
    timeout_seconds: float,
) -> tuple[PrivateSourceIndex, dict[str, Any], tuple[str, ...], dict[str, str]]:
    editor = PinnedFormEditor(
        source.root,
        skills_root,
        SupportedMetadataPolicyRunner(
            AsyncOwnedProcessRunner(),
            source.root,
            allow_supported_direct_edit=lambda: True,
        ),
    )
    scan = _candidate_requests(source)
    print(
        "Luna managed-form candidate scan: "
        f"form_files={scan.form_files} parent_objects={scan.parent_objects} "
        f"explicit_defaults={scan.explicit_defaults} candidates={len(scan.candidates)}",
        flush=True,
    )
    if not scan.candidates:
        raise RealisticTaskPackError(
            "owner CF has no eligible explicit default managed-form candidate"
        )

    started = perf_counter()
    attempted = 0
    rejections: Counter[str] = Counter()
    reported_failures: set[str] = set()
    for _sort_key, target_path, request in scan.candidates:
        remaining = timeout_seconds - (perf_counter() - started)
        if remaining <= 0:
            rejections["budget-exhausted"] += len(scan.candidates) - attempted
            break
        attempted += 1
        controls = OperationControls(timeout_seconds=remaining)
        form_path = source.root / target_path
        try:
            original = form_path.read_bytes()
        except OSError:
            rejections["source-read"] += 1
            continue
        first = await editor.add_bound_input_field(request, controls)
        if first.status is not OperationStatus.SUCCEEDED:
            failure_class = _result_failure_class(first)
            rejections[f"first-edit:{failure_class}"] += 1
            failure_detail = _result_failure_detail(first)
            if failure_detail not in reported_failures and len(reported_failures) < 3:
                reported_failures.add(failure_detail)
                print(
                    "Luna managed-form candidate diagnostic: "
                    f"object={request.target.reference} form={request.form_name} "
                    f"kind={failure_class} {failure_detail}",
                    flush=True,
                )
            try:
                form_path.write_bytes(original)
            except OSError:
                pass
            continue
        try:
            augmented = form_path.read_bytes()
            form_path.write_bytes(original)
        except OSError as exc:
            raise RealisticTaskPackError("cannot restore managed-form canary candidate") from exc

        remaining = timeout_seconds - (perf_counter() - started)
        if remaining <= 0:
            form_path.write_bytes(original)
            rejections["budget-exhausted"] += len(scan.candidates) - attempted + 1
            break
        second = await editor.add_bound_input_field(
            request,
            OperationControls(timeout_seconds=remaining),
        )
        if second.status is not OperationStatus.SUCCEEDED:
            rejections[f"repeat-edit:{_result_failure_class(second)}"] += 1
            form_path.write_bytes(original)
            continue
        repeated = form_path.read_bytes()
        if repeated != augmented:
            rejections["non-deterministic-edit"] += 1
            form_path.write_bytes(original)
            continue

        task = _task_from_augmented_form(
            target_path=target_path,
            request=request,
            original=original,
            augmented=augmented,
        )
        refreshed = prepare_source(source.root)
        content_paths = tuple(
            dict.fromkeys((*tuple(str(item["target_path"]) for item in terra_tasks), target_path))
        )
        pristine = snapshot_tree(refreshed, content_paths=content_paths)
        print(
            "Luna managed-form task: "
            f"object={request.target.reference} form={request.form_name} "
            f"control={request.control_name} attribute={request.attribute_name} "
            f"target={target_path}",
            flush=True,
        )
        return refreshed, task, content_paths, pristine

    classes = ",".join(f"{name}={rejections[name]}" for name in sorted(rejections)) or "none"
    print(
        "Luna managed-form candidate rejection: "
        f"attempted={attempted} candidates={len(scan.candidates)} classes={classes}",
        flush=True,
    )
    raise RealisticTaskPackError(
        "owner CF explicit default managed forms did not yield a deterministic semantic edit"
    )


def form_request_from_task(task: Mapping[str, Any]) -> AddBoundInputFieldRequest:
    if task.get("task_id") != FORM_CANARY_TASK_ID or task.get("family") != "form":
        raise ValueError("managed-form canary task identity is invalid")
    raw = task.get("form")
    if not isinstance(raw, Mapping):
        raise TypeError("managed-form canary task metadata is invalid")
    values: dict[str, str] = {}
    for name in ("object_type", "object_name", "form_name", "control_name", "attribute_name"):
        value = raw.get(name)
        if not isinstance(value, str) or not value:
            raise ValueError(f"managed-form canary {name} is invalid")
        values[name] = value
    request = AddBoundInputFieldRequest(
        ConfigurationTarget(values["object_type"], values["object_name"]),
        values["form_name"],
        values["control_name"],
        values["attribute_name"],
    )
    if raw.get("resource_reference") != semantic_form_reference(request):
        raise ValueError("managed-form canary resource reference is invalid")
    return request


def build_form_plan(task: Mapping[str, Any], *, now: str) -> tuple[TaskState, Plan]:
    request = form_request_from_task(task)
    reference = semantic_form_reference(request)
    goal = cast(str, task["request"])
    designer = AcceptanceCriterion(
        "designer-clean",
        1,
        "Managed-form source passes full Designer validation.",
        VerificationKind.DESIGNER,
    )
    enterprise = AcceptanceCriterion(
        "field-usable",
        1,
        "Requested managed-form field is visible and usable in 1C:Enterprise.",
        VerificationKind.ENTERPRISE,
    )
    plan = Plan(
        plan_id="plan-luna-managed-form-canary",
        revision=1,
        task_id=FORM_CANARY_TASK_ID,
        task_goal=goal,
        rationale="Use the exact default managed form and the production semantic form editor.",
        change_class=PlanChangeClass.FORM,
        expected_mutation=ExpectedMutationClass.CONFIGURATION_CHANGE,
        resources=(
            PlannedResource(
                "form",
                PlannedResourceKind.CONFIGURATION_TARGET,
                reference,
                True,
                "Exact default managed form selected by deterministic pre-model preparation.",
                ("form-evidence",),
            ),
        ),
        implementation_steps=(
            PlanStep(
                "author",
                PlanStepKind.IMPLEMENTATION,
                "Dump and semantically author the exact managed form.",
                ("form",),
                (CapabilityName.DUMP_OBJECTS,),
                (),
                True,
            ),
            PlanStep(
                "load",
                PlanStepKind.IMPLEMENTATION,
                "Load only the parent metadata object containing the changed form.",
                ("form",),
                (CapabilityName.LOAD_CHANGES,),
                ("author",),
                True,
            ),
        ),
        required_capabilities=(
            CapabilityName.DUMP_OBJECTS,
            CapabilityName.LOAD_CHANGES,
            CapabilityName.CHECK_CONFIGURATION,
            CapabilityName.RUN_TEST,
        ),
        preconditions=(),
        risks=(),
        unknowns=(),
        verification_steps=(
            VerificationStep(
                "designer",
                VerificationKind.DESIGNER,
                "Run full Designer validation.",
                ("form",),
                ("designer-clean",),
                CapabilityName.CHECK_CONFIGURATION,
            ),
            VerificationStep(
                "enterprise",
                VerificationKind.ENTERPRISE,
                "Open the target object form and verify the exact field is usable.",
                ("form",),
                ("field-usable",),
                CapabilityName.RUN_TEST,
            ),
        ),
        acceptance_criteria=(designer, enterprise),
        provenance_ids=("form-evidence",),
    )
    state = TaskState.create(task_id=plan.task_id, goal=goal, created_at=now).transition(
        TaskStatus.PLANNING,
        updated_at=now,
    )
    return apply_plan(state, plan, now=now), plan


__all__ = [
    "FORM_CANARY_CONTROL",
    "FORM_CANARY_SECONDS",
    "FORM_CANARY_TASK_ID",
    "build_form_plan",
    "form_request_from_task",
    "prepare_form_canary_task",
]
