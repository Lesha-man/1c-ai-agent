from __future__ import annotations

import html
import re
from dataclasses import dataclass
from html.parser import HTMLParser

from .cache import StandardSectionInput

_SPACE = re.compile(r"[ \t\f\v]+")
_BLANKS = re.compile(r"\n\s*\n+")
_STANDARD_ID = re.compile(r"#?std(\d{1,10})\b", re.IGNORECASE)
_APPLICABILITY = re.compile(r"Область\s+применения\s*:\s*([^\n]+)", re.IGNORECASE)
_IGNORED_TAGS = frozenset(
    {
        "aside",
        "button",
        "footer",
        "header",
        "iframe",
        "nav",
        "noscript",
        "script",
        "style",
        "svg",
        "template",
    }
)
_AUTH_TEXT = ("login", "sign in", "log in", "авторизац", "вход в систему")
_ERROR_TITLES = frozenset(
    {
        "bad gateway",
        "error",
        "internal server error",
        "not found",
        "service unavailable",
        "ошибка",
        "страница не найдена",
    }
)


@dataclass(frozen=True, slots=True)
class ParsedStandardsPage:
    title: str
    standard_id: str | None
    applicability: str
    sections: tuple[StandardSectionInput, ...]
    links: tuple[tuple[str, str], ...]
    authentication_form: bool = False
    authentication_text: bool = False
    error_page: bool = False


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.title_parts: list[str] = []
        self.h1_values: list[str] = []
        self.body_parts: list[str] = []
        self.section_parts: list[tuple[str, list[str]]] = [("Основные положения", [])]
        self.identity_candidates: list[str] = []
        self.authentication_form = False
        self._ignored = 0
        self._document_title = False
        self._heading_level: int | None = None
        self._heading_parts: list[str] = []
        self._href: str | None = None
        self._anchor_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.casefold()
        attributes = {key.casefold(): (value or "") for key, value in attrs}
        for name in ("id", "name"):
            value = attributes.get(name, "")
            if value:
                self.identity_candidates.append(value)
        if tag == "form":
            action = attributes.get("action", "").casefold()
            if any(marker in action for marker in ("/login", "/auth", "signin", "logon")):
                self.authentication_form = True
        elif tag == "input" and attributes.get("type", "").casefold() == "password":
            self.authentication_form = True

        if self._ignored:
            if tag in _IGNORED_TAGS:
                self._ignored += 1
            return
        if tag in _IGNORED_TAGS:
            self._ignored = 1
            return
        if tag == "title":
            self._document_title = True
        elif tag in {"h1", "h2", "h3", "h4"}:
            self._heading_level = int(tag[1])
            self._heading_parts = []
        elif tag == "a":
            self._href = attributes.get("href") or None
            self._anchor_parts = []
        elif tag == "br":
            self._append_text("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.casefold()
        if self._ignored:
            if tag in _IGNORED_TAGS:
                self._ignored = max(0, self._ignored - 1)
            return
        if tag == "title":
            self._document_title = False
        elif tag in {"h1", "h2", "h3", "h4"} and self._heading_level is not None:
            heading = _clean_inline(" ".join(self._heading_parts))
            if heading:
                if self._heading_level == 1:
                    self.h1_values.append(heading)
                else:
                    self.section_parts.append((heading, []))
                self.body_parts.extend(("\n", heading, "\n"))
            self._heading_level = None
            self._heading_parts = []
        elif tag == "a":
            if self._href:
                label = _clean_inline(" ".join(self._anchor_parts))
                self.links.append((self._href, label))
            self._href = None
            self._anchor_parts = []
        elif tag in {"p", "div", "li", "tr", "pre", "blockquote"}:
            self._append_text("\n")

    def handle_data(self, data: str) -> None:
        if self._ignored:
            return
        if self._document_title:
            self.title_parts.append(data)
            return
        if self._href is not None:
            self._anchor_parts.append(data)
        if self._heading_level is not None:
            self._heading_parts.append(data)
            return
        self._append_text(data)

    def _append_text(self, value: str) -> None:
        self.body_parts.append(value)
        self.section_parts[-1][1].append(value)


def parse_standards_page(body: bytes) -> ParsedStandardsPage:
    parser = _Parser()
    parser.feed(body.decode("utf-8", errors="replace"))
    body_text = _clean_block("".join(parser.body_parts))
    title = _select_title(parser.h1_values, parser.title_parts)
    standard_id = _find_standard_id((*parser.identity_candidates, body_text))
    applicability_match = _APPLICABILITY.search(body_text)
    applicability = _clean_inline(applicability_match.group(1)) if applicability_match else ""

    sections: list[StandardSectionInput] = []
    for heading, parts in parser.section_parts:
        text = _clean_block("".join(parts))
        text = _remove_redundant_prefixes(text, title, standard_id, applicability)
        if text:
            sections.append(StandardSectionInput(_clean_inline(heading), text))
    if not sections and body_text:
        text = _remove_redundant_prefixes(body_text, title, standard_id, applicability)
        if text:
            sections.append(StandardSectionInput("Основные положения", text))

    body_casefold = body_text.casefold()
    authentication_text = (
        standard_id is None
        and len(body_text) <= 4096
        and any(body_casefold.startswith(marker) for marker in _AUTH_TEXT)
    )
    error_page = standard_id is None and title.casefold() in _ERROR_TITLES
    return ParsedStandardsPage(
        title=title,
        standard_id=standard_id,
        applicability=applicability,
        sections=tuple(sections),
        links=tuple(parser.links),
        authentication_form=parser.authentication_form,
        authentication_text=authentication_text,
        error_page=error_page,
    )


def looks_like_authentication_page(page: ParsedStandardsPage) -> bool:
    if page.authentication_form or page.authentication_text:
        return True
    title = page.title.casefold()
    return any(marker in title for marker in _AUTH_TEXT)


def looks_like_error_page(page: ParsedStandardsPage) -> bool:
    return page.error_page


def _select_title(h1_values: list[str], title_parts: list[str]) -> str:
    for candidate in h1_values:
        if candidate and _STANDARD_ID.fullmatch(candidate) is None:
            return candidate
    title = _clean_inline(" ".join(title_parts))
    if "::" in title:
        title = title.split("::", 1)[0].strip()
    return title


def _find_standard_id(values: tuple[str, ...]) -> str | None:
    for value in values:
        match = _STANDARD_ID.search(value)
        if match:
            return f"std{int(match.group(1))}"
    return None


def _remove_redundant_prefixes(
    text: str,
    title: str,
    standard_id: str | None,
    applicability: str,
) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    discarded = {title.casefold()}
    if standard_id is not None:
        discarded.update({standard_id.casefold(), f"#{standard_id.casefold()}"})
    if applicability:
        discarded.add(f"область применения: {applicability}".casefold())
    while lines and lines[0].casefold() in discarded:
        lines.pop(0)
    return "\n".join(lines).strip()


def _clean_inline(value: str) -> str:
    return _SPACE.sub(" ", html.unescape(value)).strip()


def _clean_block(value: str) -> str:
    decoded = html.unescape(value).replace("\r\n", "\n").replace("\r", "\n")
    lines = [_clean_inline(line) for line in decoded.splitlines()]
    return _BLANKS.sub("\n", "\n".join(lines)).strip()


__all__ = [
    "ParsedStandardsPage",
    "looks_like_authentication_page",
    "looks_like_error_page",
    "parse_standards_page",
]
