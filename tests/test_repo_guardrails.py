"""Check the standalone server and repository without importing the application."""

import ast
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_SERVER = REPO_ROOT / "apps/mcp-server"
MCP_SRC = MCP_SERVER / "src"

CLIENT_MODULES = {
    "pymongo", "motor", "openai", "anthropic", "librechat", "chatgpt_bridge", "bridge",
    "google.genai", "google.generativeai",
}
PROVIDER_ENV_VARS = {
    "VOYAGER_API_KEY", "CREATEAI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY", "GOOGLE_KEY", "OPENROUTER_API_KEY", "OPENCODE_API_KEY",
    "OPENCODE_GO_API_KEY", "MONGO_URI",
}
DOMAIN_PARAMETER_TOKENS = {
    "satellite", "satellites", "spacecraft", "norad", "tle", "omm",
    "instrument", "instruments", "sensor", "sensors", "configuration", "configurations",
    "orbit", "orbital", "altitude", "inclination", "eccentricity", "raan",
    "semimajor", "apogee", "perigee", "apoapsis", "periapsis", "anomaly",
    "region", "coordinate", "coordinates", "aoi", "bbox", "bounds", "geojson",
    "polygon", "west", "east", "south", "north", "lat", "lon", "latitude", "longitude",
    "swath", "fov", "incidence", "azimuth", "elevation", "roll", "pitch", "yaw", "nadir",
}
DOMAIN_PARAMETER_PHRASES = {
    "operating_mode", "semi_major_axis", "field_of_view", "field_of_regard",
    "off_nadir", "look_angle", "look_direction", "cone_angle",
    "viewing_angle", "view_angle", "scan_angle", "half_angle", "cross_track", "along_track",
}
IMPORT_EXCEPTIONS = {"ImportError", "ModuleNotFoundError"}
BROAD_EXCEPTIONS = {"Exception", "BaseException"}

SECRET_PATTERN = re.compile(
    rb"BEGIN (?:RSA |OPENSSH |EC |DSA |PRIVATE )?PRIVATE KEY"
    rb"|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    rb"|sk-(?:ant|proj)-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}"
)
COMPOSE_VARIABLE = re.compile(
    r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)(?:[:?+-][^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*)"
)
FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
INLINE_CODE = re.compile(r"(?<!\x60)(\x60+)(?!\x60).*?(?<!\x60)\1(?!\x60)", re.DOTALL)
LINK_TARGET = r"<([^<>\n]+)>|((?:\\[()]|[^()\\\s<>]|\([^()\s]*\))+)"
INLINE_LINK = re.compile(
    rf"(?<!\\)\[(?:[^\[\]]|\[[^\[\]]*\])*\]\(\s*(?:{LINK_TARGET})"
    r"""(?:\s+(?:"[^"]*"|'[^']*'|\([^()]*\)))?\s*\)"""
)
REFERENCE_LINK = re.compile(rf"^ {{0,3}}\[[^\]\n]+\]:[ \t]*(?:{LINK_TARGET})", re.MULTILINE)


def _parse_python(path):
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


@pytest.fixture(scope="module")
def server_sources():
    return {
        path.relative_to(REPO_ROOT): _parse_python(path)
        for path in sorted(MCP_SRC.rglob("*.py"))
    }


def _imported_modules(node):
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        yield node.module
        yield from (f"{node.module}.{alias.name}" for alias in node.names)


def test_mcp_server_has_no_client_or_provider_imports(server_sources):
    for path, tree in server_sources.items():
        for node in ast.walk(tree):
            for module in _imported_modules(node):
                assert not any(
                    module == forbidden or module.startswith(forbidden + ".")
                    for forbidden in CLIENT_MODULES
                ), f"{path}:{node.lineno} imports {module}"


def test_mcp_server_does_not_read_provider_or_db_env_vars(server_sources):
    for path, tree in server_sources.items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in PROVIDER_ENV_VARS, f"{path}:{node.lineno} uses {node.value}"


def test_mcp_requirements_pin_tatc_without_client_or_provider_deps():
    requirements = [
        line.strip()
        for line in (MCP_SERVER / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert any(
        re.fullmatch(r"tatc==\d+(?:\.\d+)+(?:(?:a|b|rc)\d+)?(?:\.post\d+)?(?:\.dev\d+)?", line)
        for line in requirements
    )

    packages = {
        re.sub(r"[-_.]+", "-", match.group().lower())
        for line in requirements
        if (match := re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", line))
    }
    forbidden = {"pymongo", "motor", "openai", "anthropic", "google-genai", "google-generativeai"}
    assert packages.isdisjoint(forbidden), f"Provider or database requirements: {packages & forbidden}"


def _exception_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        leaf = node.attr
        while isinstance(node, ast.Attribute):
            node = node.value
        if isinstance(node, ast.Name):
            return leaf
    return None


def _bind_exception_alias(target, value, aliases):
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
        if len(target.elts) == len(value.elts):
            for sub_target, sub_value in zip(target.elts, value.elts):
                _bind_exception_alias(sub_target, sub_value, aliases)
            return
    if isinstance(target, ast.Name):
        rhs_nodes = value.elts if isinstance(value, (ast.Tuple, ast.List)) else [value]
        rhs_names = {_exception_name(item) for item in rhs_nodes}
        if None not in rhs_names and rhs_names:
            aliases.setdefault(target.id, set()).update(rhs_names)


def _collect_exception_aliases(tree):
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                bound = alias.asname or alias.name
                if node.module == "builtins" or alias.name in (IMPORT_EXCEPTIONS | BROAD_EXCEPTIONS):
                    aliases.setdefault(bound, set()).add(alias.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _bind_exception_alias(target, node.value, aliases)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            _bind_exception_alias(node.target, node.value, aliases)
    return aliases


def _resolve_exception_names(node, aliases):
    items = node.elts if isinstance(node, ast.Tuple) else [node]
    resolved = set()
    for item in items:
        name = _exception_name(item)
        if name is None:
            return {None}
        stack = [name]
        seen = set()
        leaves = set()
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            targets = aliases.get(current)
            if targets and targets != {current}:
                stack.extend(targets)
            else:
                leaves.add(current)
        resolved.update(leaves)
    return resolved


def _finally_can_suppress_exception(node):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return False
    return isinstance(node, (ast.Return, ast.Break, ast.Continue)) or any(
        _finally_can_suppress_exception(child) for child in ast.iter_child_nodes(node)
    )


def _assert_no_tatc_import_fallbacks(tree, path):
    aliases = _collect_exception_aliases(tree)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Try, ast.TryStar)):
            continue
        imports_tatc = any(
            module.split(".", 1)[0] == "tatc"
            for statement in node.body
            for child in ast.walk(statement)
            for module in _imported_modules(child)
        )
        if not imports_tatc:
            continue
        for handler in node.handlers:
            exception = handler.type
            caught = {None} if exception is None else _resolve_exception_names(exception, aliases)
            message = f"{path}:{handler.lineno} catches a TAT-C import failure"
            assert None not in caught and caught.isdisjoint(BROAD_EXCEPTIONS), message
            if caught & IMPORT_EXCEPTIONS:
                assert (
                    caught <= IMPORT_EXCEPTIONS
                    and len(handler.body) == 1
                    and isinstance(handler.body[0], ast.Raise)
                ), message
        for statement in node.finalbody:
            assert not _finally_can_suppress_exception(statement), (
                f"{path}:{statement.lineno} finally block can suppress a TAT-C import failure"
            )


def test_mcp_server_has_no_tatc_import_fallbacks(server_sources):
    for path, tree in server_sources.items():
        _assert_no_tatc_import_fallbacks(tree, path)


@pytest.mark.parametrize(
    "exception",
    ["ImportError", "ModuleNotFoundError", "builtins.ImportError", "(ImportError, ModuleNotFoundError)"],
)
@pytest.mark.parametrize("body", ["raise", 'raise RuntimeError("TAT-C is required") from exc'])
def test_tatc_import_fallback_guard_allows_reraising(exception, body):
    tree = ast.parse(f"try:\n    import tatc\nexcept {exception} as exc:\n    {body}\n")
    _assert_no_tatc_import_fallbacks(tree, "example.py")


def test_tatc_import_fallback_guard_allows_aliased_reraising():
    tree = ast.parse(
        "from builtins import ImportError as Missing\n"
        "try:\n"
        "    import tatc\n"
        "except Missing:\n"
        "    raise\n"
    )
    _assert_no_tatc_import_fallbacks(tree, "example.py")


@pytest.mark.parametrize(
    ("preamble", "handler", "body"),
    [
        ("", "except ImportError", "pass"),
        ("", "except ModuleNotFoundError", "tatc = None"),
        ("", "except builtins.ImportError", "tatc = None\n        raise"),
        ("", "except ImportError", "if allow_fallback:\n            return None\n        raise"),
        ("", "except (ImportError, ValueError)", "raise"),
        ("", "except", "raise"),
        ("", "except Exception", "raise"),
        ("", "except BaseException", "raise"),
        ("", "except get_exception()", "raise"),
        ("from builtins import ImportError as Missing\n", "except Missing", "tatc = None"),
        ("Missing = ImportError\n", "except Missing", "tatc = None"),
        ("Missing, Other = ImportError, ValueError\n", "except Missing", "tatc = None"),
        ("EXCS = (ImportError,)\n", "except EXCS", "pass"),
        ("from builtins import Exception as Err\n", "except Err", "raise"),
    ],
)
def test_tatc_import_fallback_guard_rejects_handlers(preamble, handler, body):
    tree = ast.parse(
        f"{preamble}def load():\n    try:\n        import tatc\n    {handler}:\n        {body}\n"
    )
    with pytest.raises(AssertionError, match="catches a TAT-C import failure"):
        _assert_no_tatc_import_fallbacks(tree, "example.py")


@pytest.mark.parametrize("statement", ["return", "break", "continue"])
def test_tatc_import_fallback_guard_rejects_suppressing_finally(statement):
    tree = ast.parse(
        "def load():\n"
        "    while True:\n"
        "        try:\n"
        "            import tatc\n"
        "        except ImportError:\n"
        "            raise\n"
        "        finally:\n"
        f"            {statement}\n"
    )
    with pytest.raises(AssertionError, match="finally block can suppress a TAT-C import failure"):
        _assert_no_tatc_import_fallbacks(tree, "example.py")


def test_tatc_import_fallback_guard_allows_nested_return_in_finally():
    tree = ast.parse(
        "try:\n"
        "    import tatc\n"
        "except ImportError:\n"
        "    raise\n"
        "finally:\n"
        "    def cleanup():\n"
        "        return None\n"
    )
    _assert_no_tatc_import_fallbacks(tree, "example.py")


def _is_domain_parameter(name: str) -> bool:
    lowered = name.lower()
    tokens = set(lowered.split("_"))
    return (
        lowered in {"scenario", "dataset"}
        or bool(tokens & DOMAIN_PARAMETER_TOKENS)
        or any(f"_{phrase}_" in f"_{lowered}_" for phrase in DOMAIN_PARAMETER_PHRASES)
        or ("for" in tokens and bool(tokens & {"angle", "angles", "deg", "rad"}))
    )


def _assert_tool_defaults(function):
    args = function.args
    positional = args.posonlyargs + args.args
    defaults = [
        *zip(reversed(positional), reversed(args.defaults)),
        *zip(args.kwonlyargs, args.kw_defaults),
    ]
    for parameter, default in defaults:
        if default is None or not _is_domain_parameter(parameter.arg):
            continue
        assert isinstance(default, ast.Constant) and default.value is None, (
            f"{function.name}.{parameter.arg} must default to None"
        )


def test_mcp_tool_signatures_have_no_domain_defaults(server_sources):
    server = server_sources[(MCP_SRC / "server.py").relative_to(REPO_ROOT)]
    modules = {
        alias.asname or alias.name: alias.name
        for node in server.body
        if isinstance(node, ast.ImportFrom) and node.module == "src.tools"
        for alias in node.names
    }
    registry = next(
        node.value
        for node in server.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "_MCP_TOOL_FUNCTIONS"
            for target in node.targets
        )
    )
    assert isinstance(registry, (ast.List, ast.Tuple)) and registry.elts
    for tool in registry.elts:
        assert isinstance(tool, ast.Attribute) and isinstance(tool.value, ast.Name)
        module = modules[tool.value.id]
        tree = server_sources[(MCP_SRC / "tools" / f"{module}.py").relative_to(REPO_ROOT)]
        function = next(
            node for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == tool.attr
        )
        _assert_tool_defaults(function)


def test_tool_defaults_guard_accepts_non_domain_defaults():
    tool = ast.parse(
        'def example(satellite=None, /, format="json", include="all", dissolve_orbits=True, '
        'limit=10, offset=0, *, norad_id, include_footprint=False, grid_rows=6, grid_columns=6, '
        'daylight_only=False, wait_for_seconds=1): pass'
    ).body[0]
    _assert_tool_defaults(tool)


@pytest.mark.parametrize(
    ("name", "default"),
    [
        ("norad_id", "25544"),
        ("latitude_deg", "33"),
        ("satellite", '"ISS"'),
        ("orbit_altitude_m", "500000"),
        ("field_of_regard_deg", "45"),
        ("off_nadir_deg", "30"),
        ("inclination_deg", "98.2"),
        ("configuration", "{}"),
        ("configurations", '[{"configuration_id": "AMSR2"}]'),
        ("roll_angle_deg", "33"),
        ("pitch_angle_deg", "15"),
        ("scan_angle_deg", "45"),
        ("instrument", "True"),
        ("norad_id", "DEFAULT_NORAD"),
    ],
)
def test_tool_defaults_guard_rejects_domain_defaults(name, default):
    tool = ast.parse(f"def example({name}={default}): pass").body[0]
    with pytest.raises(AssertionError, match=rf"example\.{name} must default to None"):
        _assert_tool_defaults(tool)


def test_compose_variable_and_secret_patterns_cover_required_and_project_keys():
    found = [
        braced or unbraced
        for braced, unbraced in COMPOSE_VARIABLE.findall("$$SKIP ${REQUIRED:?missing} $OTHER")
        if braced or unbraced
    ]
    assert found == ["REQUIRED", "OTHER"]
    sample_key = b"sk-" + b"proj-" + b"a" * 24
    assert SECRET_PATTERN.search(sample_key) is not None


def _is_mcp_tool_call(node):
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "mcp"
        and node.func.attr == "tool"
    )


def _assert_all_tools_register_through_list(tree, path):
    allowed_calls = set()
    for node in tree.body:
        if (
            isinstance(node, ast.For)
            and isinstance(node.iter, ast.Name)
            and node.iter.id == "_MCP_TOOL_FUNCTIONS"
            and isinstance(node.target, ast.Name)
        ):
            for child in ast.walk(node):
                if _is_mcp_tool_call(child) and child.args:
                    first = child.args[0]
                    if isinstance(first, ast.Name) and first.id == node.target.id:
                        allowed_calls.add(id(child))
    all_calls = [node for node in ast.walk(tree) if _is_mcp_tool_call(node)]
    assert all_calls, f"{path} registers no MCP tools"
    for call in all_calls:
        assert id(call) in allowed_calls, (
            f"{path}:{call.lineno} registers a tool outside the _MCP_TOOL_FUNCTIONS loop"
        )


def test_all_mcp_tools_register_through_tool_list(server_sources):
    path = (MCP_SRC / "server.py").relative_to(REPO_ROOT)
    _assert_all_tools_register_through_list(server_sources[path], path)


def test_tool_registration_guard_rejects_direct_mcp_tool_call():
    tree = ast.parse(
        "for fn in _MCP_TOOL_FUNCTIONS:\n"
        "    mcp.tool(fn)\n"
        "mcp.tool(extra_tool)\n"
    )
    with pytest.raises(AssertionError, match="outside the _MCP_TOOL_FUNCTIONS loop"):
        _assert_all_tools_register_through_list(tree, "server.py")


def _assert_no_direct_tatc_imports(tree, path):
    for node in ast.walk(tree):
        for module in _imported_modules(node):
            assert module.split(".", 1)[0] != "tatc", (
                f"{path}:{node.lineno} imports {module} directly in src/tools/; "
                "delegate TAT-C math to a domain module"
            )


def test_mcp_tool_wrappers_do_not_import_tatc_directly(server_sources):
    tools_prefix = (MCP_SRC / "tools").relative_to(REPO_ROOT)
    tool_files = [
        (path, tree)
        for path, tree in server_sources.items()
        if path.is_relative_to(tools_prefix)
    ]
    assert tool_files
    for path, tree in tool_files:
        _assert_no_direct_tatc_imports(tree, path)


def test_tool_wrapper_guard_rejects_direct_tatc_import():
    tree = ast.parse("from tatc.utils import field_of_regard_to_swath_width\n")
    with pytest.raises(AssertionError, match="directly in src/tools/"):
        _assert_no_direct_tatc_imports(tree, "catalog.py")


def test_python_minor_version_matches_dockerfile_and_workflows():
    dockerfile = (MCP_SERVER / "Dockerfile").read_text(encoding="utf-8")
    version = re.search(r"^FROM python:(\d+\.\d+)", dockerfile, re.MULTILINE)
    assert version is not None, "Dockerfile must specify a Python minor version"
    for filename in ("test-mcp-server.yml", "scoped-eval.yml"):
        workflow = yaml.safe_load((REPO_ROOT / ".github/workflows" / filename).read_text())
        versions = {
            str(step["with"]["python-version"])
            for job in workflow["jobs"].values()
            for step in job.get("steps", [])
            if "python-version" in step.get("with", {})
        }
        assert versions == {version.group(1)}, filename


def _tracked_files(*pathspecs):
    output = subprocess.check_output(["git", "ls-files", "-z", "--", *pathspecs], cwd=REPO_ROOT)
    return [Path(raw.decode(errors="surrogateescape")) for raw in output.split(b"\0") if raw]


def _contains_secret(path):
    data = os.fsencode(path.readlink()) if path.is_symlink() else path.read_bytes()
    return b"\0" not in data and SECRET_PATTERN.search(data) is not None


def test_secrets_and_env_example_hygiene():
    env_paths = (".env", "apps/librechat/.env", "apps/mcp-server/.env")
    ignored = subprocess.check_output(
        ["git", "check-ignore", "--no-index", "-v", "--", *env_paths],
        cwd=REPO_ROOT,
        text=True,
    )
    root_ignored = {
        path for rule, path in (line.split("\t", 1) for line in ignored.splitlines())
        if rule.startswith(".gitignore:") and not rule.split(":", 2)[2].startswith("!")
    }
    assert root_ignored == set(env_paths)

    tracked = _tracked_files()
    private_files = [
        path for path in tracked if path.name == ".env" or path.suffix.lower() in {".pem", ".key"}
    ]
    assert not private_files, f"Tracked private files: {private_files}"
    secret_files = [path for path in tracked if _contains_secret(REPO_ROOT / path)]
    assert not secret_files, f"Possible credentials in tracked files: {secret_files}"

    compose = (REPO_ROOT / "docker-compose.deploy.yml").read_text(encoding="utf-8")
    references = {
        braced or unbraced
        for token in yaml.scan(compose)
        if isinstance(token, yaml.ScalarToken)
        for braced, unbraced in COMPOSE_VARIABLE.findall(token.value)
        if braced or unbraced
    }
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    example_keys = set(re.findall(r"^([A-Za-z_][A-Za-z0-9_]*)=", example, re.MULTILINE))
    assert references <= example_keys, f"Missing .env.example keys: {references - example_keys}"


def _compose_environment(service):
    env = service["environment"]
    if isinstance(env, list):
        return {key: value for key, _, value in (entry.partition("=") for entry in env)}
    return env


def test_docker_compose_invariants():
    dev, deploy = (
        yaml.safe_load((REPO_ROOT / f"docker-compose.{name}.yml").read_text())["services"]
        for name in ("dev", "deploy")
    )
    for services in (dev, deploy):
        mcp = services["mcp-server"]
        assert _compose_environment(mcp)["CELESTRAK_CACHE_PATH"] == "/data/celestrak/cache.sqlite3"
        assert "mcp-server-celestrak:/data/celestrak" in mcp["volumes"]
        assert mcp["logging"] == {
            "driver": "json-file",
            "options": {"max-size": "10m", "max-file": "3"},
        }

    assert dev["chatgpt-bridge"]["ports"] == ["127.0.0.1:8788:8788"]
    assert "chatgpt-bridge" not in deploy
    assert not any(key.startswith("MCP_OIDC_") for key in _compose_environment(dev["mcp-server"]))
    assert _compose_environment(dev["librechat"])["TATC_VIEWER_ORIGIN"] == "http://localhost:8000"
    assert (
        _compose_environment(deploy["librechat"])["TATC_VIEWER_ORIGIN"]
        == _compose_environment(deploy["mcp-server"])["MCP_BASE_URL"]
        == "https://mcp.${DOMAIN}"
    )


def _markdown_without_code(text):
    lines = []
    fence = None
    for line in text.splitlines():
        match = FENCE.match(line)
        if fence is None:
            if match:
                fence = match[1]
            else:
                lines.append(line)
                continue
        elif match and match[1].startswith(fence) and not match[2].strip():
            fence = None
        lines.append("")
    return INLINE_CODE.sub("", "\n".join(lines))


def _assert_markdown_links(md_path, root):
    prose = _markdown_without_code(md_path.read_text(encoding="utf-8"))
    for pattern in (INLINE_LINK, REFERENCE_LINK):
        for match in pattern.finditer(prose):
            target = match[1] or match[2]
            if target.lower().startswith(("http://", "https://", "mailto:", "#")):
                continue
            path_part = unquote(target.split("#", 1)[0])
            path_part = re.sub(r"\\([()])", r"\1", path_part)
            resolved = (md_path.parent / path_part).resolve()
            source = md_path.relative_to(root)
            assert resolved.is_relative_to(root), f"{source} links outside the repo: {target}"
            assert resolved.exists(), f"{source} has a broken link: {target}"


def test_markdown_relative_links_resolve():
    for path in _tracked_files("*.md"):
        _assert_markdown_links(REPO_ROOT / path, REPO_ROOT)


def test_markdown_links_guard_rejects_broken_link(tmp_path):
    markdown = tmp_path / "example.md"
    markdown.write_text("[Broken link](missing.md#section)\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="broken link: missing.md"):
        _assert_markdown_links(markdown, tmp_path)
