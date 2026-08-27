from __future__ import annotations

from integrations.onec_standards.html_extract import parse_standards_page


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
