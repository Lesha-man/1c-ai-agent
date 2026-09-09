from agent.discovery.engine import _requested_search_terms_omitted, _selected_search_terms
from agent.discovery.model import DiscoveryBudget, DiscoveryRequest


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


def test_priority_term_displacing_requested_tail_is_reported_as_omission() -> None:
    request = DiscoveryRequest(
        "Use PriorityMarker while preserving existing behavior.",
        ("FirstMarker", "SecondMarker", "ThirdMarker"),
        budget=DiscoveryBudget(max_search_terms=3),
    )

    selected = _selected_search_terms(request)

    assert selected == ("PriorityMarker", "FirstMarker", "SecondMarker")
    assert len(selected) == len(request.search_terms)
    assert _requested_search_terms_omitted(request, selected)
