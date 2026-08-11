from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class CheckResult:
    ok: bool
    output: str = ""


@dataclass(frozen=True, slots=True)
class TestResult:
    name: str
    passed: bool
    output: str = ""


class OneCTools(Protocol):
    """Capabilities the agent needs without coupling to a concrete 1C integration."""

    def search_code(self, query: str) -> list[str]: ...

    def read_text(self, path: str) -> str: ...

    def write_text(self, path: str, content: str) -> None: ...

    def dump_objects(self, objects: list[str]) -> CheckResult: ...

    def load_changes(self, paths: list[str]) -> CheckResult: ...

    def check_configuration(self) -> CheckResult: ...

    def update_database(self) -> CheckResult: ...

    def run_test(self, test_name: str) -> TestResult: ...

    def diff(self) -> str: ...

    def rollback(self) -> CheckResult: ...
