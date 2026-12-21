# TAT-C AI

TAT-C AI wraps TAT-C in a standalone FastMCP server (`apps/mcp-server`) with an optional LibreChat workspace (`apps/librechat`) and a local-only ChatGPT plan bridge (`apps/chatgpt-bridge`). Researchers run satellite ground-track, access, coverage, revisit, and illumination studies with source evidence, assumptions, and limits attached.

Read [methods and limitations](docs/methods-and-limitations.md) before treating a result as a mission claim. See [docs/README.md](docs/README.md) for user and operator guides.

## Run locally

Start only the standalone MCP server at `http://localhost:8000/mcp`:

```bash
docker compose -f docker-compose.dev.yml up --build mcp-server
```

For the full local stack, create `apps/librechat/.env` if it is missing.

```bash
if [ ! -f apps/librechat/.env ]; then
  cp apps/librechat/.env.example apps/librechat/.env
  chmod 600 apps/librechat/.env
fi
```

Before starting, configure any credentials you need in `apps/librechat/.env`. For your own API keys or setup without ASU credentials, see the [provider guide](docs/providers.md).

Start LibreChat at `http://localhost:3080` along with the MCP server, MongoDB, and the local ChatGPT bridge.

```bash
docker compose -f docker-compose.dev.yml up --build
```

See the [chat quickstart](docs/quickstart-chat.md) and [MCP quickstart](docs/quickstart-mcp.md).

## Deploy

Follow the [deployment guide](docs/deployment.md) for DNS, TLS, Dex OIDC setup, required secret generation, image pinning, and rollback.

## Offline tests

From the repository root, `python -m pytest` uses `pytest.ini` to run `tests`, `apps/librechat/tests`, and `apps/mcp-server/tests`. Use Python 3.13 and install Node.js for the LibreChat tests.

```bash
python3.13 -m venv apps/mcp-server/.venv
source apps/mcp-server/.venv/bin/activate
python -m pip install -r apps/mcp-server/requirements.txt pytest pyyaml
python -m pytest
```

`pytest.ini` excludes `apps/chatgpt-bridge/tests`. With the virtual environment active, run these commands from the repository root.

```bash
python -m pip install -r apps/chatgpt-bridge/requirements.txt pytest
(cd apps/chatgpt-bridge && PYTHONPATH=. python -m pytest tests)
```

After changing model-facing tools or instructions, regenerate `apps/mcp-server/eval/fixtures/model_surface.json` from `apps/mcp-server`. See the [evaluation guide](docs/evaluation.md).

```bash
(cd apps/mcp-server && python -m eval.run_eval --write-snapshot)
```

Released under the BSD 3-Clause License; see [LICENSE](LICENSE).
