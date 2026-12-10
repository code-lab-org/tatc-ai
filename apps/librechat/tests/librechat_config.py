"""Render the shared LibreChat config for development or deployment."""

import subprocess
from functools import lru_cache
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
RENDERER = REPO_ROOT / "apps/librechat/render-config.cjs"
MODES = ("dev", "deploy")
DEPLOY_DOMAIN = "tatc.example.test"


@lru_cache(maxsize=None)
def render_config(mode: str, domain: str | None = None) -> str:
    command = ["node", str(RENDERER), mode]
    if domain:
        command.extend(["--domain", domain])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"{mode} render failed")
    return result.stdout


def load_config(mode: str, domain: str | None = None) -> dict:
    if mode == "deploy" and domain is None:
        domain = DEPLOY_DOMAIN
    return yaml.safe_load(render_config(mode, domain))
