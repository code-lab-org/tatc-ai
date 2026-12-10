"""Check the deployed OIDC wiring without starting Dex or importing the server."""

import ast
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _check_deployment_oidc(root):
    domain = "oidc.example.test"
    script = (root / "config/dex/start-dex.sh").read_text()
    match = re.search(r"<<CONFIG\n(.*?)^CONFIG$", script, re.M | re.S)
    assert match, "Dex config heredoc not found"
    dex = yaml.safe_load(match.group(1).replace("${DOMAIN}", domain))
    compose = (root / "docker-compose.deploy.yml").read_text()
    services = yaml.safe_load(compose.replace("${DOMAIN}", domain))["services"]
    dex_env = services["dex"]["environment"]
    chat = services["librechat"]["environment"]
    mcp = services["mcp-server"]["environment"]
    clients = {client["id"]: client for client in dex["staticClients"]}
    assert dex["issuer"] == chat["OPENID_ISSUER"] == mcp["MCP_OIDC_ISSUER_URL"]
    chat_id, mcp_id = chat["OPENID_CLIENT_ID"], mcp["MCP_OIDC_CLIENT_ID"]
    assert chat_id != mcp_id
    assert chat_id in clients and mcp_id in clients
    assert chat["DOMAIN_CLIENT"] == chat["DOMAIN_SERVER"]
    assert clients[chat_id]["redirectURIs"] == [
        chat["DOMAIN_SERVER"] + chat["OPENID_CALLBACK_URL"]
    ]

    tree = ast.parse((root / "apps/mcp-server/src/server.py").read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_build_auth"
    )
    issuer_value = next(
        node.value
        for node in function.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "issuer_url"
            for target in node.targets
        )
    )
    expected_issuer = ast.parse(
        'os.environ.get("MCP_OIDC_ISSUER_URL")', mode="eval"
    ).body
    assert ast.dump(issuer_value) == ast.dump(expected_issuer)
    calls = [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "OIDCProxy"
    ]
    assert len(calls) == 1
    kwargs = {kw.arg: kw.value for kw in calls[0].keywords}
    for key, expression in {
        "config_url": 'f"{issuer_url}/.well-known/openid-configuration"',
        "client_id": 'os.environ["MCP_OIDC_CLIENT_ID"]',
        "client_secret": 'os.environ["MCP_OIDC_CLIENT_SECRET"]',
        "base_url": 'os.environ["MCP_BASE_URL"]',
    }.items():
        assert ast.dump(kwargs[key]) == ast.dump(
            ast.parse(expression, mode="eval").body
        )
    redirect = ast.literal_eval(kwargs["redirect_path"])
    assert clients[mcp_id]["redirectURIs"] == [mcp["MCP_BASE_URL"] + redirect]
    for client_id, env, key in (
        (chat_id, chat, "OPENID_CLIENT_SECRET"),
        (mcp_id, mcp, "MCP_OIDC_CLIENT_SECRET"),
    ):
        placeholder = clients[client_id]["secret"]
        variable = re.fullmatch(r"\$\{([A-Z][A-Z0-9_]*)\}", placeholder)
        assert variable, "Dex client secret must reference an environment variable"
        assert env[key] == dex_env[variable.group(1)] == placeholder
    auth_host = urlsplit(dex["issuer"]).hostname
    mcp_host = urlsplit(mcp["MCP_BASE_URL"]).hostname
    chat_host = urlsplit(chat["DOMAIN_SERVER"]).hostname
    for service, router, host in (
        ("dex", "dex", auth_host),
        ("mcp-server", "mcp", mcp_host),
        ("librechat", "librechat", chat_host),
    ):
        assert (
            f"traefik.http.routers.{router}.rule=Host(`{host}`)"
            in services[service]["labels"]
        )
        assert "app" in services[service]["networks"]
    aliases = services["traefik"]["networks"]["app"]["aliases"]
    assert {auth_host, mcp_host} <= set(aliases)


def test_deployment_oidc_wiring():
    _check_deployment_oidc(ROOT)


@pytest.mark.parametrize(
    ("filename", "old", "new"),
    [
        ("config/dex/start-dex.sh", "/oauth/callback", "/oauth/wrong"),
        (
            "docker-compose.deploy.yml",
            "${DEX_LIBRECHAT_CLIENT_SECRET}",
            "${WRONG_SECRET}",
        ),
        (
            "apps/mcp-server/src/server.py",
            'redirect_path="/oauth/callback"',
            'redirect_path="/wrong"',
        ),
        (
            "docker-compose.deploy.yml",
            "Host(`auth.${DOMAIN}`)",
            "Host(`wrong.${DOMAIN}`)",
        ),
    ],
)
def test_guardrail_rejects_oidc_drift(tmp_path, filename, old, new):
    for path in (
        "config/dex/start-dex.sh",
        "docker-compose.deploy.yml",
        "apps/mcp-server/src/server.py",
    ):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        text = (ROOT / path).read_text()
        if path == filename:
            assert old in text
            text = text.replace(old, new)
        target.write_text(text)
    with pytest.raises(AssertionError):
        _check_deployment_oidc(tmp_path)
