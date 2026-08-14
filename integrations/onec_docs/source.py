from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from tools.onec_docs import DocumentationSource, normalize_platform_version

_VERSION_TEXT = re.compile(r"(?:1C:Enterprise|1С:Предприятие)\s*8\.3\.(\d+)", re.IGNORECASE)
_MAX_LOCATOR_CHARS = 2048


@dataclass(frozen=True, slots=True)
class SourceSpec:
    source: DocumentationSource
    host: str
    version: str
    roots: tuple[str, ...]


def source_specs(version: str, sources: tuple[DocumentationSource, ...]) -> tuple[SourceSpec, ...]:
    version = normalize_platform_version(version)
    major, minor, patch = version.split(".")
    family = f"v{major}{minor}{patch}doc"
    specs: list[SourceSpec] = []
    if DocumentationSource.ITS in sources:
        base = f"https://its.1c.ru/db/{family}"
        specs.append(
            SourceSpec(
                DocumentationSource.ITS,
                "its.1c.ru",
                version,
                tuple(f"{base}/browse/13/-1/{index}" for index in range(1, 5)),
            )
        )
    if DocumentationSource.ONEC_DN in sources and version == "8.3.27":
        specs.append(
            SourceSpec(
                DocumentationSource.ONEC_DN,
                "1c-dn.com",
                version,
                ("https://1c-dn.com/library/1c_enterprise_documentation/",),
            )
        )
    return tuple(specs)


def spec_for_locator(
    locator: str,
    version: str,
    sources: tuple[DocumentationSource, ...],
) -> SourceSpec | None:
    for spec in source_specs(version, sources):
        if locator_allowed(locator, spec):
            return spec
    return None


def locator_allowed(locator: str, spec: SourceSpec) -> bool:
    if len(locator) > _MAX_LOCATOR_CHARS:
        return False
    parsed = urlparse(locator)
    try:
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or parsed.hostname != spec.host
        or port not in (None, 443)
        or parsed.username
        or parsed.password
    ):
        return False
    if spec.source is DocumentationSource.ITS:
        family = "v" + "".join(spec.version.split(".")) + "doc"
        return parsed.path == f"/db/{family}" or parsed.path.startswith(f"/db/{family}/")
    if spec.source is DocumentationSource.ONEC_DN:
        return parsed.path == "/library/1c_enterprise_documentation/" or (
            parsed.path.startswith("/library/") and "8_3_27" in parsed.path
        )
    return False


def authentication_required_locator(locator: str) -> bool:
    parsed = urlparse(locator)
    host = (parsed.hostname or "").casefold()
    path = parsed.path.casefold()
    if host in {
        "login.1c.ru",
        "login.1c.com",
        "auth.1c.ru",
        "auth.1c.com",
        "login.1c-dn.com",
        "auth.1c-dn.com",
    }:
        return True
    official_account_host = host == "1c-dn.com" or host.endswith((".1c.ru", ".1c-dn.com"))
    return official_account_host and any(
        marker in path for marker in ("/login", "/auth", "/personal")
    )


def resolved_version(locator: str, body: bytes) -> str | None:
    path = urlparse(locator).path
    match = re.search(r"/db/v(\d)(\d)(\d+)doc(?:/|$)", path)
    if match:
        return f"{match.group(1)}.{match.group(2)}.{int(match.group(3))}"
    underscore = re.search(r"8_3_(\d+)", path)
    if underscore:
        return f"8.3.{int(underscore.group(1))}"
    text = body.decode("utf-8", errors="replace")[:128_000]
    identity = _VERSION_TEXT.search(text)
    if identity:
        return f"8.3.{int(identity.group(1))}"
    return None


__all__ = [
    "SourceSpec",
    "authentication_required_locator",
    "locator_allowed",
    "resolved_version",
    "source_specs",
    "spec_for_locator",
]
