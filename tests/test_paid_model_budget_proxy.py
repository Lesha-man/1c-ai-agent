from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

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
    body = (
        b'{"model":"test","max_output_tokens":1000,'
        b'"max_output_tokens":1,"input":"x"}'
    )

    with pytest.raises(BudgetDenied, match="provider-request-json-invalid"):
        authority.authorize("openai", body)

    snapshot = authority.snapshot()
    assert snapshot["dispatched_calls"] == 0
    assert snapshot["prevented_calls"] == 1
