from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from tools.onec_docs import DocumentationSource, normalize_platform_version

_VERSION_TEXT = re.compile(r"(?:1C:Enterprise|1С:Предприятие)\s*8\.3\.(\d+)", re.IGNORECASE)
_UNSAFE_ESCAPED_PATH = re.compile(r"%(?:2e|2f|5c|25)", re.IGNORECASE)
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
    for source in sources:
        if source is DocumentationSource.ITS:
            base = f"https://its.1c.ru/db/{family}"
            specs.append(
                SourceSpec(
                    DocumentationSource.ITS,
                    "its.1c.ru",
                    version,
                    tuple(f"{base}/browse/13/-1/{index}" for index in range(1, 5)),
                )
            )
        elif source is DocumentationSource.ONEC_DN and version == "8.3.27":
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
    parsed = _parse_locator(locator)
    if parsed is None:
        return False
    scheme, host, port, path = parsed
    if scheme != "https" or host != spec.host or port not in (None, 443):
        return False
    if not _canonical_path(path):
        return False
    if spec.source is DocumentationSource.ITS:
        family = "v" + "".join(spec.version.split(".")) + "doc"
        return path == f"/db/{family}" or path.startswith(f"/db/{family}/")
    if spec.source is DocumentationSource.ONEC_DN:
        return path == "/library/1c_enterprise_documentation/" or (
            path.startswith("/library/") and "8_3_27" in path
        )
    return False


def authentication_required_locator(locator: str) -> bool:
    parsed = _parse_locator(locator, require_canonical_path=False)
    if parsed is None:
        return False
    _, host, _, path = parsed
    host = host.casefold()
    path = path.casefold()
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
    parsed = _parse_locator(locator)
    if parsed is None:
        return None
    path = parsed[3]
    match = re.search(r"/db/v(\d)(\d)(\d+)doc(?:/|$)", path)
    if match:
        return f"{match.group(1)}.{match.group(2)}.{int(match.group(3))}"
    underscore = re.search(r"8_3_(\d+)", path)
    if underscore:
        return f"8.3.{int(underscore.group(1))}"
    text = body.decode("utf-8", errors="replace")[:128_000]
    versions = {f"8.3.{int(patch)}" for patch in _VERSION_TEXT.findall(text)}
    if len(versions) == 1:
        return next(iter(versions))
    return None


def _parse_locator(
    locator: str,
    *,
    require_canonical_path: bool = True,
) -> tuple[str, str, int | None, str] | None:
    if not locator or len(locator) > _MAX_LOCATOR_CHARS:
        return None
    try:
        parsed = urlsplit(locator)
        port = parsed.port
    except ValueError:
        return None
    if not parsed.hostname or parsed.username or parsed.password:
        return None
    if require_canonical_path and not _canonical_path(parsed.path):
        return None
    return parsed.scheme, parsed.hostname.casefold(), port, parsed.path


def _canonical_path(path: str) -> bool:
    if not path.startswith("/") or "\\" in path or _UNSAFE_ESCAPED_PATH.search(path):
        return False
    segments = path.split("/")[1:]
    if any(segment in {".", ".."} for segment in segments):
        return False
    if any(not segment for segment in segments[:-1]):
        return False
    return True


__all__ = [
    "SourceSpec",
    "authentication_required_locator",
    "locator_allowed",
    "resolved_version",
    "source_specs",
    "spec_for_locator",
]
