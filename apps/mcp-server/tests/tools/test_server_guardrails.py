import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import tatc

from src.instruments import configuration_registry


SERVER_DIR = Path(__file__).resolve().parents[2]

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

FORBIDDEN_STANDALONE_ENV = (
    "MCP_OIDC_ISSUER_URL",
    "MCP_OIDC_CLIENT_ID",
    "MCP_OIDC_CLIENT_SECRET",
    "MCP_BASE_URL",
    "VOYAGER_API_KEY",
    "CREATEAI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_KEY",
    "OPENROUTER_API_KEY",
    "OPENCODE_API_KEY",
    "OPENCODE_GO_API_KEY",
    "MONGO_URI",
)


def test_server_starts_standalone_without_client_or_provider_env():
    clean_env = {
        key: value
        for key, value in os.environ.items()
        if key not in FORBIDDEN_STANDALONE_ENV
    }
    clean_env["PYTHONPATH"] = str(SERVER_DIR)
    probe = (
        "import asyncio, json\n"
        "from fastmcp import Client\n"
        "from src import server\n"
        "assert server.mcp.auth is None\n"
        "assert server._build_auth() is None\n"
        "expected = sorted(fn.__name__ for fn in server._MCP_TOOL_FUNCTIONS)\n"
        "assert expected\n"
        "async def list_names():\n"
        "    async with Client(server.mcp) as client:\n"
        "        return sorted(tool.name for tool in await client.list_tools())\n"
        "actual = asyncio.run(list_names())\n"
        "assert actual == expected, f'mismatch: {set(actual) ^ set(expected)}'\n"
        "print(json.dumps({'count': len(actual)}))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(SERVER_DIR),
        env=clean_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    assert payload["count"] > 0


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
    for name, parameter in inspect.signature(function).parameters.items():
        if _is_domain_parameter(name) and parameter.default is not inspect.Parameter.empty:
            assert parameter.default is None, f"{function.__name__}.{name} must default to None"


def test_registered_tools_have_no_domain_defaults():
    from src import server

    for function in server._MCP_TOOL_FUNCTIONS:
        _assert_tool_defaults(function)


def test_tool_defaults_guard_accepts_non_domain_defaults():
    def example(
        satellite=None, /, format="json", include="all", dissolve_orbits=True, limit=10, offset=0,
        *, norad_id, include_footprint=False, grid_rows=6, grid_columns=6, daylight_only=False,
        wait_for_seconds=1,
    ):
        pass

    _assert_tool_defaults(example)


@pytest.mark.parametrize(
    ("name", "tool"),
    [
        ("norad_id", lambda norad_id=25544: None),
        ("latitude_deg", lambda latitude_deg=33: None),
        ("satellite", lambda satellite="ISS": None),
        ("orbit_altitude_m", lambda orbit_altitude_m=500000: None),
        ("field_of_regard_deg", lambda field_of_regard_deg=45: None),
        ("off_nadir_deg", lambda off_nadir_deg=30: None),
        ("inclination_deg", lambda inclination_deg=98.2: None),
        ("configuration", lambda configuration=(): None),
        ("configurations", lambda configurations=[{"configuration_id": "AMSR2"}]: None),
        ("roll_angle_deg", lambda roll_angle_deg=33: None),
        ("pitch_angle_deg", lambda pitch_angle_deg=15: None),
        ("scan_angle_deg", lambda scan_angle_deg=45: None),
        ("instrument", lambda instrument=True: None),
    ],
)
def test_tool_defaults_guard_rejects_domain_defaults(name, tool):
    with pytest.raises(AssertionError, match=rf"\.{name} must default to None"):
        _assert_tool_defaults(tool)


def test_tatc_version_matches_pinned_requirement():
    requirements = (SERVER_DIR / "requirements.txt").read_text(encoding="utf-8")
    pinned_versions = re.findall(r"^tatc==([^\s#]+)", requirements, re.MULTILINE)

    assert pinned_versions == [tatc.__version__]


def test_registry_entries_use_claim_form_and_load_cleanly():
    data_dir = SERVER_DIR / "data"
    manifest_path = data_dir / "instrument_configuration_registry.json"
    entries = json.loads(manifest_path.read_text(encoding="utf-8"))["entries"]

    for entry in entries:
        configuration_path = (data_dir / entry["configuration_path"]).resolve()
        assert configuration_path.is_relative_to(data_dir), configuration_path
        assert configuration_path.is_file(), configuration_path

        configuration = json.loads(configuration_path.read_text(encoding="utf-8"))
        assert "source_claims" in configuration, configuration_path
        assert "evidence" not in configuration, configuration_path

    assert len(configuration_registry._load_registry_entries()) == len(entries)
