from __future__ import annotations

import pytest

from integrations.onec_standards.source import (
    authentication_required_locator,
    fetch_identity,
    locator_allowed,
    public_locator,
    standards_root,
)


@pytest.mark.parametrize(
    "locator",
    [
        "https://its.1c.ru/db/v8std",
        "https://its.1c.ru/db/v8std/browse/13/-1/35",
        "https://its.1c.ru/db/v8std/content/588/hdoc",
        "https://its.1c.ru/db/content/v8std/src/400/100/i8100455.htm",
        "https://its.1c.ru/db/content/v8std/src/i8100788.htm",
    ],
)
def test_official_v8std_locator_shapes_are_allowed(locator: str) -> None:
    assert locator_allowed(locator)
    assert fetch_identity(locator) == locator
    assert public_locator(locator) == locator


@pytest.mark.parametrize(
    "locator",
    [
        "http://its.1c.ru/db/v8std",
        "https://example.com/db/v8std",
        "https://its.1c.ru/db/v8327doc/browse/13/-1/1",
        "https://its.1c.ru/db/v8std/../secret",
        "https://its.1c.ru/db/v8std/%2e%2e/secret",
        "https://its.1c.ru/db/v8std\\content\\455",
        "https://user:pass@its.1c.ru/db/v8std",
        "https://its.1c.ru:444/db/v8std",
        "https://its.1c.ru/db/v8std?token=secret",
    ],
)
def test_noncanonical_or_non_v8std_locators_fail_closed(locator: str) -> None:
    assert not locator_allowed(locator)
    assert fetch_identity(locator) is None


def test_fragment_is_not_part_of_fetch_or_public_identity() -> None:
    locator = "https://its.1c.ru/db/content/v8std/src/400/100/i8100455.htm#std455"
    expected = "https://its.1c.ru/db/content/v8std/src/400/100/i8100455.htm"

    assert locator_allowed(locator)
    assert fetch_identity(locator) == expected
    assert public_locator(locator) == expected


def test_authentication_redirects_are_recognized_but_not_accepted_as_content() -> None:
    login = "https://login.1c.ru/login?returnUrl=%2Fdb%2Fv8std"
    assert authentication_required_locator(login)
    assert not locator_allowed(login)


def test_root_is_fixed_to_official_v8std() -> None:
    assert standards_root() == "https://its.1c.ru/db/v8std"
