from __future__ import annotations

import re
from dataclasses import dataclass

_MEMBER_CALL = re.compile(
    r"(?<!\\w)([^\\W\\d]\\w*)\\s*\\.\\s*([^\\W\\d]\\w*)\\s*\\(",
    re.UNICODE,
)
_DEFINITION = re.compile(
    r"^\\s*(?:Процедура|Функция|Procedure|Function)\\s+([^\\W\\d]\\w*)\\b",
    re.IGNORECASE | re.UNICODE,
)
_RESERVED_REFERENCE_PREFIXES = frozenset(
    value.casefold()
    for value in (
        "ЭтотОбъект",
        "Объект",
        "Элементы",
        "Параметры",
        "Форма",
        "ThisObject",
        "Object",
        "Items",
        "Parameters",
        "Form",
    )
)


@dataclass(frozen=True, slots=True)
class DependencyReference:
    receiver: str
    member: str


def dependency_references(content: str) -> tuple[DependencyReference, ...]:
    code = _strip_bsl_non_code(content)
    found: dict[tuple[str, str], DependencyReference] = {}
    for match in _MEMBER_CALL.finditer(code):
        receiver = match.group(1)
        member = match.group(2)
        if receiver.casefold() in _RESERVED_REFERENCE_PREFIXES:
            continue
        key = (receiver.casefold(), member.casefold())
        found.setdefault(key, DependencyReference(receiver, member))
    return tuple(found[key] for key in sorted(found))


def dependency_identifiers(content: str) -> tuple[str, ...]:
    values: dict[str, str] = {}
    for reference in dependency_references(content):
        values.setdefault(reference.receiver.casefold(), reference.receiver)
    return tuple(values[key] for key in sorted(values))


def member_definition_lines(content: str, members: set[str]) -> set[int]:
    requested = {member.casefold() for member in members}
    if not requested:
        return set()
    code = _strip_bsl_non_code(content)
    lines: set[int] = set()
    for line_number, line in enumerate(code.splitlines(), 1):
        match = _DEFINITION.match(line)
        if match is not None and match.group(1).casefold() in requested:
            lines.add(line_number)
    return lines


def _strip_bsl_non_code(content: str) -> str:
    output: list[str] = []
    index = 0
    in_string = False
    while index < len(content):
        char = content[index]
        if in_string:
            if char == '"':
                if index + 1 < len(content) and content[index + 1] == '"':
                    output.extend((" ", " "))
                    index += 2
                    continue
                in_string = False
                output.append(" ")
            else:
                output.append("\\n" if char == "\\n" else " ")
            index += 1
            continue

        if char == '"':
            in_string = True
            output.append(" ")
            index += 1
            continue
        if char == "/" and index + 1 < len(content) and content[index + 1] == "/":
            output.extend((" ", " "))
            index += 2
            while index < len(content) and content[index] != "\\n":
                output.append(" ")
                index += 1
            continue
        output.append(char)
        index += 1
    return "".join(output)
