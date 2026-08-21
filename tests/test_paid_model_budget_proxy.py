from __future__ import annotations

import importlib.util
import sys
import urllib.request
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
BROKER = ROOT / "scripts" / "ci" / "paid_model_budget_proxy.py"


def _load_broker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("paid_model_budget_proxy_test", BROKER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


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


def _proxy_mappings(opener: urllib.request.OpenerDirector) -> list[dict[str, str]]:
    return [
        handler.proxies
        for handler in opener.handlers
        if isinstance(handler, urllib.request.ProxyHandler)
    ]


def test_proxy_config_consumes_openai_proxy_without_repr_leak(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    broker = _load_broker()
    _base_environment(monkeypatch, tmp_path)
    proxy_url = "http://user:pass@127.0.0.1:8080"
    monkeypatch.setenv("OPENAI_PROXY_URL", proxy_url)

    config = broker.ProxyConfig.from_environ()

    assert config.openai_proxy_url == proxy_url
    assert "OPENAI_PROXY_URL" not in broker.os.environ
    assert "PAID_PROXY_OPENAI_API_KEY" not in broker.os.environ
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
    broker = _load_broker()
    _base_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("OPENAI_PROXY_URL", proxy_url)

    with pytest.raises(broker.ProxyConfigurationError) as exc_info:
        broker.ProxyConfig.from_environ()

    assert proxy_url not in str(exc_info.value)
    assert "OPENAI_PROXY_URL" not in broker.os.environ


def test_upstream_openers_proxy_only_openai() -> None:
    broker = _load_broker()
    proxy_url = "https://user:pass@proxy.example.test:8443"

    openai_opener = broker._build_upstream_opener(proxy_url)
    deepseek_opener = broker._build_upstream_opener(None)

    assert _proxy_mappings(openai_opener) == [
        {"http": proxy_url, "https": proxy_url}
    ]
    assert _proxy_mappings(deepseek_opener) == []


def test_ready_and_budget_payloads_never_include_proxy_credentials(tmp_path: Path) -> None:
    broker = _load_broker()
    ready = tmp_path / "ready.json"
    proxy_url = "http://user:pass@proxy.example.test:8080"
    limits = broker.ProxyLimits(3, 300000, 48000, 75000, 16000)

    broker._write_ready(ready, 12345)
    ready_text = ready.read_text(encoding="utf-8")
    budget_text = broker.json.dumps(broker.BudgetAuthority(limits).snapshot())

    assert proxy_url not in ready_text
    assert "proxy.example.test" not in ready_text
    assert "user:pass" not in ready_text
    assert "proxy" not in budget_text.casefold()
