"""The shared LibreChat config renders correctly for both stacks."""

import json
import os
import subprocess

import pytest
import yaml

from apps.librechat.tests.librechat_config import (
    DEPLOY_DOMAIN,
    MODES,
    RENDERER,
    REPO_ROOT,
    load_config,
    render_config,
)

CHATGPT_ENDPOINT = "ChatGPT Plan"
ENV_KEYS = {"mcpSettings", "mcpServers", "endpoints", "modelSpecs"}


def _run(*args, env=None):
    return subprocess.run(
        ["node", str(RENDERER), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _chatgpt_specs(config):
    return [
        spec
        for spec in config["modelSpecs"]["list"]
        if spec["preset"]["endpoint"] == CHATGPT_ENDPOINT
    ]


def _common_specs(config):
    return [
        spec
        for spec in config["modelSpecs"]["list"]
        if spec["preset"]["endpoint"] != CHATGPT_ENDPOINT
    ]


def _common_endpoints(config):
    return [
        endpoint
        for endpoint in config["endpoints"]["custom"]
        if endpoint["name"] != CHATGPT_ENDPOINT
    ]


def test_both_modes_render_without_markers():
    for mode in MODES:
        config = load_config(mode)
        text = render_config(mode, DEPLOY_DOMAIN if mode == "deploy" else None)
        assert config["version"] == "1.3.13"
        assert "@@" not in text


def test_development_uses_the_internal_mcp_server_without_oauth():
    dev = load_config("dev")
    assert dev["mcpSettings"]["allowedDomains"] == ["mcp-server"]
    server = dev["mcpServers"]["tatc"]
    assert server["url"] == "http://mcp-server:8000/mcp"
    assert "requiresOAuth" not in server


def test_deployment_uses_the_public_mcp_host_with_oauth():
    deploy = load_config("deploy")
    assert deploy["mcpSettings"]["allowedDomains"] == [f"mcp.{DEPLOY_DOMAIN}"]
    server = deploy["mcpServers"]["tatc"]
    assert server["url"] == f"https://mcp.{DEPLOY_DOMAIN}/mcp"
    assert server["requiresOAuth"] is True


def test_chatgpt_plan_is_development_only():
    dev = load_config("dev")
    deploy = load_config("deploy")
    dev_endpoints = [endpoint["name"] for endpoint in dev["endpoints"]["custom"]]
    deploy_endpoints = [endpoint["name"] for endpoint in deploy["endpoints"]["custom"]]
    assert CHATGPT_ENDPOINT in dev_endpoints
    assert CHATGPT_ENDPOINT not in deploy_endpoints
    assert _chatgpt_specs(dev)
    assert _chatgpt_specs(deploy) == []


def test_common_providers_and_models_match_in_order():
    dev = load_config("dev")
    deploy = load_config("deploy")
    for key in dev:
        if key in ENV_KEYS:
            continue
        assert dev[key] == deploy[key], key
    assert _common_endpoints(dev) == _common_endpoints(deploy)
    assert _common_specs(dev) == _common_specs(deploy)


def test_deploy_domain_can_come_from_the_environment():
    env = {**os.environ, "DOMAIN": DEPLOY_DOMAIN}
    result = _run("deploy", env=env)
    assert result.returncode == 0, result.stderr
    assert f"mcp.{DEPLOY_DOMAIN}" in result.stdout


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("staging",),
        ("deploy",),
        ("deploy", "--domain", "not a domain"),
        ("deploy", "--domain", "https://mcp.example.test"),
        ("dev", "--unknown"),
    ],
)
def test_invalid_renderer_input_fails(args):
    env = {key: value for key, value in os.environ.items() if key != "DOMAIN"}
    result = _run(*args, env=env)
    assert result.returncode != 0
    assert result.stderr.strip()


def _compose_environment(mode):
    compose = yaml.safe_load((REPO_ROOT / f"docker-compose.{mode}.yml").read_text())
    environment = compose["services"]["librechat"]["environment"]
    if isinstance(environment, list):
        return dict(item.split("=", 1) for item in environment)
    return environment


@pytest.mark.parametrize("mode", MODES)
def test_configured_providers_follow_catalog_and_keep_credentials_isolated(mode):
    models = json.loads((REPO_ROOT / "config/models.json").read_text())["models"]
    providers = json.loads((REPO_ROOT / "config/providers.json").read_text())[
        "providers"
    ]
    config = load_config(mode)
    assert "__DOMAIN__" not in render_config(
        mode, DEPLOY_DOMAIN if mode == "deploy" else None
    )

    active = {
        provider_id: settings
        for provider_id, settings in providers.items()
        if settings["librechat_endpoint"]
        and (mode == "dev" or not settings["local_only"])
    }
    endpoints = {
        endpoint["name"]: endpoint for endpoint in config["endpoints"]["custom"]
    }
    assert set(endpoints) == {
        settings["librechat_endpoint"]
        for settings in active.values()
        if settings["kind"] == "custom"
    }
    expected_models = [model for model in models if model["provider"] in active]
    expected_specs = []
    for model in expected_models:
        spec = model["ui"]["model_spec"]
        preset = spec.get("preset", {})
        derived = {"endpoint": providers[model["provider"]]["librechat_endpoint"],
                   "model": model["id"]}
        if model["context_window"] is not None:
            derived["maxContextTokens"] = model["context_window"]
        assert all(key not in derived or value != derived[key] for key, value in preset.items())
        expected_specs.append({**spec, "preset": {**derived, **preset}})
    assert config["modelSpecs"]["list"] == expected_specs
    assert len({(model["provider"], model["id"]) for model in models}) == len(models)

    environment = _compose_environment(mode)
    for provider_id, settings in active.items():
        endpoint_name = settings["librechat_endpoint"]
        provider_models = [
            model for model in expected_models if model["provider"] == provider_id
        ]
        assert provider_models, provider_id
        model_ids = [model["id"] for model in provider_models]

        if settings["kind"] == "builtin":
            assert endpoint_name in config["endpoints"]
            key = "GOOGLE_KEY" if provider_id == "google" else settings["api_key_env"]
            assert environment[key] == "user_provided"
        else:
            endpoint = endpoints[endpoint_name]
            assert endpoint["models"] == {"default": model_ids, "fetch": False}
            for setting, env_key in (
                ("baseURL", "base_url_env"),
                ("apiKey", "api_key_env"),
            ):
                if settings["base_url_env"]:
                    assert endpoint[setting] == "${" + settings[env_key] + "}"
                elif setting == "apiKey":
                    assert endpoint[setting] == "user_provided"
            if provider_id in {"opencode", "opencode-go"}:
                expected_url = {
                    "opencode": "https://opencode.ai/inference/openai/v1",
                    "opencode-go": "https://opencode.ai/inference/go/openai/v1",
                }[provider_id]
                assert endpoint["baseURL"] == expected_url
                assert endpoint["titleConvo"] is True
                assert endpoint["titleModel"] in model_ids
                assert endpoint["headers"]["x-opencode-session"] == (
                    "{{LIBRECHAT_USER_ID}}-{{LIBRECHAT_BODY_CONVERSATIONID}}"
                )
            elif not settings["base_url_env"]:
                assert endpoint["baseURL"] == settings["base_url"]

        for model in provider_models:
            spec = expected_specs[expected_models.index(model)]
            preset = spec["preset"]
            assert (preset["endpoint"], preset["model"]) == (endpoint_name, model["id"])
            assert model["supports_tools"]
            assert spec["mcpServers"] == ["tatc"]
            if provider_id in {"voyager", "createai"}:
                # LibreChat's fallback window is too small for the tools and a prompt.
                assert preset["maxContextTokens"] >= 100_000
            if provider_id in {"opencode", "opencode-go"}:
                assert spec["group"] == endpoint_name
                assert preset["maxContextTokens"] == model["context_window"]
            if provider_id == "openai":
                assert preset.get("useResponsesApi", False) == (
                    model["protocol"] == "openai-responses"
                )

    assert config["endpoints"]["anthropic"]["titleModel"] == "claude-haiku-5-5"


def test_renderer_preserves_overrides_and_omits_null_context(tmp_path):
    providers = json.loads((REPO_ROOT / "config/providers.json").read_text())
    models = json.loads((REPO_ROOT / "config/models.json").read_text())
    first, second = models["models"][:2]
    first["context_window"] = None
    first["ui"]["model_spec"]["preset"] = {"temperature": 0.3}
    second["ui"]["model_spec"]["preset"] = {"maxContextTokens": 12345}
    (tmp_path / "providers.json").write_text(json.dumps(providers))
    (tmp_path / "models.json").write_text(json.dumps(models))
    result = _run("dev", env={**os.environ, "TATC_CATALOG_DIR": str(tmp_path)})
    assert result.returncode == 0, result.stderr
    specs = yaml.safe_load(result.stdout)["modelSpecs"]["list"]
    assert specs[0]["preset"] == {"endpoint": providers["providers"][first["provider"]]["librechat_endpoint"], "model": first["id"], "temperature": 0.3}
    assert specs[1]["preset"]["maxContextTokens"] == 12345


@pytest.mark.parametrize("invalid", ["provider", "endpoint", "spec", "preset", "context"])
def test_renderer_rejects_invalid_catalog(tmp_path, invalid):
    providers = json.loads((REPO_ROOT / "config/providers.json").read_text())
    models = json.loads((REPO_ROOT / "config/models.json").read_text())
    model = models["models"][0]
    if invalid == "provider":
        model["provider"] = "unknown"
    elif invalid == "endpoint":
        providers["providers"][model["provider"]]["librechat_endpoint"] = " "
    elif invalid == "spec":
        model["ui"]["model_spec"] = []
    elif invalid == "preset":
        model["ui"]["model_spec"]["preset"] = []
    else:
        model["context_window"] = 0
    (tmp_path / "providers.json").write_text(json.dumps(providers))
    (tmp_path / "models.json").write_text(json.dumps(models))
    result = _run("dev", env={**os.environ, "TATC_CATALOG_DIR": str(tmp_path)})
    assert result.returncode != 0
    assert "render-config:" in result.stderr


def test_builtin_model_env_values_come_from_the_catalog():
    models = json.loads((REPO_ROOT / "config/models.json").read_text())["models"]
    providers = json.loads((REPO_ROOT / "config/providers.json").read_text())[
        "providers"
    ]
    result = _run("env")
    assert result.returncode == 0, result.stderr
    expected_exports = []
    for provider_id, settings in providers.items():
        if env_name := settings.get("models_env"):
            model_ids = ",".join(
                model["id"] for model in models if model["provider"] == provider_id
            )
            expected_exports.append(f"export {env_name}='{model_ids}'")
    assert result.stdout.splitlines() == expected_exports
