from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from agent.report import FinalReport, persist_final_report
from agent.resource_limits import (
    ResourceLimitMode,
    is_soft_resource_limit_reason,
    resource_limit_mode,
)
from agent.runtime import RuntimeRunResult
from agent.runtime_store import RuntimeStoreError
from agent.state import TaskStatus
from integrations.local_runtime import (
    LocalRuntimeError,
    LocalSessionFinalization,
    create_new_local_session,
    resume_local_session,
)
from integrations.local_runtime_config import (
    LocalRuntimeConfig,
    LocalRuntimeConfigError,
    load_local_runtime_config,
)
from integrations.onec_standards import (
    OneCOfficialStandardsProvider,
    SQLiteStandardsCache,
)

EXIT_SUCCESS = 0
EXIT_TASK_FAILED = 2
EXIT_BLOCKED = 3
EXIT_CANCELLED = 4
EXIT_CONFIGURATION = 5
EXIT_RUNTIME = 6


class _Session(Protocol):
    task_id: str

    async def run(self, *, now: Callable[[], str]) -> RuntimeRunResult: ...

    def finalize(self, result: RuntimeRunResult) -> LocalSessionFinalization: ...

    def cleanup_terminal(self, result: RuntimeRunResult) -> None: ...

    async def close(self) -> None: ...


ConfigLoader = Callable[[Path], LocalRuntimeConfig]
NewSessionFactory = Callable[..., _Session]
ResumeSessionFactory = Callable[..., _Session]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run one durable local 1C AI development task.")
    parser.add_argument("task", nargs="?", help="Natural-language task to execute")
    parser.add_argument(
        "--resume",
        metavar="TASK_ID_OR_PATH",
        help="Resume one existing durable task by ID or task directory",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("ONEC_AGENT_CONFIG", "runtime.local.json")),
        help="Safe local runtime JSON config (secrets stay in environment variables)",
    )
    parser.add_argument("--workspace-root", type=Path, help="Override mutable 1C source workspace")
    parser.add_argument("--task-root", type=Path, help="Override durable task storage root")
    parser.add_argument("--provider", help="Model provider (currently: openai)")
    parser.add_argument("--model", help="Model name passed to the configured provider adapter")
    parser.add_argument(
        "--api-key-env",
        help="Environment variable name containing provider API key",
    )
    parser.add_argument("--reasoning-effort", help="Provider reasoning effort, never a secret")
    parser.add_argument("--max-attempts", type=int, help="Maximum durable repair attempts")
    parser.add_argument("--model-timeout", type=float, help="Per-model-call timeout in seconds")
    parser.add_argument(
        "--operation-timeout",
        type=float,
        help="Per-tool-operation timeout in seconds",
    )
    parser.add_argument("--max-cycles", type=int, help="Maximum runtime discovery/repair cycles")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Write only the machine-readable final report to stdout",
    )
    return parser


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


async def run_cli_async(
    argv: Sequence[str],
    *,
    config_loader: ConfigLoader = load_local_runtime_config,
    new_factory: NewSessionFactory = create_new_local_session,
    resume_factory: ResumeSessionFactory = resume_local_session,
) -> int:
    try:
        args = _parser().parse_args(list(argv))
    except SystemExit as exc:
        return EXIT_SUCCESS if exc.code == 0 else EXIT_CONFIGURATION

    task_value = args.task.strip() if isinstance(args.task, str) else None
    resume_value = args.resume.strip() if isinstance(args.resume, str) else None
    if (task_value is None) == (resume_value is None):
        print("exactly one task or --resume target is required", file=sys.stderr)
        return EXIT_CONFIGURATION
    if task_value == "" or resume_value == "":
        print("task and --resume targets must not be blank", file=sys.stderr)
        return EXIT_CONFIGURATION
    args.task = task_value
    args.resume = resume_value

    try:
        config = config_loader(args.config)
        config = config.with_overrides(
            workspace_root=args.workspace_root,
            task_root=args.task_root,
            provider=args.provider,
            model=args.model,
            api_key_env=args.api_key_env,
            reasoning_effort=args.reasoning_effort,
            max_attempts=args.max_attempts,
            model_timeout_seconds=args.model_timeout,
            operation_timeout_seconds=args.operation_timeout,
            max_cycles=args.max_cycles,
        )
    except (LocalRuntimeConfigError, OSError, ValueError) as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIGURATION

    standards_provider = OneCOfficialStandardsProvider(
        SQLiteStandardsCache(config.task_root / "knowledge" / "v8std.sqlite")
    )

    session: _Session | None = None
    try:
        if args.resume:
            try:
                task_dir = _resume_path(config, args.resume)
                session = resume_factory(
                    config,
                    task_dir,
                    standards_provider=standards_provider,
                )
            except RuntimeStoreError:
                print(
                    "resume error: durable runtime state is unavailable or invalid", file=sys.stderr
                )
                return EXIT_RUNTIME
            except (LocalRuntimeError, LocalRuntimeConfigError, OSError, ValueError) as exc:
                print(f"resume error: {exc}", file=sys.stderr)
                return EXIT_RUNTIME
            print(f"task={session.task_id} phase=resuming", file=sys.stderr)
        else:
            assert isinstance(args.task, str)
            task_id = uuid4().hex
            try:
                session = new_factory(
                    config,
                    task_id=task_id,
                    goal=args.task,
                    now=_utc_now(),
                    standards_provider=standards_provider,
                )
            except RuntimeStoreError:
                print(
                    "runtime initialization error: durable state could not be initialized",
                    file=sys.stderr,
                )
                return EXIT_RUNTIME
            except (LocalRuntimeError, LocalRuntimeConfigError, OSError, ValueError) as exc:
                print(f"runtime initialization error: {exc}", file=sys.stderr)
                return EXIT_RUNTIME
            print(f"task={session.task_id} phase=created", file=sys.stderr)

        print(f"task={session.task_id} phase=running", file=sys.stderr)
        try:
            with resource_limit_mode(ResourceLimitMode.GRACEFUL):
                result = await session.run(now=_utc_now)
            result = _normalize_graceful_limit_result(result)
        except RuntimeStoreError:
            print("runtime error: durable runtime state is unavailable or invalid", file=sys.stderr)
            return EXIT_RUNTIME
        except Exception as exc:  # noqa: BLE001
            print(f"runtime error: {type(exc).__name__}", file=sys.stderr)
            return EXIT_RUNTIME
        print(
            f"task={session.task_id} phase=finished status={result.state.status.value}",
            file=sys.stderr,
        )
        try:
            finalized = session.finalize(result)
        except Exception as exc:  # noqa: BLE001
            print(f"final-report error: {type(exc).__name__}", file=sys.stderr)
            try:
                session.cleanup_terminal(result)
            except Exception as cleanup_exc:  # noqa: BLE001
                print(
                    f"owned-resource cleanup error: {type(cleanup_exc).__name__}",
                    file=sys.stderr,
                )
            return EXIT_RUNTIME

        cleanup_failed = False
        try:
            session.cleanup_terminal(result)
        except Exception as exc:  # noqa: BLE001
            cleanup_failed = True
            print(f"owned-resource cleanup error: {type(exc).__name__}", file=sys.stderr)

        close_failed = False
        try:
            await session.close()
        except Exception as exc:  # noqa: BLE001
            close_failed = True
            print(f"owned-resource close error: {type(exc).__name__}", file=sys.stderr)
        session = None

        if cleanup_failed or close_failed:
            _degrade_finalization_after_boundary_failure(
                finalized,
                cleanup_failed=cleanup_failed,
                close_failed=close_failed,
            )
        _emit_report(finalized.report, finalized.path, machine=args.json)
        if cleanup_failed or close_failed:
            return EXIT_RUNTIME
        return _exit_code(result)
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception as exc:  # noqa: BLE001
                print(f"owned-resource close error: {type(exc).__name__}", file=sys.stderr)


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    config_loader: ConfigLoader = load_local_runtime_config,
    new_factory: NewSessionFactory = create_new_local_session,
    resume_factory: ResumeSessionFactory = resume_local_session,
) -> int:
    try:
        return asyncio.run(
            run_cli_async(
                sys.argv[1:] if argv is None else argv,
                config_loader=config_loader,
                new_factory=new_factory,
                resume_factory=resume_factory,
            )
        )
    except KeyboardInterrupt:
        print("cancelled by operator", file=sys.stderr)
        return EXIT_CANCELLED


def _resume_path(config: LocalRuntimeConfig, value: str) -> Path:
    candidate = Path(value)
    if candidate.exists():
        return candidate
    return config.task_paths(value).task_dir


def _normalize_graceful_limit_result(result: RuntimeRunResult) -> RuntimeRunResult:
    if result.runtime_blocked and is_soft_resource_limit_reason(result.reason):
        return replace(result, runtime_blocked=False)
    return result


def _degrade_finalization_after_boundary_failure(
    finalized: LocalSessionFinalization,
    *,
    cleanup_failed: bool,
    close_failed: bool,
) -> None:
    reasons: list[str] = []
    if cleanup_failed:
        reasons.append("owned terminal cleanup failed")
    if close_failed:
        reasons.append("owned resource close failed")
    report = finalized.report
    report.payload["verified"] = False
    report.payload["runtime_blocked"] = True
    report.payload["runtime_reason"] = "; ".join(reasons)
    report.payload["manual_action"] = (
        "Inspect owned-resource cleanup/close state before treating this task as successful."
    )
    if finalized.path.exists():
        try:
            persist_final_report(finalized.path.parent, report)
        except Exception as exc:  # noqa: BLE001
            print(
                f"final-report runtime-failure update error: {type(exc).__name__}",
                file=sys.stderr,
            )


def _emit_report(report: FinalReport, path: Path, *, machine: bool) -> None:
    if machine:
        print(report.to_json())
    else:
        print(report.render_text())
        print(f"Report: {path}")


def _exit_code(result: RuntimeRunResult) -> int:
    if result.ambiguous_mutation or result.runtime_blocked:
        return EXIT_RUNTIME
    status = result.state.status
    if status is TaskStatus.COMPLETED:
        return EXIT_SUCCESS
    if status is TaskStatus.FAILED:
        return EXIT_TASK_FAILED
    if status is TaskStatus.CANCELLED:
        return EXIT_CANCELLED
    if status in {TaskStatus.BLOCKED, TaskStatus.NEEDS_HUMAN, TaskStatus.UNSUPPORTED}:
        return EXIT_BLOCKED
    if is_soft_resource_limit_reason(result.reason):
        return EXIT_BLOCKED
    return EXIT_RUNTIME


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
