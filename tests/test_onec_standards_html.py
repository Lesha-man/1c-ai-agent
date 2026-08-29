from __future__ import annotations

from integrations.onec_standards.html_extract import (
    looks_like_authentication_page,
    looks_like_error_page,
    parse_standards_page,
)


def test_browse_href_standard_id_does_not_become_current_page_identity() -> None:
    page = parse_standards_page(
        b"""
        <html>
          <head><title>v8std browse</title></head>
          <body>
            <a href="/db/v8std/content/455#std455">Standard 455</a>
          </body>
        </html>
        """
    )

    assert page.standard_id is None
    assert page.title == "v8std browse"
    assert page.links == (("/db/v8std/content/455#std455", "Standard 455"),)


def test_html_title_is_metadata_not_standard_body_text() -> None:
    page = parse_standards_page(
        """
        <html>
          <head><title>Служебный заголовок ITS</title></head>
          <body>
            <a id="std455"></a>
            <h1>Структура модуля</h1>
            <h2>Требование</h2>
            <p>Текст стандарта.</p>
          </body>
        </html>
        """.encode()
    )

    assert page.standard_id == "std455"
    assert page.title == "Структура модуля"
    assert page.sections == (page.sections[0],)
    assert page.sections[0].heading == "Требование"
    assert page.sections[0].text == "Текст стандарта."
    assert "Служебный заголовок ITS" not in page.sections[0].text


def test_unlabelled_anchor_is_retained_for_complete_crawl_discovery() -> None:
    page = parse_standards_page(
        b'<html><body><a href="/db/v8std/content/455"><img alt="455"></a></body></html>'
    )

    assert page.links == (("/db/v8std/content/455", ""),)


def test_http_200_authentication_and_error_bodies_are_not_standard_pages() -> None:
    authentication = parse_standards_page(
        "<html><head><title>1С:ИТС</title></head><body>Вход в систему</body></html>".encode()
    )
    error = parse_standards_page(
        b"<html><head><title>Internal Server Error</title></head><body>Failure</body></html>"
    )

    assert looks_like_authentication_page(authentication)
    assert looks_like_error_page(error)
