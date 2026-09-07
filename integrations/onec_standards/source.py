from __future__ import annotations

import re
from urllib.parse import SplitResult, urlsplit, urlunsplit

_ROOT = "https://its.1c.ru/db/v8std"
_HOST = "its.1c.ru"
_MAX_LOCATOR_CHARS = 2048
_UNSAFE_ESCAPED_PATH = re.compile(r"%(?:2e|2f|5c|25)", re.IGNORECASE)
_ALLOWED_PATHS = (
    "/db/v8std",
    "/db/v8std/",
    "/db/v8std/browse/",
    "/db/v8std/content/",
    "/db/content/v8std/src/",
)


def standards_root() -> str:
    return _ROOT


def locator_allowed(locator: str) -> bool:
    parsed = _parse_locator(locator)
    if parsed is None:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme != "https"
        or (parsed.hostname or "").casefold() != _HOST
        or port not in (None, 443)
        or parsed.query
    ):
        return False
    path = parsed.path
    if path in {"/db/v8std", "/db/v8std/"}:
        return True
    return any(path.startswith(prefix) for prefix in _ALLOWED_PATHS[2:])


def fetch_identity(locator: str) -> str | None:
    parsed = _parse_locator(locator)
    if parsed is None or not locator_allowed(locator):
        return None
    return urlunsplit(("https", _HOST, parsed.path, "", ""))


def public_locator(locator: str) -> str | None:
    parsed = _parse_locator(locator)
    if parsed is None:
        return None
    host = (parsed.hostname or "").casefold()
    if host != _HOST or parsed.scheme != "https":
        return None
    public = urlunsplit(("https", host, parsed.path, "", ""))
    return public if locator_allowed(public) else None


def authentication_required_locator(locator: str) -> bool:
    parsed = _parse_locator(locator, require_canonical_path=False)
    if parsed is None:
        return False
    host = (parsed.hostname or "").casefold()
    path = parsed.path.casefold()
    if host in {"login.1c.ru", "login.1c.com", "auth.1c.ru", "auth.1c.com"}:
        return True
    return (host == "1c.ru" or host.endswith(".1c.ru")) and any(
        marker in path for marker in ("/login", "/auth", "/personal")
    )


def _parse_locator(
    locator: str,
    *,
    require_canonical_path: bool = True,
) -> SplitResult | None:
    if not locator or len(locator) > _MAX_LOCATOR_CHARS:
        return None
    try:
        parsed = urlsplit(locator)
        _ = parsed.port
    except ValueError:
        return None
    if not parsed.hostname or parsed.username or parsed.password:
        return None
    if require_canonical_path and not _canonical_path(parsed.path):
        return None
    return parsed


def _canonical_path(path: str) -> bool:
    if not path.startswith("/") or "\\" in path or _UNSAFE_ESCAPED_PATH.search(path):
        return False
    segments = path.split("/")[1:]
    if any(segment in {".", ".."} for segment in segments):
        return False
    return not any(not segment for segment in segments[:-1])


__all__ = [
    "authentication_required_locator",
    "fetch_identity",
    "locator_allowed",
    "public_locator",
    "standards_root",
]
