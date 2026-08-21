from __future__ import annotations

import importlib.util
import json
import sys
import urllib.request
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROXY_PATH = ROOT / "scripts" / "ci" / "paid_model_budget_proxy.py"


def _load_proxy_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("paid_model_budget_proxy_test_target", PROXY_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load paid model budget proxy test target")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _proxy_attribute(name: str) -> Any:
    return getattr(_PROXY, name)


_PROXY = _load_proxy_module()
BudgetAuthority: Any = _proxy_attribute("BudgetAuthority")
BudgetDenied: Any = _proxy_attribute("BudgetDenied")
ProxyLimits: Any = _proxy_attribute("ProxyLimits")
ProxyConfig: Any = _proxy_attribute("ProxyConfig")
ProxyConfigurationError: Any = _proxy_attribute("ProxyConfigurationError")
build_upstream_opener: Any = _proxy_attribute("_build_upstream_opener")
write_ready: Any = _proxy_attribute("_write_ready")


def _body(*, output_tokens: int = 20, padding: int = 0) -> bytes:
    return json.dumps(
        {
            "model": "test-model",
            "max_output_tokens": output_tokens,
            "input": "x" * padding,
        },
        separators=(",", ":"),
    ).encode("utf-8")


def _limits(**overrides: int) -> Any:
    return ProxyLimits(
        max_model_turns=overrides.get("max_model_turns", 2),
        max_input_tokens=overrides.get("max_input_tokens", 30_000),
        max_output_tokens=overrides.get("max_output_tokens", 40),
        input_token_allowance_per_call=overrides.get("input_token_allowance_per_call", 10_000),
        output_token_allowance_per_call=overrides.get("output_token_allowance_per_call", 20),
    )


def _base_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    values = {
        "PAID_PROXY_TOKEN": "local-token",
        "PAID_PROXY_READY_FILE": str(tmp_path / "ready.json"),
        "PAID_PROXY_MAX_MODEL_TURNS": "3",
        "PAID_PROXY_MAX_INPUT_TOKENS": "300000",
        "PAID_PROXY_MAX_OUTPUT_TOKENS": "48000",
        "PAID_PROXY_INPUT_PER_CALL": "75000",
        "PAID_PROXY_OUTPUT_PER_CALL": "16000",
        "PAID_PROXY_MAX_LIFETIME_SECONDS": "60",
        "PAID_PROXY_OPENAI_API_KEY": "real-openai-key",
        "PAID_PROXY_DEEPSEEK_API_KEY": "",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)


class _OpenerWithHandlers(Protocol):
    handlers: list[urllib.request.BaseHandler]


class _ProxyHandlerWithMapping(Protocol):
    proxies: dict[str, str]


def _proxy_mappings(opener: urllib.request.OpenerDirector) -> list[dict[str, str]]:
    handlers = cast(_OpenerWithHandlers, opener).handlers
    return [
        cast(_ProxyHandlerWithMapping, handler).proxies
        for handler in handlers
        if isinstance(handler, urllib.request.ProxyHandler)
    ]


def test_trusted_budget_authority_reserves_every_transport_dispatch() -> None:
    authority = BudgetAuthority(_limits())

    authority.authorize("openai", _body())
    authority.authorize("openai", _body())
    with pytest.raises(BudgetDenied, match="max-model-turns"):
        authority.authorize("openai", _body())

    snapshot = authority.snapshot()
    assert snapshot["dispatched_calls"] == 2
    assert snapshot["prevented_calls"] == 1
    assert snapshot["charged"] == {
        "input_tokens": 20_000,
        "output_tokens": 40,
    }
    assert snapshot["stop_reason"] == "max-model-turns"


def test_trusted_budget_authority_uses_conservative_request_size_floor() -> None:
    authority = BudgetAuthority(
        _limits(
            max_model_turns=1,
            max_input_tokens=5_000,
            input_token_allowance_per_call=1,
            max_output_tokens=20,
        )
    )

    with pytest.raises(BudgetDenied, match="request-input-reservation-exceeds-budget"):
        authority.authorize("openai", _body(padding=1_000))

    snapshot = authority.snapshot()
    assert snapshot["dispatched_calls"] == 0
    assert snapshot["prevented_calls"] == 1


def test_trusted_budget_authority_rejects_provider_output_above_reservation() -> None:
    authority = BudgetAuthority(_limits())

    with pytest.raises(BudgetDenied, match="provider-output-limit-exceeds-reservation"):
        authority.authorize("openai", _body(output_tokens=21))

    snapshot = authority.snapshot()
    assert snapshot["dispatched_calls"] == 0
    assert snapshot["prevented_calls"] == 1


def test_deepseek_output_limit_is_enforced_too() -> None:
    authority = BudgetAuthority(_limits())
    body = json.dumps(
        {"model": "deepseek-chat", "max_tokens": 21, "messages": []},
        separators=(",", ":"),
    ).encode("utf-8")

    with pytest.raises(BudgetDenied, match="provider-output-limit-exceeds-reservation"):
        authority.authorize("deepseek", body)


def test_trusted_budget_authority_rejects_duplicate_output_limit_keys() -> None:
    authority = BudgetAuthority(_limits())
    body = b'{"model":"test","max_output_tokens":1000,"max_output_tokens":1,"input":"x"}'

    with pytest.raises(BudgetDenied, match="provider-request-json-invalid"):
        authority.authorize("openai", body)

    snapshot = authority.snapshot()
    assert snapshot["dispatched_calls"] == 0
    assert snapshot["prevented_calls"] == 1


def test_proxy_config_consumes_openai_proxy_without_repr_leak(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _base_environment(monkeypatch, tmp_path)
    proxy_url = "http://user:pass@127.0.0.1:8080"
    monkeypatch.setenv("OPENAI_PROXY_URL", proxy_url)

    config = ProxyConfig.from_environ()

    assert config.openai_proxy_url == proxy_url
    assert "OPENAI_PROXY_URL" not in _PROXY.os.environ
    assert "PAID_PROXY_OPENAI_API_KEY" not in _PROXY.os.environ
    assert proxy_url not in repr(config)
    assert "real-openai-key" not in repr(config)
    assert "local-token" not in repr(config)


@pytest.mark.parametrize(
    "proxy_url",
    [
        "socks5://127.0.0.1:1080",
        "http://127.0.0.1:8080/path",
        "http://127.0.0.1:99999",
        "http://127.0.0.1:8080?secret=value",
        "http://127.0.0.1:8080#fragment",
        "http://127.0.0.1:8080\nsecond",
    ],
)
def test_proxy_config_rejects_malformed_openai_proxy_without_echoing_secret(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    proxy_url: str,
) -> None:
    _base_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("OPENAI_PROXY_URL", proxy_url)

    with pytest.raises(ProxyConfigurationError) as exc_info:
        ProxyConfig.from_environ()

    assert proxy_url not in str(exc_info.value)
    assert "OPENAI_PROXY_URL" not in _PROXY.os.environ


def test_upstream_openers_proxy_only_openai() -> None:
    proxy_url = "https://user:pass@proxy.example.test:8443"

    openai_opener = build_upstream_opener(proxy_url)
    deepseek_opener = build_upstream_opener(None)

    assert _proxy_mappings(openai_opener) == [{"http": proxy_url, "https": proxy_url}]
    assert _proxy_mappings(deepseek_opener) == []


def test_ready_and_budget_payloads_never_include_proxy_credentials(tmp_path: Path) -> None:
    ready = tmp_path / "ready.json"
    proxy_url = "http://user:pass@proxy.example.test:8080"
    limits = ProxyLimits(3, 300000, 48000, 75000, 16000)

    write_ready(ready, 12345)
    ready_text = ready.read_text(encoding="utf-8")
    budget_text = json.dumps(BudgetAuthority(limits).snapshot())

    assert proxy_url not in ready_text
    assert "proxy.example.test" not in ready_text
    assert "user:pass" not in ready_text
    assert "proxy" not in budget_text.casefold()
