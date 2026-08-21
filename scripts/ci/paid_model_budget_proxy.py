from __future__ import annotations

import hmac
import json
import os
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

_MAX_BODY_BYTES = 16 * 1024 * 1024
_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
_INPUT_TOKEN_OVERHEAD_RESERVATION = 4096
_UPSTREAM_TIMEOUT_SECONDS = 180.0
_BUDGET_PATH = "/__budget"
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


class BudgetAuthority:
    """Trusted per-transport reservation authority for one protected paid workflow."""

    def __init__(self, limits: ProxyLimits) -> None:
        self._limits = limits
        self._lock = threading.Lock()
        self._dispatched_calls = 0
        self._prevented_calls = 0
        self._charged_input_tokens = 0
        self._charged_output_tokens = 0
        self._stop_reason: str | None = None

    def authorize(self, provider: str, body: bytes) -> None:
        try:
            requested_output = _declared_output_limit(provider, body)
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

    @classmethod
    def from_environ(cls) -> "ProxyConfig":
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
        if openai_key is None and deepseek_key is None:
            raise ProxyConfigurationError("paid proxy requires at least one provider credential")
        return cls(
            token,
            ready_file,
            limits,
            lifetime,
            openai_key,
            deepseek_key,
            openai_proxy_url,
        )


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        del req, fp, code, msg, headers, newurl


def _build_upstream_opener(proxy_url: str | None) -> urllib.request.OpenerDirector:
    proxies = {} if proxy_url is None else {"http": proxy_url, "https": proxy_url}
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoRedirects)


class _ProxyServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, config: ProxyConfig) -> None:
        self.config = config
        self.authority = BudgetAuthority(config.limits)
        self._openers = {
            "openai": _build_upstream_opener(config.openai_proxy_url),
            "deepseek": _build_upstream_opener(None),
        }
        super().__init__(("127.0.0.1", 0), _ProxyHandler)

    def provider_key(self, provider: str) -> str | None:
        if provider == "openai":
            return self.config.openai_api_key
        if provider == "deepseek":
            return self.config.deepseek_api_key
        raise AssertionError("unsupported provider route")

    def provider_opener(self, provider: str) -> urllib.request.OpenerDirector:
        try:
            return self._openers[provider]
        except KeyError:
            raise AssertionError("unsupported provider route") from None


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
        request = urllib.request.Request(
            upstream,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": self.headers.get("Content-Type", "application/json"),
                "Accept": self.headers.get("Accept", "application/json"),
                "User-Agent": "1c-ai-agent-paid-budget-broker/1",
            },
        )
        try:
            with self._proxy.provider_opener(provider).open(
                request,
                timeout=_UPSTREAM_TIMEOUT_SECONDS,
            ) as response:
                payload = _bounded_read(response, _MAX_RESPONSE_BYTES)
                headers = _response_headers(response.headers)
                self._raw_response(response.status, payload, headers)
        except urllib.error.HTTPError as exc:
            if provider == "openai" and exc.code == 407:
                self._json_error(502, "provider-transport-failed")
                return
            payload = _bounded_read(exc, _MAX_RESPONSE_BYTES)
            headers = _response_headers(exc.headers)
            self._raw_response(exc.code, payload, headers)
        except OSError:
            self._json_error(502, "provider-transport-failed")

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


def _declared_output_limit(provider: str, body: bytes) -> int:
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
    field = _PROVIDER_OUTPUT_FIELDS[provider]
    output = value.get(field)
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


def _bounded_read(stream: Any, limit: int) -> bytes:
    data: bytes = stream.read(limit + 1)
    if len(data) > limit:
        raise OSError("provider response exceeds bound")
    return data


def _response_headers(headers: Any) -> dict[str, str]:
    result = {"Content-Type": headers.get("Content-Type", "application/json")}
    for name in ("x-request-id", "request-id", "openai-request-id"):
        value = headers.get(name)
        if value:
            result[name] = value
    return result


def _required_text(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ProxyConfigurationError(f"{name} is required")
    return value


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
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ProxyConfigurationError("OPENAI_PROXY_URL is not a valid HTTP(S) proxy URL") from None
    if (
        parsed.scheme.casefold() not in {"http", "https"}
        or parsed.hostname is None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or any(character.isspace() for character in value)
    ):
        raise ProxyConfigurationError("OPENAI_PROXY_URL is not a valid HTTP(S) proxy URL")
    if port is not None and not 1 <= port <= 65535:
        raise ProxyConfigurationError("OPENAI_PROXY_URL is not a valid HTTP(S) proxy URL")
    return value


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
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
