from __future__ import annotations

import hmac
import json
import os
import ssl
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from openai import DefaultHttpxClient

_MAX_BODY_BYTES = 16 * 1024 * 1024
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_INPUT_TOKEN_OVERHEAD_RESERVATION = 4096
_UPSTREAM_TIMEOUT_SECONDS = 180.0
_BUDGET_PATH = "/__budget"
_MAX_PROXY_URL_CHARS = 4096
_MAX_MODEL_ID_CHARS = 256
_MAX_REASONING_EFFORT_CHARS = 32
_PROXY_SCHEMES = frozenset({"http", "https"})
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_ALLOWED_REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_TRANSPORT_MODULE_PREFIXES = ("httpx", "httpcore")
_PROVIDER_TARGETS = {
    "/openai/v1/responses": ("openai", "https://api.openai.com/v1/responses"),
    "/deepseek/chat/completions": (
        "deepseek",
        "https://api.deepseek.com/chat/completions",
    ),
}
_PROVIDER_OUTPUT_FIELDS = {
    "openai": "max_output_tokens",
    "deepseek": "max_tokens",
}


class ProxyConfigurationError(ValueError):
    pass


class BudgetDenied(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ProxyLimits:
    max_model_turns: int
    max_input_tokens: int
    max_output_tokens: int
    input_token_allowance_per_call: int
    output_token_allowance_per_call: int

    def __post_init__(self) -> None:
        for name, value in (
            ("max_model_turns", self.max_model_turns),
            ("max_input_tokens", self.max_input_tokens),
            ("max_output_tokens", self.max_output_tokens),
            ("input_token_allowance_per_call", self.input_token_allowance_per_call),
            ("output_token_allowance_per_call", self.output_token_allowance_per_call),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ProxyConfigurationError(f"{name} must be a positive integer")
        if self.input_token_allowance_per_call > self.max_input_tokens:
            raise ProxyConfigurationError(
                "input_token_allowance_per_call cannot exceed max_input_tokens"
            )
        if self.output_token_allowance_per_call > self.max_output_tokens:
            raise ProxyConfigurationError(
                "output_token_allowance_per_call cannot exceed max_output_tokens"
            )

    def to_dict(self) -> dict[str, int]:
        return {
            "max_model_turns": self.max_model_turns,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
            "input_token_allowance_per_call": self.input_token_allowance_per_call,
            "output_token_allowance_per_call": self.output_token_allowance_per_call,
        }


@dataclass(frozen=True, slots=True)
class OpenAIRequestPolicy:
    model: str
    reasoning_effort: str

    def __post_init__(self) -> None:
        model = self.model.strip()
        effort = self.reasoning_effort.strip().casefold()
        if not model or len(model) > _MAX_MODEL_ID_CHARS:
            raise ProxyConfigurationError("trusted OpenAI model policy is invalid")
        if (
            not effort
            or len(effort) > _MAX_REASONING_EFFORT_CHARS
            or effort not in _ALLOWED_REASONING_EFFORTS
        ):
            raise ProxyConfigurationError("trusted OpenAI reasoning policy is invalid")
        object.__setattr__(self, "model", model)
        object.__setattr__(self, "reasoning_effort", effort)


class BudgetAuthority:
    """Trusted per-transport reservation authority for one protected paid workflow."""

    def __init__(
        self,
        limits: ProxyLimits,
        openai_policy: OpenAIRequestPolicy | None = None,
    ) -> None:
        self._limits = limits
        self._openai_policy = openai_policy
        self._lock = threading.Lock()
        self._dispatched_calls = 0
        self._prevented_calls = 0
        self._charged_input_tokens = 0
        self._charged_output_tokens = 0
        self._stop_reason: str | None = None

    def authorize(self, provider: str, body: bytes) -> None:
        try:
            payload = _provider_request_payload(body)
            _enforce_provider_policy(provider, payload, self._openai_policy)
            requested_output = _declared_output_limit(provider, payload)
            input_reservation = max(
                self._limits.input_token_allowance_per_call,
                len(body) + _INPUT_TOKEN_OVERHEAD_RESERVATION,
            )
            if input_reservation > self._limits.max_input_tokens:
                raise BudgetDenied("request-input-reservation-exceeds-budget")
            if requested_output > self._limits.output_token_allowance_per_call:
                raise BudgetDenied("provider-output-limit-exceeds-reservation")
            with self._lock:
                reason = self._next_stop_reason(input_reservation)
                if reason is not None:
                    raise BudgetDenied(reason)
                self._dispatched_calls += 1
                self._charged_input_tokens += input_reservation
                self._charged_output_tokens += self._limits.output_token_allowance_per_call
        except BudgetDenied as exc:
            with self._lock:
                self._record_denial_locked(exc.reason)
            raise

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "limits": self._limits.to_dict(),
                "dispatched_calls": self._dispatched_calls,
                "prevented_calls": self._prevented_calls,
                "charged": {
                    "input_tokens": self._charged_input_tokens,
                    "output_tokens": self._charged_output_tokens,
                },
                "stop_reason": self._stop_reason,
            }

    def _next_stop_reason(self, input_reservation: int) -> str | None:
        if self._dispatched_calls + 1 > self._limits.max_model_turns:
            return "max-model-turns"
        if self._charged_input_tokens + input_reservation > self._limits.max_input_tokens:
            return "max-paid-input-tokens"
        if (
            self._charged_output_tokens + self._limits.output_token_allowance_per_call
            > self._limits.max_output_tokens
        ):
            return "max-paid-output-tokens"
        return None

    def _record_denial_locked(self, reason: str) -> None:
        self._prevented_calls += 1
        if self._stop_reason is None:
            self._stop_reason = reason


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    token: str = field(repr=False)
    ready_file: Path
    limits: ProxyLimits
    max_lifetime_seconds: int
    openai_api_key: str | None = field(repr=False)
    deepseek_api_key: str | None = field(repr=False)
    openai_proxy_url: str | None = field(repr=False)
    openai_policy: OpenAIRequestPolicy | None

    @classmethod
    def from_environ(cls) -> ProxyConfig:
        token = _required_text("PAID_PROXY_TOKEN")
        ready_file = Path(_required_text("PAID_PROXY_READY_FILE"))
        limits = ProxyLimits(
            _positive_int("PAID_PROXY_MAX_MODEL_TURNS"),
            _positive_int("PAID_PROXY_MAX_INPUT_TOKENS"),
            _positive_int("PAID_PROXY_MAX_OUTPUT_TOKENS"),
            _positive_int("PAID_PROXY_INPUT_PER_CALL"),
            _positive_int("PAID_PROXY_OUTPUT_PER_CALL"),
        )
        lifetime = _positive_int("PAID_PROXY_MAX_LIFETIME_SECONDS")
        if lifetime > 7200:
            raise ProxyConfigurationError("paid proxy lifetime cannot exceed 7200 seconds")
        openai_key = os.environ.pop("PAID_PROXY_OPENAI_API_KEY", "").strip() or None
        deepseek_key = os.environ.pop("PAID_PROXY_DEEPSEEK_API_KEY", "").strip() or None
        openai_proxy_url = _optional_openai_proxy_url()
        openai_model = _consumed_optional_text("PAID_PROXY_OPENAI_MODEL")
        openai_reasoning = _consumed_optional_text("PAID_PROXY_OPENAI_REASONING_EFFORT")
        if openai_key is None and deepseek_key is None:
            raise ProxyConfigurationError("paid proxy requires at least one provider credential")
        if openai_key is None:
            if openai_model is not None or openai_reasoning is not None:
                raise ProxyConfigurationError(
                    "trusted OpenAI policy cannot be configured without an OpenAI credential"
                )
            openai_policy = None
        else:
            if openai_proxy_url is None:
                raise ProxyConfigurationError(
                    "OPENAI_PROXY_URL is required when the trusted OpenAI credential is configured"
                )
            if openai_model is None or openai_reasoning is None:
                raise ProxyConfigurationError(
                    "trusted OpenAI model and reasoning policy are required"
                )
            openai_policy = OpenAIRequestPolicy(openai_model, openai_reasoning)
        return cls(
            token,
            ready_file,
            limits,
            lifetime,
            openai_key,
            deepseek_key,
            openai_proxy_url,
            openai_policy,
        )


def _build_upstream_client(
    proxy_url: str | None,
    *,
    environment: Mapping[str, str] | None = None,
) -> Any:
    options: dict[str, Any] = {
        "proxy": proxy_url,
        "trust_env": False,
        "follow_redirects": False,
        "timeout": _UPSTREAM_TIMEOUT_SECONDS,
    }
    tls_context = _proxy_tls_context(os.environ if environment is None else environment)
    if tls_context is not None:
        options["verify"] = tls_context
    try:
        return DefaultHttpxClient(**options)
    except Exception:  # noqa: BLE001 - transport errors may echo proxy credentials
        raise ProxyConfigurationError("trusted provider transport could not be configured") from None


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, config: ProxyConfig) -> None:
        self.config = config
        self.authority = BudgetAuthority(config.limits, config.openai_policy)
        self._clients = {
            "openai": _build_upstream_client(config.openai_proxy_url),
            "deepseek": _build_upstream_client(None),
        }
        super().__init__(("127.0.0.1", 0), _ProxyHandler)

    def provider_key(self, provider: str) -> str | None:
        if provider == "openai":
            return self.config.openai_api_key
        if provider == "deepseek":
            return self.config.deepseek_api_key
        raise AssertionError("unsupported provider route")

    def provider_client(self, provider: str) -> Any:
        try:
            return self._clients[provider]
        except KeyError:
            raise AssertionError("unsupported provider route") from None

    def close_upstreams(self) -> None:
        failures = 0
        for client in self._clients.values():
            try:
                client.close()
            except Exception:  # noqa: BLE001 - never expose transport internals or credentials
                failures += 1
        if failures:
            raise RuntimeError(f"failed closing {failures} trusted provider transport(s)")


class _ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def _proxy(self) -> _ProxyServer:
        return cast(_ProxyServer, self.server)

    def do_GET(self) -> None:
        if not self._authenticated():
            return
        if urlsplit(self.path).path != _BUDGET_PATH:
            self._json_error(404, "not-found")
            return
        self._json_response(200, self._proxy.authority.snapshot())

    def do_POST(self) -> None:
        if not self._authenticated():
            return
        path = urlsplit(self.path).path
        target = _PROVIDER_TARGETS.get(path)
        if target is None:
            self._json_error(404, "unsupported-provider-route")
            return
        provider, upstream = target
        api_key = self._proxy.provider_key(provider)
        if api_key is None:
            self._json_error(503, "provider-credential-not-configured")
            return
        try:
            body = self._read_body()
            self._proxy.authority.authorize(provider, body)
        except BudgetDenied as exc:
            self._json_error(429, f"paid-budget-denied:{exc.reason}")
            return
        except ValueError:
            self._json_error(400, "invalid-provider-request")
            return
        self._forward(provider, upstream, api_key, body)

    def log_message(self, format_: str, *args: object) -> None:
        del format_, args

    def _authenticated(self) -> bool:
        expected = f"Bearer {self._proxy.config.token}"
        supplied = self.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, expected):
            self._json_error(401, "invalid-local-broker-token")
            return False
        return True

    def _read_body(self) -> bytes:
        value = self.headers.get("Content-Length")
        if value is None:
            raise ValueError("content length is required")
        try:
            length = int(value)
        except ValueError:
            raise ValueError("content length is invalid") from None
        if length < 0 or length > _MAX_BODY_BYTES:
            raise ValueError("provider request body exceeds bound")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("provider request body ended early")
        return body

    def _forward(self, provider: str, upstream: str, api_key: str, body: bytes) -> None:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": self.headers.get("Content-Type", "application/json"),
            "Accept": self.headers.get("Accept", "application/json"),
            "User-Agent": "1c-ai-agent-paid-budget-broker/1",
        }
        try:
            with self._proxy.provider_client(provider).stream(
                "POST",
                upstream,
                content=body,
                headers=headers,
            ) as response:
                status = int(response.status_code)
                if provider == "openai" and status == 407:
                    self._json_error(502, "provider-transport-failed")
                    return
                payload = _bounded_response_read(response, _MAX_RESPONSE_BYTES)
                response_headers = _response_headers(response.headers)
                self._raw_response(status, payload, response_headers)
        except Exception as exc:  # noqa: BLE001 - redact provider/proxy transport failures
            if isinstance(exc, OSError) or _is_transport_exception(exc):
                self._json_error(502, "provider-transport-failed")
                return
            raise

    def _raw_response(
        self,
        status: int,
        payload: bytes,
        headers: dict[str, str],
    ) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True

    def _json_response(self, status: int, payload: object) -> None:
        data = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        self._raw_response(status, data, {"Content-Type": "application/json"})

    def _json_error(self, status: int, message: str) -> None:
        self._json_response(status, {"error": {"message": message}})


def _provider_request_payload(body: bytes) -> dict[str, object]:
    try:
        value = json.loads(
            body,
            object_pairs_hook=_strict_json_object,
            parse_constant=_reject_json_constant,
        )
    except (UnicodeDecodeError, ValueError):
        raise BudgetDenied("provider-request-json-invalid") from None
    if not isinstance(value, dict):
        raise BudgetDenied("provider-request-json-invalid")
    return cast(dict[str, object], value)


def _enforce_provider_policy(
    provider: str,
    payload: Mapping[str, object],
    openai_policy: OpenAIRequestPolicy | None,
) -> None:
    if openai_policy is not None:
        if provider != "openai":
            raise BudgetDenied("provider-policy-mismatch")
        if payload.get("model") != openai_policy.model:
            raise BudgetDenied("provider-model-policy-mismatch")
        reasoning = payload.get("reasoning")
        if (
            not isinstance(reasoning, dict)
            or reasoning.get("effort") != openai_policy.reasoning_effort
        ):
            raise BudgetDenied("provider-reasoning-policy-mismatch")
        return
    if provider == "openai":
        raise BudgetDenied("provider-policy-missing")


def _declared_output_limit(provider: str, payload: Mapping[str, object]) -> int:
    field = _PROVIDER_OUTPUT_FIELDS[provider]
    output = payload.get(field)
    if isinstance(output, bool) or not isinstance(output, int) or output <= 0:
        raise BudgetDenied("provider-output-limit-missing")
    return output


def _strict_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key is not allowed")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant is not allowed: {value}")


def _bounded_response_read(response: Any, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > limit:
            raise OSError("provider response exceeds bound")
        chunks.append(bytes(chunk))
    return b"".join(chunks)


def _response_headers(headers: Any) -> dict[str, str]:
    result = {"Content-Type": headers.get("Content-Type", "application/json")}
    for name in ("x-request-id", "request-id", "openai-request-id"):
        value = headers.get(name)
        if value:
            result[name] = value
    return result


def _is_transport_exception(exc: BaseException) -> bool:
    return exc.__class__.__module__.startswith(_TRANSPORT_MODULE_PREFIXES)


def _required_text(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ProxyConfigurationError(f"{name} is required")
    return value


def _consumed_optional_text(name: str) -> str | None:
    value = os.environ.pop(name, "").strip()
    return value or None


def _positive_int(name: str) -> int:
    value = _required_text(name)
    try:
        parsed = int(value)
    except ValueError:
        raise ProxyConfigurationError(f"{name} must be an integer") from None
    if parsed <= 0:
        raise ProxyConfigurationError(f"{name} must be positive")
    return parsed


def _optional_openai_proxy_url() -> str | None:
    value = os.environ.pop("OPENAI_PROXY_URL", "").strip()
    if not value:
        return None
    if (
        len(value) > _MAX_PROXY_URL_CHARS
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
        or _has_invalid_percent_escape(value)
    ):
        raise ProxyConfigurationError("OPENAI_PROXY_URL is not a valid HTTP(S) proxy URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ProxyConfigurationError("OPENAI_PROXY_URL is not a valid HTTP(S) proxy URL") from None
    if (
        parsed.scheme.casefold() not in _PROXY_SCHEMES
        or not parsed.netloc
        or parsed.hostname is None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or ("@" in parsed.netloc and not parsed.username)
    ):
        raise ProxyConfigurationError("OPENAI_PROXY_URL is not a valid HTTP(S) proxy URL")
    if port is not None and not 1 <= port <= 65535:
        raise ProxyConfigurationError("OPENAI_PROXY_URL is not a valid HTTP(S) proxy URL")
    return value


def _has_invalid_percent_escape(value: str) -> bool:
    index = 0
    while index < len(value):
        if value[index] != "%":
            index += 1
            continue
        if (
            index + 2 >= len(value)
            or value[index + 1] not in _HEX_DIGITS
            or value[index + 2] not in _HEX_DIGITS
        ):
            return True
        index += 3
    return False


def _proxy_tls_context(environment: Mapping[str, str]) -> ssl.SSLContext | None:
    cert_file = environment.get("SSL_CERT_FILE", "").strip() or None
    cert_dir = environment.get("SSL_CERT_DIR", "").strip() or None
    if cert_file is None and cert_dir is None:
        return None
    return ssl.create_default_context(cafile=cert_file, capath=cert_dir)


def _write_ready(path: Path, port: int) -> None:
    if path.exists():
        raise ProxyConfigurationError("paid proxy ready file already exists")
    parent = path.parent
    if not parent.is_dir():
        raise ProxyConfigurationError("paid proxy ready directory does not exist")
    payload = {
        "base_url": f"http://127.0.0.1:{port}",
        "budget_path": _BUDGET_PATH,
    }
    path.write_text(
        json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )


def main() -> int:
    config = ProxyConfig.from_environ()
    server = _ProxyServer(config)
    timer = threading.Timer(config.max_lifetime_seconds, server.shutdown)
    timer.daemon = True
    try:
        _write_ready(config.ready_file, server.server_port)
        timer.start()
        server.serve_forever(poll_interval=0.25)
    finally:
        timer.cancel()
        try:
            server.close_upstreams()
        finally:
            server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
