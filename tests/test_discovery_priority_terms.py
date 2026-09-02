from agent.discovery.engine import _selected_search_terms
from agent.discovery.model import DiscoveryRequest


def test_late_code_marker_is_prioritized_over_leading_prose() -> None:
    goal = (
        "В одном локализованном пользовательском тексте появился служебный "
        "суффикс `[BenchmarkBroken]`. Уберите только этот суффикс и сохраните "
        "исходный текст и поведение модуля."
    )
    request = DiscoveryRequest(
        goal,
        (
            "В",
            "одном",
            "локализованном",
            "пользовательском",
            "тексте",
            "появился",
            "служебный",
            "суффикс",
        ),
    )

    assert _selected_search_terms(request) == ("BenchmarkBroken",)


def test_plain_prose_terms_keep_the_existing_budgeted_order() -> None:
    request = DiscoveryRequest(
        "Найдите обработку заказа и исправьте проверку без побочных изменений.",
        ("Найдите", "обработку", "заказа", "исправьте", "проверку"),
    )

    assert _selected_search_terms(request) == request.search_terms
