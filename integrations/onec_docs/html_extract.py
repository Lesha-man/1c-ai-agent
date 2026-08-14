from __future__ import annotations

import html
import re
from dataclasses import dataclass
from html.parser import HTMLParser

_SPACE = re.compile(r"\s+")
_IGNORED_TAGS = frozenset(
    {
        "aside",
        "button",
        "footer",
        "form",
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


@dataclass(frozen=True, slots=True)
class ParsedPage:
    title: str
    text: str
    headings: tuple[str, ...]
    links: tuple[tuple[str, str], ...]
    authentication_form: bool = False


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.text_parts: list[str] = []
        self.title_parts: list[str] = []
        self.headings: list[str] = []
        self.authentication_form = False
        self._href: str | None = None
        self._anchor: list[str] = []
        self._title = False
        self._heading: list[str] | None = None
        self._ignored = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attributes = {key.casefold(): (value or "") for key, value in attrs}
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
        if tag == "br":
            self.text_parts.append("\n")
            return
        if tag == "a":
            self._href = attributes.get("href") or None
            self._anchor = []
        elif tag == "title":
            self._title = True
        elif tag in {"h1", "h2", "h3", "h4"}:
            self._heading = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._ignored:
            if tag in _IGNORED_TAGS:
                self._ignored = max(0, self._ignored - 1)
            return
        if tag == "a" and self._href:
            label = clean_text(" ".join(self._anchor))
            if label:
                self.links.append((self._href, label))
            self._href = None
            self._anchor = []
        elif tag == "title":
            self._title = False
        elif tag in {"h1", "h2", "h3", "h4"}:
            if self._heading is not None:
                heading = clean_text(" ".join(self._heading))
                if heading:
                    self.headings.append(heading)
            self._heading = None
            self.text_parts.append("\n")
        elif tag in {"p", "div", "li", "tr"}:
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._ignored:
            return
        if self._title:
            self.title_parts.append(data)
            return
        if self._href is not None:
            self._anchor.append(data)
        if self._heading is not None:
            self._heading.append(data)
        self.text_parts.append(data)


def parse_page(body: bytes) -> ParsedPage:
    parser = _Parser()
    parser.feed(body.decode("utf-8", errors="replace"))
    return ParsedPage(
        clean_text(" ".join(parser.title_parts)),
        clean_text(" ".join(parser.text_parts)),
        tuple(parser.headings),
        tuple(parser.links),
        parser.authentication_form,
    )


def looks_like_authentication_page(page: ParsedPage) -> bool:
    if page.authentication_form:
        return True
    title = page.title.casefold()
    return any(marker in title for marker in _AUTH_TEXT)


def query_terms(query: str) -> tuple[str, ...]:
    return tuple(term for term in re.findall(r"[\wА-Яа-яЁё-]+", query.casefold()) if len(term) >= 2)


def match_score(label: str, terms: tuple[str, ...]) -> int:
    folded = label.casefold()
    hits = sum(term in folded for term in terms)
    return hits * 100 - min(len(label), 99) if hits else 0


def relevant_excerpt(text: str, query: str | None, max_bytes: int) -> tuple[str, bool]:
    start = 0
    if query:
        matches = [
            match
            for term in query_terms(query)
            if (match := re.search(re.escape(term), text, re.IGNORECASE)) is not None
        ]
        if matches:
            anchor = min(match.start() for match in matches)
            prefix = text[:anchor].encode("utf-8")
            nearby_prefix = prefix[-(max_bytes // 3) :].decode("utf-8", errors="ignore")
            start = anchor - len(nearby_prefix)
    bounded, truncated = bound_utf8(text[start:], max_bytes)
    return bounded.strip(), start > 0 or truncated


def bound_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    prefix = encoded[:max_bytes]
    while prefix:
        try:
            return prefix.decode("utf-8"), True
        except UnicodeDecodeError:
            prefix = prefix[:-1]
    return "", True


def clean_text(value: str) -> str:
    return _SPACE.sub(" ", html.unescape(value)).strip()


__all__ = [
    "ParsedPage",
    "bound_utf8",
    "looks_like_authentication_page",
    "match_score",
    "parse_page",
    "query_terms",
    "relevant_excerpt",
]
