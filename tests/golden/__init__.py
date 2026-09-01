from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from typing import Any

_SAFE_PROVIDER_FIELD = re.compile(r"^[A-Za-z0-9_.\-\[\]]{1,160}$")


def _safe_provider_field(value: object) -> str:
    if value is None:
        return "none"
    if isinstance(value, str):
        candidate = value.strip()
        if _SAFE_PROVIDER_FIELD.fullmatch(candidate) is not None:
            return candidate
    return "present"


def _safe_error_body(exc: BaseException) -> Mapping[str, object]:
    body = getattr(exc, "body", None)
    if not isinstance(body, Mapping):
        return {}
    nested = body.get("error")
    if isinstance(nested, Mapping):
        return nested
    return body


def _drop_max_properties(value: object) -> int:
    removed = 0
    if isinstance(value, dict):
        if "maxProperties" in value:
            del value["maxProperties"]
            removed += 1
        for item in value.values():
            removed += _drop_max_properties(item)
    elif isinstance(value, list):
        for item in value:
            removed += _drop_max_properties(item)
    return removed


def _install_luna_bad_request_diagnostic() -> None:
    if os.path.basename(sys.argv[0]).casefold() != "run_realistic_luna_canary.py":
        return

    import openai

    original_client = openai.AsyncOpenAI

    def diagnostic_client(*args: Any, **kwargs: Any) -> Any:
        client = original_client(*args, **kwargs)
        responses = client.responses
        original_create = responses.create

        async def create(*create_args: Any, **create_kwargs: Any) -> Any:
            removed = _drop_max_properties(create_kwargs)
            print(f"Luna provider schema probe: dropped_max_properties={removed}", flush=True)
            try:
                return await original_create(*create_args, **create_kwargs)
            except openai.BadRequestError as exc:
                body = _safe_error_body(exc)
                print(
                    "Luna provider 400 detail: "
                    f"type={_safe_provider_field(body.get('type'))} "
                    f"code={_safe_provider_field(body.get('code'))} "
                    f"param={_safe_provider_field(body.get('param'))}",
                    flush=True,
                )
                raise

        responses.create = create  # type: ignore[method-assign]
        return client

    openai.AsyncOpenAI = diagnostic_client  # type: ignore[misc,assignment]


_install_luna_bad_request_diagnostic()
