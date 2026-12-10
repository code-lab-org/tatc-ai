"""Offline protocol and provider-selection checks for the eval model client."""

import json
from http.server import BaseHTTPRequestHandler
from time import monotonic
from types import SimpleNamespace

import pytest

from eval import model_client
from eval.model_client import ModelCallError, ModelClient
from tests.eval.test_eval_harness import LocalHTTPServer


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        self.server.requests.append(
            {"path": self.path, "body": json.loads(body), "headers": {key.lower(): value for key, value in self.headers.items()}}
        )
        status, payload, content_type = self.server.behavior(
            self.path, json.loads(body), len(self.server.requests)
        )
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class _Server(LocalHTTPServer):
    def __init__(self, behavior):
        super().__init__(_Handler, behavior=behavior, requests=[])

    @property
    def requests(self):
        return self.httpd.requests


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup_mcp_tatc",
            "description": "Look up one satellite.",
            "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
        },
    }
]


def _client(server, protocol, provider_id="voyager"):
    return ModelClient(
        provider_id,
        {"max_output_tokens": 8192},
        server.base_url,
        "test-key",
        protocol,
        request_timeout=2.0,
        conversation_timeout=5.0,
        user_agent="tatc-ai-eval/1.0",
    )


def _messages():
    return [
        {"role": "system", "content": "Use tools."},
        {"role": "user", "content": "Look up ISS."},
    ]


def _tool_round_trip(server, protocol):
    if protocol == "openai-chat":
        def behavior(_path, body, attempt):
            if attempt == 1:
                assert body["tools"][0]["function"]["name"] == "lookup_mcp_tatc"
                return 200, {
                    "id": "chat-1",
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "type": "function",
                                        "function": {
                                            "name": "lookup_mcp_tatc",
                                            "arguments": '{"name":"ISS"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                }, "application/json"
            assert body["messages"][-1]["role"] == "tool"
            assert "Error: not found" in body["messages"][-1]["content"]
            return 200, {
                "id": "chat-2",
                "choices": [{"message": {"role": "assistant", "content": "done"}}],
            }, "application/json"
    elif protocol == "openai-responses":
        def behavior(_path, body, attempt):
            if attempt == 1:
                assert body["tools"][0]["strict"] is False
                return 200, {
                    "id": "resp-1",
                    "output": [
                        {
                            "type": "function_call",
                            "call_id": "call-1",
                            "name": "lookup_mcp_tatc",
                            "arguments": '{"name":"ISS"}',
                        }
                    ],
                }, "application/json"
            assert body["previous_response_id"] == "resp-1"
            assert body["instructions"] == "Use tools."
            assert body["tools"][0]["strict"] is False
            assert body["input"][0]["type"] == "function_call_output"
            assert "Error: not found" in body["input"][0]["output"]
            return 200, {
                "id": "resp-2",
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "done"}],
                    }
                ],
            }, "application/json"
    elif protocol == "anthropic-messages":
        def behavior(_path, body, attempt):
            if attempt == 1:
                return 200, {
                    "id": "msg-1",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu-1",
                            "name": "lookup_mcp_tatc",
                            "input": {"name": "ISS"},
                        }
                    ],
                }, "application/json"
            assert body["messages"][-1]["content"][0]["type"] == "tool_result"
            assert body["messages"][-1]["content"][0]["is_error"] is True
            return 200, {
                "id": "msg-2",
                "content": [{"type": "text", "text": "done"}],
            }, "application/json"
    elif protocol == "gemini-generate-content":
        def behavior(_path, body, attempt):
            if attempt == 1:
                return 200, {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "lookup_mcp_tatc",
                                            "args": {"name": "ISS"},
                                            "id": "gemini-native-1",
                                        },
                                        "thoughtSignature": "sig-1",
                                    }
                                ]
                            }
                        }
                    ]
                }, "application/json"
            part = body["contents"][-1]["parts"][0]
            assert part["functionResponse"]["name"] == "lookup_mcp_tatc"
            assert part["functionResponse"]["id"] == "gemini-native-1"
            assert "Error: not found" in part["functionResponse"]["response"]["content"]
            model_parts = body["contents"][-2]["parts"]
            assert model_parts[0]["functionCall"]["id"] == "gemini-native-1"
            assert model_parts[0]["thoughtSignature"] == "sig-1"
            assert (
                body["tools"][0]["functionDeclarations"][0]["parametersJsonSchema"]
                == TOOLS[0]["function"]["parameters"]
            )
            return 200, {
                "candidates": [{"content": {"parts": [{"text": "done"}]}}]
            }, "application/json"
    else:
        raise AssertionError(protocol)

    server.httpd.behavior = behavior
    client = _client(server, protocol)
    client.tools = TOOLS
    state = {}
    first = client.chat(
        "test-model", _messages(), state=state, deadline=monotonic() + 5
    )
    assert first["tool_calls"][0]["function"]["name"] == "lookup_mcp_tatc"
    call = first["tool_calls"][0]
    messages = _messages() + [
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {
            "role": "tool",
            "tool_call_id": call["id"],
            "content": "Error: not found",
        },
    ]
    second = client.chat(
        "test-model", messages, state=state, deadline=monotonic() + 5
    )
    assert second["content"] == "done"
    assert len(server.requests) == 2
    headers = server.requests[0]["headers"]
    if protocol in ("openai-chat", "openai-responses"):
        assert headers["authorization"] == "Bearer test-key"
    elif protocol == "anthropic-messages":
        assert headers["x-api-key"] == "test-key"
    else:
        assert headers["x-goog-api-key"] == "test-key"
        assert "test-key" not in server.requests[0]["path"]


@pytest.mark.parametrize(
    "protocol",
    [
        "openai-chat",
        "openai-responses",
        "anthropic-messages",
        "gemini-generate-content",
    ],
)
def test_multi_turn_tool_round_trip_per_protocol(protocol):
    server = _Server(lambda *_args: (500, {"error": "unset"}, "application/json"))
    try:
        _tool_round_trip(server, protocol)
    finally:
        server.close()


def test_unsupported_protocol_fails_instead_of_falling_back():
    client = _client(SimpleNamespace(base_url="http://127.0.0.1:1"), "openai-chat")
    client.protocol = "not-a-protocol"
    with pytest.raises(ModelCallError, match="unsupported protocol"):
        client.chat("model", _messages(), state={}, deadline=0)


def test_protocol_override_is_validated_against_the_provider():
    with pytest.raises(ValueError, match="does not support protocol"):
        model_client.resolve_protocol(
            "anthropic", {"protocol": "anthropic-messages"}, "claude", "openai-chat"
        )
    assert (
        model_client.resolve_protocol(
            "openai", {"protocol": "openai-responses", "compatible_protocols": ["openai-responses", "openai-chat"]},
            "gpt-6-astra",
            "openai-chat",
        )
        == "openai-chat"
    )


def test_explicit_google_key_override_does_not_fall_back_to_alias(monkeypatch, tmp_path):
    monkeypatch.setattr(model_client, "ENV_FILE", tmp_path / "missing.env")
    monkeypatch.delenv("EXPECTED_PROJECT_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_KEY", "other-project-key")
    args = SimpleNamespace(api_key_env="EXPECTED_PROJECT_KEY")
    provider = {"api_key_env": "GOOGLE_API_KEY", "api_key_env_aliases": ["GOOGLE_KEY"]}
    with pytest.raises(ValueError, match="EXPECTED_PROJECT_KEY"):
        model_client._provider_api_key("google", provider, args)


def test_catalog_has_every_existing_provider_and_model():
    providers, models = model_client.load_catalog()
    assert set(providers) == {
        "voyager", "createai", "opencode", "opencode-go", "openai",
        "anthropic", "google", "openrouter", "custom", "chatgpt-plan",
    }
    assert {model["provider"] for model in models} == set(providers) - {"custom"}
    assert len({(model["provider"], model["id"]) for model in models}) == len(models)
    assert all(
        model["protocol"] in model_client.SUPPORTED_PROTOCOLS
        for model in models
        if model["eval_capable"]
    )
    assert providers["chatgpt-plan"]["local_only"] is True
    assert providers["chatgpt-plan"]["eval_capable"] is False
    assert all(
        model["provider"] != "chatgpt-plan" or model["eval_capable"] is False
        for model in models
    )


def test_selection_requires_provider_and_matching_configured_model(monkeypatch, tmp_path):
    monkeypatch.setattr(model_client, "ENV_FILE", tmp_path / "missing.env")
    monkeypatch.delenv("EVAL_PROVIDER", raising=False)
    monkeypatch.delenv("EVAL_MODEL", raising=False)
    with pytest.raises(ValueError, match="No eval provider selected"):
        model_client.resolve_provider(SimpleNamespace(provider=None))

    monkeypatch.setenv("EVAL_PROVIDER", "voyager")
    monkeypatch.setenv("EVAL_MODEL", "glm-5-3")
    with pytest.raises(ValueError, match="configured for provider"):
        model_client.select_models(
            SimpleNamespace(provider="openai", models=None, all_models=False), "openai"
        )

    args = SimpleNamespace(provider="voyager", models=["uncatalogued-model"], all_models=False)
    assert model_client.select_models(args, "voyager") == ["uncatalogued-model"]


def test_all_models_uses_the_selected_provider_catalog():
    args = SimpleNamespace(provider="voyager", models=None, all_models=True)
    models = model_client.select_models(args, "voyager")
    assert models == ["glm-5-3", "glm-5-3-flash", "deepseek-v4-1-flash", "mimo-v2-6-flash", "qwen38-27b"]
    with pytest.raises(ValueError, match="no curated eval-capable models"):
        model_client.select_models(
            SimpleNamespace(provider="custom", models=None, all_models=True), "custom"
        )


def test_generic_request_json_retries_503_and_does_not_retry_400():
    def behavior(_path, _body, attempt):
        if attempt == 1:
            return 503, {"error": "busy"}, "application/json"
        return 200, {"ok": True}, "application/json"

    server = _Server(behavior)
    try:
        payload = model_client.request_json(
            server.base_url + "/responses",
            "key",
            b"{}",
            request_timeout=2,
            conversation_deadline=monotonic() + 5,
            headers={"Authorization": "Bearer key"},
        )
        assert payload == {"ok": True}
        assert len(server.requests) == 2
    finally:
        server.close()

    server = _Server(lambda *_args: (400, {"error": "bad"}, "application/json"))
    try:
        with pytest.raises(ModelCallError) as error:
            model_client.request_json(
                server.base_url + "/messages",
                "key",
                b"{}",
                request_timeout=2,
                conversation_deadline=monotonic() + 5,
                headers={"x-api-key": "key"},
            )
        assert error.value.category == "http_400"
        assert len(server.requests) == 1
    finally:
        server.close()


@pytest.mark.parametrize(
    ("protocol", "event"),
    [
        (
            "openai-chat",
            b'data: {"choices":[{"delta":{"role":"assistant","tool_calls":[{}]}}]}\n\n',
        ),
        (
            "openai-responses",
            b'data: {"type":"response.output_item.added","item":{"type":"function_call"}}\n\n',
        ),
        (
            "anthropic-messages",
            b'data: {"type":"content_block_start","content_block":{"type":"tool_use"}}\n\n',
        ),
        (
            "gemini-generate-content",
            b'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"x"}}]}}]}\n\n',
        ),
    ],
)
def test_streaming_probe_reports_tool_call_per_protocol(protocol, event):
    server = _Server(lambda *_args: (200, event, "text/event-stream"))
    try:
        client = _client(server, protocol)
        assert client.probe_stream("model", TOOLS, "Use tools.") == "ok"
    finally:
        server.close()


def test_gemini_parallel_calls_group_results_and_preserve_native_parts():
    def behavior(_path, _body, attempt):
        if attempt == 1:
            return 200, {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "lookup_mcp_tatc",
                                        "args": {"name": "ISS"},
                                        "id": "native-1",
                                    },
                                    "thoughtSignature": "sig-1",
                                },
                                {
                                    "functionCall": {
                                        "name": "lookup_mcp_tatc",
                                        "args": {"name": "Terra"},
                                    }
                                },
                            ]
                        }
                    }
                ]
            }, "application/json"
        assert "contents" in _body
        return 200, {"candidates": [{"content": {"parts": [{"text": "done"}]}}]}, "application/json"

    server = _Server(behavior)
    try:
        client = _client(server, "gemini-generate-content")
        client.tools = TOOLS
        state = {}
        first = client.chat(
            "test-model", _messages(), state=state,
            deadline=monotonic() + 5,
        )
        calls = first["tool_calls"]
        assert [call["id"] for call in calls] == ["native-1", "gemini-0-1"]
        messages = _messages() + [
            {"role": "assistant", "content": "", "tool_calls": calls},
            {"role": "tool", "tool_call_id": calls[0]["id"], "content": "first"},
            {"role": "tool", "tool_call_id": calls[1]["id"], "content": "second"},
        ]
        client.chat(
            "test-model", messages, state=state,
            deadline=monotonic() + 5,
        )
        body = server.requests[-1]["body"]
        model_parts = body["contents"][-2]["parts"]
        assert model_parts[0]["functionCall"]["id"] == "native-1"
        assert "id" not in model_parts[1]["functionCall"]
        assert model_parts[0]["thoughtSignature"] == "sig-1"
        result_parts = body["contents"][-1]["parts"]
        assert body["contents"][-1]["role"] == "user"
        assert len(result_parts) == 2
        assert result_parts[0]["functionResponse"]["id"] == "native-1"
        assert "id" not in result_parts[1]["functionResponse"]
    finally:
        server.close()


def test_cross_origin_redirect_is_rejected():
    import urllib.request

    request = urllib.request.Request("https://a.example/v1/messages")
    handler = model_client._SafeRedirectHandler()
    with pytest.raises(ModelCallError, match="cross-origin redirect"):
        handler.redirect_request(
            request, None, 302, "Found", {}, "https://b.example/v1/messages"
        )


def test_gemini_signed_text_parts_replay_in_order_without_scoring_thoughts():
    original_parts = [
        {"text": "private thought", "thought": True, "thoughtSignature": "thought-sig"},
        {
            "functionCall": {"name": "lookup_mcp_tatc", "args": {"name": "ISS"}, "id": "native-1"},
            "thoughtSignature": "sig-1",
        },
        {"text": "answer text", "thoughtSignature": "text-sig"},
    ]

    def behavior(_path, body, attempt):
        if attempt == 1:
            return 200, {"candidates": [{"content": {"parts": original_parts}}]}, "application/json"
        assert body["contents"][-2]["parts"] == original_parts
        return 200, {"candidates": [{"content": {"parts": [{"text": "done"}]}}]}, "application/json"

    server = _Server(behavior)
    try:
        client = _client(server, "gemini-generate-content")
        client.tools = TOOLS
        state = {}
        first = client.chat(
            "test-model", _messages(), state=state,
            deadline=monotonic() + 5,
        )
        assert first["content"] == "answer text"
        assert first["gemini_parts"] == original_parts
        messages = _messages() + [
            {
                "role": "assistant",
                "content": first["content"],
                "tool_calls": first["tool_calls"],
                "gemini_parts": first["gemini_parts"],
            },
            {"role": "tool", "tool_call_id": "native-1", "content": "result"},
        ]
        second = client.chat(
            "test-model", messages, state=state,
            deadline=monotonic() + 5,
        )
        assert second["content"] == "done"
    finally:
        server.close()


def test_responses_streaming_probe_disables_strict_tool_schemas():
    def behavior(_path, body, _attempt):
        if body.get("stream"):
            assert body["tools"][0]["strict"] is False
            return 200, b'data: {"type":"response.output_item.added","item":{"type":"function_call"}}\n\n', "text/event-stream"
        raise AssertionError("unexpected non-stream request")

    server = _Server(behavior)
    try:
        client = _client(server, "openai-responses")
        assert client.probe_stream("model", TOOLS, "Use tools.") == "ok"
    finally:
        server.close()



def test_responses_provider_failure_is_not_scored_as_an_answer():
    server = _Server(
        lambda *_args: (
            200,
            {"id": "resp-failed", "status": "failed", "error": {"code": "server_error"}},
            "application/json",
        )
    )
    try:
        client = _client(server, "openai-responses")
        state = {}
        with pytest.raises(ModelCallError) as error:
            client.chat(
                "test-model", _messages(), state=state,
                deadline=monotonic() + 5,
            )
        assert error.value.category == "provider_error"
        assert "server_error" in str(error.value)
        assert state == {}
    finally:
        server.close()


def test_openrouter_reasoning_details_survive_tool_turns():
    from eval import run_eval

    reasoning = [{"type": "reasoning.text", "text": "keep this"}]

    class FakeClient:
        def __init__(self):
            self.calls = 0
            self.seen = []

        def chat(self, _model, messages, **_kwargs):
            self.calls += 1
            self.seen.append(messages)
            if self.calls == 1:
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                    "reasoning_details": reasoning,
                }
            assert messages[-2]["reasoning_details"] == reasoning
            return {"content": "done"}

    harness = object.__new__(run_eval.Harness)
    harness.tool_names = ["lookup"]
    harness.system = "system"
    harness.conversation_timeout = 5
    harness.client = FakeClient()
    harness.call_tool = lambda *_args, **_kwargs: (False, "{}")
    trace = harness.converse("model", "prompt")
    assert trace.stop == "answered"
    assert trace.final == "done"


def test_direct_openai_chat_uses_max_completion_tokens():
    def behavior(_path, body, _attempt):
        assert body["max_completion_tokens"] == 8192
        assert "max_tokens" not in body
        return 200, {
            "id": "chat-1",
            "choices": [{"message": {"role": "assistant", "content": "done"}}],
        }, "application/json"

    server = _Server(behavior)
    try:
        client = _client(server, "openai-chat", provider_id="openai")
        client.tools = TOOLS
        result = client.chat(
            "o4-mini", _messages(), state={},
            deadline=monotonic() + 5,
        )
        assert result["content"] == "done"
    finally:
        server.close()


@pytest.mark.parametrize(
    ("protocol", "payload"),
    [
        pytest.param(
            "openai-responses",
            {
                "id": "resp-incomplete",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
            id="responses-empty",
        ),
        pytest.param(
            "openai-responses",
            {
                "id": "resp-incomplete",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [
                    {
                        "type": "function_call",
                        "call_id": "call-1",
                        "name": "lookup_mcp_tatc",
                        "arguments": '{"name":"ISS"}',
                    }
                ],
            },
            id="responses-tool-call",
        ),
        pytest.param(
            "anthropic-messages",
            {
                "id": "msg-cut",
                "stop_reason": "max_tokens",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu-1",
                        "name": "lookup_mcp_tatc",
                        "input": {"name": "ISS"},
                    }
                ],
            },
            id="anthropic-tool-call",
        ),
        pytest.param(
            "gemini-generate-content",
            {
                "candidates": [
                    {
                        "finishReason": "MAX_TOKENS",
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {
                                        "name": "lookup_mcp_tatc",
                                        "args": {"name": "ISS"},
                                    }
                                }
                            ]
                        },
                    }
                ]
            },
            id="gemini-tool-call",
        ),
        pytest.param(
            "openai-chat",
            {
                "id": "chat-cut",
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {
                                        "name": "lookup_mcp_tatc",
                                        "arguments": "{}",
                                    },
                                }
                            ],
                        },
                    }
                ],
            },
            id="chat-tool-call",
        ),
    ],
)
def test_truncated_turn_is_logged_as_incomplete(protocol, payload):
    server = _Server(lambda *_args: (200, payload, "application/json"))
    try:
        client = _client(server, protocol)
        client.tools = TOOLS
        state = {}
        records = []
        with pytest.raises(ModelCallError) as error:
            client.chat(
                "test-model",
                _messages(),
                state=state,
                deadline=monotonic() + 5,
                record=lambda **row: records.append(row),
            )
        assert error.value.category == "incomplete"
        assert records and records[-1]["error_category"] == "incomplete"
        if protocol == "openai-responses":
            assert state == {}
            assert "max_output_tokens" in str(error.value)
    finally:
        server.close()


@pytest.mark.parametrize(
    ("payload", "category"),
    [
        (
            {
                "error": {"code": "upstream_error"},
                "choices": [
                    {
                        "finish_reason": "error",
                        "message": {
                            "role": "assistant",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "type": "function",
                                    "function": {"name": "lookup_mcp_tatc", "arguments": "{}"},
                                }
                            ],
                        },
                        "error": {"code": "upstream_error"},
                    }
                ],
            },
            "provider_error",
        ),
        (
            {"choices": [{"finish_reason": "stop"}]},
            "protocol",
        ),
    ],
)
def test_chat_protocol_failures_are_logged_before_scoring(payload, category):
    server = _Server(lambda *_args: (200, payload, "application/json"))
    try:
        client = _client(server, "openai-chat")
        client.tools = TOOLS
        records = []
        with pytest.raises(ModelCallError) as error:
            client.chat(
                "test-model", _messages(), state={},
                deadline=monotonic() + 5,
                record=lambda **row: records.append(row),
            )
        assert error.value.category == category
        assert records and records[-1]["error_category"] == category
    finally:
        server.close()


@pytest.mark.parametrize("error", ["upstream_error", {"code": "upstream_error"}])
def test_chat_string_errors_are_logged_as_provider_errors(error):
    payload = {"error": error, "choices": []}
    server = _Server(lambda *_args: (200, payload, "application/json"))
    try:
        client = _client(server, "openai-chat")
        records = []
        with pytest.raises(ModelCallError) as caught:
            client.chat(
                "model", _messages(), state={},
                deadline=monotonic() + 5,
                record=lambda **row: records.append(row),
            )
        assert caught.value.category == "provider_error"
        assert records and records[-1]["error_category"] == "provider_error"
    finally:
        server.close()


def test_chat_malformed_tool_call_batch_fails_before_dispatch():
    payload = {
        "id": "chat-1",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-1",
                            "type": "function",
                            "function": {"name": "lookup_mcp_tatc", "arguments": "{}"},
                        },
                        {"id": "call-2", "type": "function", "function": None},
                    ],
                },
            }
        ],
    }
    server = _Server(lambda *_args: (200, payload, "application/json"))
    try:
        client = _client(server, "openai-chat")
        records = []
        with pytest.raises(ModelCallError) as caught:
            client.chat(
                "model", _messages(), state={},
                deadline=monotonic() + 5,
                record=lambda **row: records.append(row),
            )
        assert caught.value.category == "protocol"
        assert records and records[-1]["error_category"] == "protocol"
    finally:
        server.close()


@pytest.mark.parametrize("arguments", [None, 7])
def test_chat_missing_or_nonstring_arguments_fail_before_dispatch(arguments):
    payload = {
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "tool_calls": [{
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup_mcp_tatc", "arguments": arguments},
                }],
            },
        }]
    }
    server = _Server(lambda *_args: (200, payload, "application/json"))
    try:
        client = _client(server, "openai-chat")
        records = []
        with pytest.raises(ModelCallError) as caught:
            client.chat(
                "model", _messages(), state={},
                deadline=monotonic() + 5,
                record=lambda **row: records.append(row),
            )
        assert caught.value.category == "protocol"
        assert records and records[-1]["error_category"] == "protocol"
    finally:
        server.close()


def test_chat_empty_arguments_reach_the_invalid_json_path():
    from eval import run_eval

    payload = {
        "choices": [{
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "tool_calls": [{
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "lookup_mcp_tatc", "arguments": ""},
                }],
            },
        }]
    }
    server = _Server(lambda *_args: (200, payload, "application/json"))
    try:
        client = _client(server, "openai-chat")
        message = client.chat(
            "model", _messages(), state={},
            deadline=monotonic() + 5,
        )
        harness = object.__new__(run_eval.Harness)
        harness.tool_names = ["lookup"]
        harness.system = "system"
        harness.conversation_timeout = 5
        harness.chat = lambda *_args, **_kwargs: message
        harness.call_tool = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("empty arguments must not dispatch")
        )
        trace = harness.converse("model", "prompt")
        assert trace.calls and trace.calls[0].error is True
        assert "not valid JSON" in trace.calls[0].text
    finally:
        server.close()


@pytest.mark.parametrize(
    ("protocol", "payload"),
    [
        (
            "gemini-generate-content",
            {
                "candidates": [{
                    "finishReason": "MALFORMED_FUNCTION_CALL",
                    "content": {"parts": [{"text": ""}]},
                }]
            },
        ),
        (
            "openai-responses",
            {
                "id": "resp-cancelled",
                "status": "cancelled",
                "output": [],
            },
        ),
    ],
)
def test_failed_terminal_turn_after_successful_tool_turn_is_not_answered(protocol, payload):
    if protocol == "gemini-generate-content":
        first = {
            "candidates": [{
                "content": {"parts": [{
                    "functionCall": {"name": "lookup_mcp_tatc", "args": {}, "id": "n1"}
                }]}
            }]
        }
    else:
        first = {
            "id": "resp-1",
            "output": [{
                "type": "function_call",
                "call_id": "call-1",
                "name": "lookup_mcp_tatc",
                "arguments": "{}",
            }],
        }
    server = _Server(
        lambda _path, _body, attempt: (
            200,
            first if attempt == 1 else payload,
            "application/json",
        )
    )
    try:
        client = _client(server, protocol)
        state = {}
        message = client.chat(
            "model", _messages(), state=state,
            deadline=monotonic() + 5,
        )
        messages = _messages() + [
            {"role": "assistant", "content": "", "tool_calls": message["tool_calls"]},
            {
                "role": "tool",
                "tool_call_id": message["tool_calls"][0]["id"],
                "content": "{}",
            },
        ]
        with pytest.raises(ModelCallError) as caught:
            client.chat(
                "model", messages, state=state,
                deadline=monotonic() + 5,
            )
        assert caught.value.category == "provider_error"
    finally:
        server.close()
