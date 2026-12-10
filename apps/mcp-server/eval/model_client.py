"""Neutral provider/model catalog and model protocol adapters for the eval.

The catalog lives at repository-level config/providers.json and
config/models.json. This module reads it with the standard library only; it
does not import the LibreChat package, its YAML, or its Node renderer.
Credentials come from the process environment or apps/mcp-server/.env.
"""

from __future__ import annotations

import copy
import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
CATALOG_DIR = REPO_ROOT / "config"
PROVIDERS_PATH = CATALOG_DIR / "providers.json"
MODELS_PATH = CATALOG_DIR / "models.json"
ENV_FILE = HERE.parent / ".env"

PROVIDER_CHOICES = (
    "voyager",
    "createai",
    "openai",
    "anthropic",
    "google",
    "openrouter",
    "opencode",
    "opencode-go",
    "custom",
)
SUPPORTED_PROTOCOLS = (
    "openai-chat",
    "openai-responses",
    "anthropic-messages",
    "gemini-generate-content",
)
CONTEXT_MARKERS = (
    "contextwindowexceeded",
    "context length",
    "context window",
    "maximum context",
    "too many tokens",
)
MAX_REQUEST_ATTEMPTS = 2
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_ERROR_BYTES = 1024 * 1024


class ContextOverflow(Exception):
    """The conversation outgrew the model's context; scored as a failure."""


class RequestTimeout(Exception):
    """One request exceeded its wall-clock budget."""


class ConversationTimeout(Exception):
    """One conversation or tool call exceeded its wall-clock budget."""


class ModelCallError(Exception):
    """A model request failed; ``category`` is safe to log."""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


def load_env(path: Path) -> Dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def _env_value(name: str, paths: Optional[Sequence[Path]] = None) -> str:
    """Read a value from the environment or a local env file."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    for path in paths or (ENV_FILE,):
        if path.exists():
            value = load_env(path).get(name, "").strip()
            if value:
                return value
    return ""


def load_catalog() -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Return (providers, models) from the neutral JSON catalog."""
    try:
        providers_doc = json.loads(PROVIDERS_PATH.read_text(encoding="utf-8"))
        models_doc = json.loads(MODELS_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read the provider/model catalog: {exc}") from exc
    if providers_doc.get("schema_version") != "provider-catalog-v1":
        raise ValueError("Unsupported provider catalog schema_version")
    if models_doc.get("schema_version") != "model-catalog-v1":
        raise ValueError("Unsupported model catalog schema_version")
    return providers_doc["providers"], models_doc["models"]


def provider_capabilities() -> Dict[str, Dict[str, Any]]:
    providers, _models = load_catalog()
    return providers


def provider_models(provider_id: str) -> List[Dict[str, Any]]:
    _providers, models = load_catalog()
    return [model for model in models if model["provider"] == provider_id]


def model_entry(provider_id: str, model_id: str) -> Optional[Dict[str, Any]]:
    return next(
        (
            model
            for model in provider_models(provider_id)
            if model["id"] == model_id
        ),
        None,
    )


def configured_provider() -> str:
    return _env_value("EVAL_PROVIDER")


def configured_model() -> str:
    return _env_value("EVAL_MODEL")


def resolve_provider(args: Any) -> Tuple[str, Dict[str, Any]]:
    """Choose the provider from CLI, EVAL_PROVIDER, then the local eval .env."""
    explicit = getattr(args, "provider", None)
    configured = configured_provider()
    provider_id = explicit or configured
    if not provider_id:
        raise ValueError(
            "No eval provider selected. Pass --provider with one of "
            f"{', '.join(PROVIDER_CHOICES)}, or set EVAL_PROVIDER in the "
            "environment or apps/mcp-server/.env. No provider is assumed."
        )
    providers, _models = load_catalog()
    if provider_id not in providers:
        raise ValueError(
            f"Unknown eval provider {provider_id!r}. Choose one of "
            f"{', '.join(PROVIDER_CHOICES)}."
        )
    provider = providers[provider_id]
    if provider.get("local_only") or not provider.get("eval_capable"):
        raise ValueError(
            f"Provider {provider_id!r} is UI-only and cannot be used for an eval."
        )
    return provider_id, provider


def resolve_protocol(
    provider_id: str,
    provider: Dict[str, Any],
    model_id: str,
    override: Optional[str],
) -> str:
    """Pick the wire protocol, honoring a model override and validating it."""
    compatible = tuple(provider.get("compatible_protocols") or (provider.get("protocol"),))
    compatible = tuple(item for item in compatible if item)
    if override:
        if override not in SUPPORTED_PROTOCOLS:
            raise ValueError(
                f"Unsupported protocol {override!r}. Choose one of "
                f"{', '.join(SUPPORTED_PROTOCOLS)}."
            )
        if override not in compatible:
            raise ValueError(
                f"Provider {provider_id!r} does not support protocol {override!r}; "
                f"compatible protocols: {', '.join(compatible) or 'none'}."
            )
        return override
    entry = model_entry(provider_id, model_id)
    if entry and entry.get("protocol"):
        return entry["protocol"]
    protocol = provider.get("protocol")
    if not protocol:
        raise ValueError(
            f"Provider {provider_id!r} has no eval protocol. Pass --protocol with "
            f"one of {', '.join(SUPPORTED_PROTOCOLS)} only when the provider "
            "supports it."
        )
    return protocol


def select_models(args: Any, provider_id: str) -> List[str]:
    """Resolve explicit models, --all-models, or the local EVAL_MODEL.

    There is no implicit default. A configured model is used only when its
    provider association matches the selected provider.
    """
    explicit_models = getattr(args, "models", None)
    if explicit_models:
        models = [model.strip() for model in explicit_models]
        if any(not model for model in models):
            raise ValueError("Model IDs must be non-empty strings")
        return models

    if getattr(args, "all_models", False):
        models = [
            model["id"]
            for model in provider_models(provider_id)
            if model.get("eval_capable")
        ]
        if not models:
            raise ValueError(
                f"Provider {provider_id!r} has no curated eval-capable models. "
                "Pass --models with an explicit model ID."
            )
        return models

    configured = configured_model()
    configured_provider_id = configured_provider()
    if configured:
        if configured_provider_id and configured_provider_id != provider_id:
            raise ValueError(
                f"EVAL_MODEL is configured for provider {configured_provider_id!r}, "
                f"but the selected provider is {provider_id!r}. Pass --models with "
                "an explicit model for the selected provider."
            )
        entry = model_entry(provider_id, configured)
        if entry is None:
            raise ValueError(
                f"EVAL_MODEL {configured!r} is not in the catalog for provider "
                f"{provider_id!r}. Pass --models with an explicit model ID, or set "
                "a matching EVAL_PROVIDER and EVAL_MODEL."
            )
        return [configured]
    raise ValueError(
        "No eval model selected. Pass --models with one or more model IDs, or "
        "--all-models, or set EVAL_MODEL (and EVAL_PROVIDER) in the environment "
        "or apps/mcp-server/.env. No model is assumed."
    )


def _provider_base_url(provider_id: str, provider: Dict[str, Any], args: Any) -> str:
    explicit = getattr(args, "base_url", None)
    if explicit:
        return explicit.rstrip("/")
    env_name = provider.get("base_url_env")
    if env_name:
        value = _env_value(env_name)
        if value:
            return value.rstrip("/")
    value = provider.get("base_url")
    if value:
        return value.rstrip("/")
    if provider_id == "custom":
        raise ValueError(
            "The custom provider needs an explicit base URL. Pass --base-url or "
            "set EVAL_BASE_URL in the environment or apps/mcp-server/.env."
        )
    raise ValueError(f"Provider {provider_id!r} has no base URL configured.")


def _provider_api_key(provider_id: str, provider: Dict[str, Any], args: Any) -> str:
    override = getattr(args, "api_key_env", None)
    env_name = override or provider.get("api_key_env")
    if not env_name:
        raise ValueError(
            f"Provider {provider_id!r} requires --api-key-env naming the "
            "environment variable that holds its key."
        )
    names = [env_name]
    if not override:
        names.extend(provider.get("api_key_env_aliases", []))
    for name in names:
        value = _env_value(name)
        if value:
            return value
    raise ValueError(
        f"{env_name} is not set in the environment or {ENV_FILE}. Add it there "
        f"before running the {provider_id} eval."
    )


def provider_credentials(args: Any) -> Tuple[str, str, Dict[str, Any]]:
    """Return (base_url, api_key, provider) for the selected provider."""
    provider_id, provider = resolve_provider(args)
    return (
        _provider_base_url(provider_id, provider, args),
        _provider_api_key(provider_id, provider, args),
        provider,
    )


def _provider_credentials(args: Any) -> Tuple[str, str]:
    """Backward-compatible credential tuple for tests and callers."""
    base_url, api_key, _provider = provider_credentials(args)
    return base_url, api_key


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _set_response_timeout(response: Any, seconds: float) -> None:
    try:
        response.fp.raw._sock.settimeout(max(0.001, seconds))
    except (AttributeError, OSError):
        pass


def _read_bounded(
    response: Any, deadline: float, *, max_bytes: int = MAX_RESPONSE_BYTES
) -> bytes:
    chunks = []
    total = 0
    read = getattr(response, "read1", None)
    if read is None:
        read = getattr(getattr(response, "fp", None), "read1", None)
    if read is None:
        read = response.read
    while True:
        remaining = _remaining(deadline)
        if remaining <= 0:
            raise RequestTimeout("request budget expired while reading the response")
        _set_response_timeout(response, remaining)
        try:
            chunk = read(65536)
        except (socket.timeout, TimeoutError) as exc:
            raise RequestTimeout(
                "request budget expired while reading the response"
            ) from exc
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ModelCallError(
                "response_too_large", f"response exceeded {max_bytes} bytes"
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _has_context_marker(body: bytes) -> bool:
    text = body.decode("utf-8", "replace").lower()
    return any(marker in text for marker in CONTEXT_MARKERS)


def _error_category(exc: BaseException) -> str:
    if isinstance(exc, (RequestTimeout, ConversationTimeout, TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, ContextOverflow):
        return "context_overflow"
    if isinstance(exc, ModelCallError):
        return exc.category
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return "connection"
    return "harness_error"


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects that would move provider credentials to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        if (old.scheme, old.hostname, old.port) != (new.scheme, new.hostname, new.port):
            raise ModelCallError(
                "redirect_blocked",
                f"refusing cross-origin redirect from {old.scheme}://{old.netloc} "
                f"to {new.scheme}://{new.netloc}",
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(request, deadline):
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    return opener.open(request, timeout=max(0.001, _remaining(deadline)))


def _error_detail(error: Any) -> Any:
    if isinstance(error, dict):
        return error.get("code") or error.get("message") or error
    return error


def _validate_chat_payload(payload: Dict[str, Any]) -> None:
    error = payload.get("error")
    if error:
        raise ModelCallError(
            "provider_error",
            f"Chat Completions failed: {_error_detail(error)}",
        )
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ModelCallError("protocol", "Chat Completions response has no choices")
    choice = choices[0]
    if choice.get("error"):
        raise ModelCallError(
            "provider_error",
            f"Chat Completions failed: {_error_detail(choice['error'])}",
        )
    if choice.get("finish_reason") == "error":
        raise ModelCallError("provider_error", "Chat Completions finished with error")
    if choice.get("finish_reason") == "length":
        raise ModelCallError(
            "incomplete", "Chat Completions response stopped at max tokens"
        )
    message = choice.get("message")
    if not isinstance(message, dict):
        raise ModelCallError("protocol", "Chat Completions response has no message")
    calls = message.get("tool_calls")
    if calls is None:
        return
    if not isinstance(calls, list):
        raise ModelCallError("protocol", "tool_calls must be a list")
    for index, call in enumerate(calls):
        if not isinstance(call, dict):
            raise ModelCallError("protocol", f"tool call {index} is not an object")
        function = call.get("function")
        if not isinstance(function, dict):
            raise ModelCallError(
                "protocol", f"tool call {index} has no function object"
            )
        if not isinstance(function.get("name"), str) or not function["name"]:
            raise ModelCallError("protocol", f"tool call {index} has no name")
        arguments = function.get("arguments")
        if not isinstance(arguments, str):
            raise ModelCallError(
                "protocol", f"tool call {index} arguments must be a JSON string"
            )


def _validate_responses_payload(payload: Dict[str, Any]) -> None:
    if payload.get("status") == "failed" or payload.get("error"):
        error = payload.get("error") or {}
        detail = error.get("code") or error.get("message") or payload.get("status")
        raise ModelCallError("provider_error", f"Responses API failed: {detail}")
    if payload.get("status") == "incomplete":
        details = payload.get("incomplete_details") or {}
        reason = details.get("reason") or payload.get("status")
        raise ModelCallError(
            "incomplete", f"Responses API returned incomplete: {reason}"
        )
    status = payload.get("status")
    if status not in (None, "completed"):
        raise ModelCallError(
            "provider_error", f"Responses API ended with status {status!r}"
        )


def _validate_anthropic_payload(payload: Dict[str, Any]) -> None:
    if payload.get("stop_reason") == "max_tokens":
        raise ModelCallError("incomplete", "Anthropic response stopped at max_tokens")


def _validate_gemini_payload(payload: Dict[str, Any]) -> None:
    candidate = (payload.get("candidates") or [{}])[0]
    finish = candidate.get("finishReason")
    if finish == "MAX_TOKENS":
        raise ModelCallError(
            "incomplete", "Gemini response stopped at max output tokens"
        )
    if finish not in (None, "STOP"):
        raise ModelCallError(
            "provider_error", f"Gemini finished with {finish!r}"
        )


def request_json(
    url: str,
    api_key: str,
    body: bytes,
    *,
    request_timeout: float,
    conversation_deadline: float,
    headers: Optional[Dict[str, str]] = None,
    record: Any = None,
    validate: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """POST JSON with bounded reads and the eval's one-retry policy."""
    error: Optional[BaseException] = None
    category = ""
    for attempt in range(MAX_REQUEST_ATTEMPTS):
        remaining = _remaining(conversation_deadline)
        if remaining <= 0:
            raise RequestTimeout("conversation budget expired before the request")
        request_deadline = time.monotonic() + min(request_timeout, remaining)
        started = time.monotonic()
        response_bytes = 0
        usage = None
        request_id = None
        merged_headers = {"Content-Type": "application/json", **(headers or {})}
        try:
            request = urllib.request.Request(
                url,
                data=body,
                headers=merged_headers,
            )
            with _open_url(request, request_deadline) as response:
                raw = _read_bounded(response, request_deadline)
                response_bytes = len(raw)
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("response must be a JSON object")
            usage = payload.get("usage") or payload.get("usageMetadata")
            request_id = payload.get("id")
            if validate is not None:
                validate(payload)
        except RequestTimeout as exc:
            error, category = exc, "timeout"
        except ModelCallError as exc:
            error, category = exc, exc.category
        except urllib.error.HTTPError as exc:
            try:
                raw = _read_bounded(exc, request_deadline, max_bytes=MAX_ERROR_BYTES)
                response_bytes = len(raw)
            except RequestTimeout as timeout_exc:
                error, category = timeout_exc, "timeout"
            else:
                if _has_context_marker(raw):
                    error, category = ContextOverflow(), "context_overflow"
                else:
                    category = f"http_{exc.code}"
                    detail = raw[:300].decode("utf-8", "replace")
                    error = ModelCallError(category, f"HTTP {exc.code}: {detail!r}")
        except (TimeoutError, socket.timeout) as exc:
            error, category = exc, "timeout"
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(
                reason
            ).lower():
                error, category = exc, "timeout"
            else:
                error, category = exc, "connection"
        except (ConnectionError, OSError) as exc:
            error, category = exc, "connection"
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            error, category = exc, "protocol"
        else:
            if record is not None:
                record(
                    attempt=attempt,
                    request_bytes=len(body),
                    response_bytes=response_bytes,
                    duration=time.monotonic() - started,
                    usage=usage,
                    request_id=request_id,
                    error_category=None,
                )
            return payload
        if record is not None:
            record(
                attempt=attempt,
                request_bytes=len(body),
                response_bytes=response_bytes,
                duration=time.monotonic() - started,
                usage=usage,
                request_id=request_id,
                error_category=category,
            )
        if isinstance(error, ContextOverflow):
            raise error
        if category not in ("connection", "http_429", "http_502", "http_503"):
            break
    if isinstance(error, RequestTimeout):
        raise error
    if category == "timeout":
        raise RequestTimeout(f"request budget expired: {error!r}")
    if isinstance(error, ModelCallError):
        raise error
    raise ModelCallError(category or "harness_error", f"model call failed: {error!r}")


def request_completion(
    base_url: str,
    api_key: str,
    body: bytes,
    *,
    request_timeout: float,
    conversation_deadline: float,
    record: Any = None,
    user_agent: str = "tatc-ai-eval/1.0",
    session_id: str = "",
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Post one OpenAI-compatible Chat Completions request."""
    headers = {
        "Authorization": "Bearer " + api_key,
        "User-Agent": user_agent,
    }
    if session_id:
        headers["x-opencode-session"] = session_id
    headers.update(extra_headers or {})
    payload = request_json(
        base_url.rstrip("/") + "/chat/completions",
        api_key,
        body,
        request_timeout=request_timeout,
        conversation_deadline=conversation_deadline,
        headers=headers,
        record=record,
        validate=_validate_chat_payload,
    )
    try:
        return payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ModelCallError("protocol", f"invalid Chat Completions response: {exc}") from exc


def judge_stream(events: List[Dict[str, Any]]) -> str:
    """Judge streamed chunks the way LibreChat's LangChain client reads them."""
    deltas = [e["choices"][0]["delta"] for e in events if e.get("choices")]
    if not deltas or deltas[0].get("role") != "assistant":
        return "missing role"
    if not any(d.get("tool_calls") for d in deltas):
        return "no tool call"
    return "ok"


def _messages_system(messages: Sequence[Dict[str, Any]]) -> str:
    return "\n".join(
        str(message.get("content") or "")
        for message in messages
        if message.get("role") == "system"
    ).strip()


def _json_arguments(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"))


class ModelClient:
    """Thin adapters over the provider protocols used by the eval."""

    def __init__(
        self,
        provider_id: str,
        provider: Dict[str, Any],
        base_url: str,
        api_key: str,
        protocol: str,
        *,
        request_timeout: float,
        conversation_timeout: float,
        user_agent: str,
        session_id: str = "",
        extra_headers: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
    ):
        self.provider_id = provider_id
        self.provider = provider
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.protocol = protocol
        self.request_timeout = request_timeout
        self.conversation_timeout = conversation_timeout
        self.user_agent = user_agent
        self.session_id = session_id
        self.extra_headers = extra_headers or {}
        self.reasoning_effort = reasoning_effort
        self.max_output_tokens = provider.get("max_output_tokens") or 8192

    def chat(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        *,
        state: Dict[str, Any],
        deadline: float,
        record: Any = None,
    ) -> Dict[str, Any]:
        if self.protocol == "openai-chat":
            return self._chat_openai(model, messages, deadline, record)
        if self.protocol == "openai-responses":
            return self._chat_responses(model, messages, state, deadline, record)
        if self.protocol == "anthropic-messages":
            return self._chat_anthropic(model, messages, deadline, record)
        if self.protocol == "gemini-generate-content":
            return self._chat_gemini(model, messages, state, deadline, record)
        raise ModelCallError("protocol", f"unsupported protocol {self.protocol!r}")

    def _chat_openai(self, model, messages, deadline, record):
        limit_key = (
            "max_completion_tokens"
            if self.provider_id == "openai"
            else "max_tokens"
        )
        request = {
            "model": model,
            "messages": messages,
            "tools": getattr(self, "tools", []),
            limit_key: self.max_output_tokens,
        }
        if self.reasoning_effort:
            request["reasoning_effort"] = self.reasoning_effort
        body = json.dumps(request).encode()
        return request_completion(
            self.base_url,
            self.api_key,
            body,
            request_timeout=self.request_timeout,
            conversation_deadline=deadline,
            record=record,
            user_agent=self.user_agent,
            session_id=self.session_id,
            extra_headers=self.extra_headers,
        )

    def _responses_input(self, messages, state):
        start = state.get("sent_messages", 1)
        items = []
        for message in messages[start:]:
            role = message.get("role")
            if role == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message.get("tool_call_id"),
                        "output": str(message.get("content") or ""),
                    }
                )
            elif role == "user":
                items.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": str(message.get("content") or "")}
                        ],
                    }
                )
        return items

    def _chat_responses(self, model, messages, state, deadline, record):
        body = {
            "model": model,
            "input": self._responses_input(messages, state),
            "max_output_tokens": self.max_output_tokens,
        }
        body["instructions"] = _messages_system(messages)
        if state.get("previous_response_id"):
            body["previous_response_id"] = state["previous_response_id"]
        body["tools"] = [
            {
                "type": "function",
                "name": tool["function"]["name"],
                "description": tool["function"].get("description", ""),
                "parameters": tool["function"]["parameters"],
                "strict": False,
            }
            for tool in getattr(self, "tools", [])
        ]
        if self.reasoning_effort:
            body["reasoning"] = {"effort": self.reasoning_effort}
        payload = request_json(
            self.base_url + "/responses",
            self.api_key,
            json.dumps(body).encode(),
            request_timeout=self.request_timeout,
            conversation_deadline=deadline,
            headers={
                "Authorization": "Bearer " + self.api_key,
                "User-Agent": self.user_agent,
                **self.extra_headers,
            },
            record=record,
            validate=_validate_responses_payload,
        )
        state["previous_response_id"] = payload.get("id")
        state["sent_messages"] = len(messages)
        texts = []
        calls = []
        for item in payload.get("output", []):
            if item.get("type") == "message":
                for part in item.get("content", []):
                    if part.get("type") in ("output_text", "text"):
                        texts.append(part.get("text") or "")
            elif item.get("type") == "function_call":
                calls.append(
                    {
                        "id": item.get("call_id") or item.get("id"),
                        "type": "function",
                        "function": {
                            "name": item.get("name"),
                            "arguments": _json_arguments(item.get("arguments") or "{}"),
                        },
                    }
                )
        return {"content": "".join(texts), "tool_calls": calls}

    def _anthropic_content(self, messages):
        native = []
        for message in messages:
            role = message.get("role")
            if role == "system":
                continue
            if role == "user":
                native.append(
                    {
                        "role": "user",
                        "content": [{"type": "text", "text": str(message.get("content") or "")}],
                    }
                )
            elif role == "assistant":
                content = []
                text = str(message.get("content") or "")
                if text:
                    content.append({"type": "text", "text": text})
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    content.append(
                        {
                            "type": "tool_use",
                            "id": call.get("id"),
                            "name": function.get("name"),
                            "input": json.loads(function.get("arguments") or "{}"),
                        }
                    )
                native.append({"role": "assistant", "content": content})
            elif role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": message.get("tool_call_id"),
                    "content": str(message.get("content") or ""),
                }
                if str(message.get("content") or "").startswith("Error:"):
                    block["is_error"] = True
                if native and native[-1]["role"] == "user" and all(
                    item.get("type") == "tool_result" for item in native[-1]["content"]
                ):
                    native[-1]["content"].append(block)
                else:
                    native.append({"role": "user", "content": [block]})
        return native

    def _chat_anthropic(self, model, messages, deadline, record):
        body = {
            "model": model,
            "max_tokens": self.max_output_tokens,
            "messages": self._anthropic_content(messages),
            "system": _messages_system(messages),
            "tools": [
                {
                    "name": tool["function"]["name"],
                    "description": tool["function"].get("description", ""),
                    "input_schema": tool["function"]["parameters"],
                }
                for tool in getattr(self, "tools", [])
            ],
        }
        payload = request_json(
            self.base_url + "/messages",
            self.api_key,
            json.dumps(body).encode(),
            request_timeout=self.request_timeout,
            conversation_deadline=deadline,
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
                "User-Agent": self.user_agent,
                **self.extra_headers,
            },
            record=record,
            validate=_validate_anthropic_payload,
        )
        texts = []
        calls = []
        for index, block in enumerate(payload.get("content", [])):
            if block.get("type") == "text":
                texts.append(block.get("text") or "")
            elif block.get("type") == "tool_use":
                calls.append(
                    {
                        "id": block.get("id") or f"anthropic-{index}",
                        "type": "function",
                        "function": {
                            "name": block.get("name"),
                            "arguments": _json_arguments(block.get("input") or {}),
                        },
                    }
                )
        return {"content": "".join(texts), "tool_calls": calls}

    def _gemini_contents(self, messages, state):
        contents = []
        names = state.setdefault("tool_names", {})
        for message in messages:
            role = message.get("role")
            if role == "system":
                continue
            if role == "user":
                contents.append(
                    {"role": "user", "parts": [{"text": str(message.get("content") or "")}]}
                )
            elif role == "assistant":
                replay = message.get("gemini_parts")
                if replay:
                    for call in message.get("tool_calls") or []:
                        names[call.get("id")] = (call.get("function") or {}).get("name")
                    contents.append(
                        {"role": "model", "parts": copy.deepcopy(replay)}
                    )
                    continue
                parts = []
                text = str(message.get("content") or "")
                if text:
                    parts.append({"text": text})
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    name = function.get("name")
                    names[call.get("id")] = name
                    original = call.get("gemini_part")
                    if original:
                        parts.append(copy.deepcopy(original))
                        continue
                    part = {
                        "functionCall": {
                            "name": name,
                            "args": json.loads(function.get("arguments") or "{}"),
                        }
                    }
                    if call.get("gemini_native_id"):
                        part["functionCall"]["id"] = call["gemini_native_id"]
                    parts.append(part)
                contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                call_id = message.get("tool_call_id")
                name = names.get(call_id)
                if not name:
                    raise ModelCallError(
                        "protocol", "Gemini tool result has no matching function call"
                    )
                function_response = {
                    "name": name,
                    "response": {"content": str(message.get("content") or "")},
                }
                native_id = state.get("tool_native_ids", {}).get(call_id)
                if native_id:
                    function_response["id"] = native_id
                response_part = {"functionResponse": function_response}
                if (
                    contents
                    and contents[-1]["role"] == "user"
                    and all("functionResponse" in part for part in contents[-1]["parts"])
                ):
                    contents[-1]["parts"].append(response_part)
                else:
                    contents.append({"role": "user", "parts": [response_part]})
        return contents

    def _chat_gemini(self, model, messages, state, deadline, record):
        body = {
            "contents": self._gemini_contents(messages, state),
            "systemInstruction": {"parts": [{"text": _messages_system(messages)}]},
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": tool["function"]["name"],
                            "description": tool["function"].get("description", ""),
                            "parametersJsonSchema": tool["function"]["parameters"],
                        }
                        for tool in getattr(self, "tools", [])
                    ]
                }
            ],
            "generationConfig": {"maxOutputTokens": self.max_output_tokens},
        }
        payload = request_json(
            self.base_url + f"/models/{model}:generateContent",
            self.api_key,
            json.dumps(body).encode(),
            request_timeout=self.request_timeout,
            conversation_deadline=deadline,
            headers={
                "x-goog-api-key": self.api_key,
                "User-Agent": self.user_agent,
                **self.extra_headers,
            },
            record=record,
            validate=_validate_gemini_payload,
        )
        candidate = (payload.get("candidates") or [{}])[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        texts = []
        calls = []
        for index, part in enumerate(parts):
            if "text" in part and not part.get("thought"):
                texts.append(part.get("text") or "")
            if "functionCall" in part:
                call = part["functionCall"]
                native_id = call.get("id")
                call_id = native_id or f"gemini-{state.get('turn', 0)}-{index}"
                state.setdefault("tool_names", {})[call_id] = call.get("name")
                if native_id:
                    state.setdefault("tool_native_ids", {})[call_id] = native_id
                normalized = {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": call.get("name"),
                        "arguments": _json_arguments(call.get("args") or {}),
                    },
                    "gemini_native_id": native_id,
                    "gemini_part": copy.deepcopy(part),
                }
                calls.append(normalized)
        state["turn"] = state.get("turn", 0) + 1
        return {
            "content": "".join(texts),
            "tool_calls": calls,
            "gemini_parts": copy.deepcopy(parts),
        }

    def probe_stream(self, model: str, tools: Sequence[Dict[str, Any]], system: str) -> str:
        if self.protocol == "openai-chat":
            return self._probe_openai_chat(model, tools, system)
        if self.protocol == "openai-responses":
            return self._probe_responses(model, tools, system)
        if self.protocol == "anthropic-messages":
            return self._probe_anthropic(model, tools, system)
        if self.protocol == "gemini-generate-content":
            return self._probe_gemini(model, tools, system)
        return f"unsupported protocol: {self.protocol}"

    def _stream_lines(self, url, body, headers):
        request = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json", **headers}
        )
        deadline = time.monotonic() + self.request_timeout
        with _open_url(request, deadline) as response:
            raw = _read_bounded(response, deadline)
        return [line.decode().strip() for line in raw.splitlines()]

    def _probe_openai_chat(self, model, tools, system):
        limit_key = (
            "max_completion_tokens"
            if self.provider_id == "openai"
            else "max_tokens"
        )
        body = json.dumps(
            {
                "model": model,
                "stream": True,
                limit_key: 512,
                "tools": tools,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": "Look up the ISS with the satellite search tool."},
                ],
            }
        ).encode()
        try:
            lines = self._stream_lines(
                self.base_url + "/chat/completions",
                body,
                {
                    "Authorization": "Bearer " + self.api_key,
                    "User-Agent": self.user_agent,
                    **({"x-opencode-session": self.session_id} if self.session_id else {}),
                    **self.extra_headers,
                },
            )
        except (OSError, RequestTimeout, ModelCallError) as exc:
            return f"error {exc!r}"[:80]
        events = [
            json.loads(line[5:])
            for line in lines
            if line.startswith("data:") and "[DONE]" not in line
        ]
        return judge_stream(events)

    def _probe_responses(self, model, tools, system):
        body = json.dumps(
            {
                "model": model,
                "stream": True,
                "instructions": system,
                "input": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_text",
                                "text": "Look up the ISS with the satellite search tool.",
                            }
                        ],
                    }
                ],
                "tools": [
                    {
                        "type": "function",
                        "name": tool["function"]["name"],
                        "description": tool["function"].get("description", ""),
                        "parameters": tool["function"]["parameters"],
                        "strict": False,
                    }
                    for tool in tools
                ],
            }
        ).encode()
        try:
            lines = self._stream_lines(
                self.base_url + "/responses",
                body,
                {
                    "Authorization": "Bearer " + self.api_key,
                    "User-Agent": self.user_agent,
                    **self.extra_headers,
                },
            )
        except (OSError, RequestTimeout, ModelCallError) as exc:
            return f"error {exc!r}"[:80]
        found_call = False
        for line in lines:
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:])
            except json.JSONDecodeError:
                continue
            item = event.get("item") or {}
            if event.get("type") == "response.output_item.added" and item.get("type") == "function_call":
                found_call = True
        return "ok" if found_call else "no tool call"

    def _probe_anthropic(self, model, tools, system):
        body = json.dumps(
            {
                "model": model,
                "max_tokens": 512,
                "stream": True,
                "system": system,
                "messages": [
                    {"role": "user", "content": "Look up the ISS with the satellite search tool."}
                ],
                "tools": [
                    {
                        "name": tool["function"]["name"],
                        "description": tool["function"].get("description", ""),
                        "input_schema": tool["function"]["parameters"],
                    }
                    for tool in tools
                ],
            }
        ).encode()
        try:
            lines = self._stream_lines(
                self.base_url + "/messages",
                body,
                {
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "User-Agent": self.user_agent,
                    **self.extra_headers,
                },
            )
        except (OSError, RequestTimeout, ModelCallError) as exc:
            return f"error {exc!r}"[:80]
        for line in lines:
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:])
            except json.JSONDecodeError:
                continue
            if event.get("type") == "content_block_start" and (
                event.get("content_block") or {}
            ).get("type") == "tool_use":
                return "ok"
        return "no tool call"

    def _probe_gemini(self, model, tools, system):
        body = json.dumps(
            {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [
                    {
                        "role": "user",
                        "parts": [{"text": "Look up the ISS with the satellite search tool."}],
                    }
                ],
                "tools": [
                    {
                        "functionDeclarations": [
                            {
                                "name": tool["function"]["name"],
                                "description": tool["function"].get("description", ""),
                                "parametersJsonSchema": tool["function"]["parameters"],
                            }
                            for tool in tools
                        ]
                    }
                ],
            }
        ).encode()
        try:
            lines = self._stream_lines(
                self.base_url + f"/models/{model}:streamGenerateContent?alt=sse",
                body,
                {
                    "x-goog-api-key": self.api_key,
                    "User-Agent": self.user_agent,
                    **self.extra_headers,
                },
            )
        except (OSError, RequestTimeout, ModelCallError) as exc:
            return f"error {exc!r}"[:80]
        for line in lines:
            if not line.startswith("data:"):
                continue
            try:
                chunk = json.loads(line[5:])
            except json.JSONDecodeError:
                continue
            parts = (
                ((chunk.get("candidates") or [{}])[0].get("content") or {}).get("parts")
                or []
            )
            if any("functionCall" in part for part in parts):
                return "ok"
        return "no tool call"
