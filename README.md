# TAT-C AI

TAT-C AI is an AI-assisted satellite mission and coverage analysis application.
Researchers describe a study in chat; the assistant turns it into validated
inputs, runs TAT-C through a model-facing MCP server, and returns access,
coverage, revisit, and illumination results as tables, charts, timelines, and
2D/3D maps, with sources, assumptions, and limits attached.

The repository contains three applications: `apps/mcp-server` (standalone
FastMCP backend that wraps TAT-C), `apps/librechat` (chat UI and Study pane
configuration), and `apps/chatgpt-bridge` (local-only ChatGPT-plan sign-in and
request translation). The MCP server works with any MCP client; LibreChat is
optional. See [Run it locally](#run-it-locally) to start either.

## What you can do

The MCP server provides ground-track maps, legacy interval coverage estimates,
instrument-configuration lookup, and event-based conical, pointed, and mixed
access studies. Event-based studies show sources, geometry, assumptions, and
warnings, and require accepting an exact setup revision before calculation.
Results include access events, daily area, cell GeoJSON, revisit spacing, and
JSON export.

In LibreChat, the **Study** button opens a `visualize` research pane with
coverage results, charts, timelines, CSV tables, and 2D/3D Cesium maps with
editable inputs. See the
[coverage explorer guide](docs/coverage-explorer.md); the
[tool guide](docs/tools.md) documents inputs and results, and the
[mixed-instrument specification](docs/mixed-instrument-spec.md) covers design
details.

CelesTrak supplies orbit elements; OSCAR and cited sources inform reviewed
instrument configurations in `apps/mcp-server/data/`. See the
[CelesTrak cache guide](docs/celestrak-cache-design.md) and
[instrument data sources](docs/instrument-data-sources.md). The runnable client
is [examples/mixed_study.py](examples/mixed_study.py).

Read [methods and limitations](docs/methods-and-limitations.md) before treating
a result as a mission claim.

## Run it locally

New here? Start with the [chat quickstart](docs/quickstart-chat.md) for a
guided study, or the [MCP quickstart](docs/quickstart-mcp.md) to connect a
client.

Run only the MCP server:

```bash
docker compose -f docker-compose.dev.yml up --build mcp-server
```

It serves MCP at `http://localhost:8000/mcp`; no LibreChat env file is needed.

For chat, create the private LibreChat env file and start the full stack:

```bash
cp apps/librechat/.env.example apps/librechat/.env
chmod 600 apps/librechat/.env
docker compose -f docker-compose.dev.yml up --build
```

Chat is at `http://localhost:3080`. The full stack also starts MongoDB and a
local-only ChatGPT-plan bridge at `http://127.0.0.1:8788`; using the bridge is
optional, and deployed installs do not include it.

ASU Voyager and CreateAI are optional, institution-specific providers alongside
your own API keys, OpenCode, and the local-only ChatGPT plan. Without ASU
credentials, leave `VOYAGER_API_KEY` and `CREATEAI_API_KEY` as `replace-me` and
choose another provider group; add keys under Settings → Data & Privacy →
Provider API keys or use the local ChatGPT plan. The shared config
([apps/librechat/librechat.yaml](apps/librechat/librechat.yaml)) drives the
picker; both compose stacks render it for their environment at startup. See
the [provider guide](docs/providers.md) for availability.

## Deploy

Deploy on a Docker host with Docker Compose and a public domain. Point
`<DOMAIN>`, `chat.<DOMAIN>`, `mcp.<DOMAIN>`, and `auth.<DOMAIN>` at the host,
and allow inbound 80/443; port 80 is needed for Let's Encrypt. The stack
includes LibreChat, the MCP server, MongoDB, Traefik, and Dex. See the
[deployment guide](docs/deployment.md) for secret generation, Dex setup, image
pinning, rollback, and security caveats.

1. Create the env files and set `DOMAIN`, `ACME_EMAIL`, freshly generated
   `DEX_*` values, and the LibreChat secrets. ASU keys are optional; the
   local-only ChatGPT plan is not part of this stack.

   ```bash
   cp .env.example .env
   chmod 600 .env
   cp apps/librechat/.env.example apps/librechat/.env
   chmod 600 apps/librechat/.env
   ```

2. If the private MCP image cannot be pulled, authenticate with a GitHub token
   that can read packages:

   ```bash
   read -rsp 'GitHub PAT: ' GHCR_PAT
   printf '%s\n' "$GHCR_PAT" | docker login ghcr.io -u <github-username> --password-stdin
   unset GHCR_PAT
   ```

3. Pull and start:

   ```bash
   docker compose -f docker-compose.deploy.yml pull
   docker compose -f docker-compose.deploy.yml up -d
   ```

Open `https://chat.<DOMAIN>` and `https://mcp.<DOMAIN>/mcp`; both use Dex
single sign-on at `https://auth.<DOMAIN>`. Traefik handles HTTPS and obtains
certificates automatically. Self-hosting does not require this project's EC2 or
GitHub Actions setup.

### Auto-deploy

Pushes to `main`, including documentation, deploy to the project's EC2 host and
restart LibreChat. The MCP image rebuilds when its inputs or deploy workflow
change, and a failed build blocks rollout. See
[automated deployment](docs/deployment.md#automated-deployment) for maintainer
setup.

## Develop and contribute

Build the MCP image locally:

```bash
docker build -f apps/mcp-server/Dockerfile . -t ghcr.io/code-lab-org/tatc-ai-mcp-server:local
```

Every pull request reports two checks:

- The `test` job always checks whitespace and selects the relevant MCP,
  LibreChat configuration, viewer, and repository guardrail tests.
- The `scoped-eval` job runs at most three affected model cases when the
  model-facing snapshot changes; fork PRs skip it and a maintainer runs it
  before merge.

Run the offline Python suites from the repository root with Python 3.13, the
MCP server requirements, pytest, and Node.js:

```bash
python3.13 -m venv apps/mcp-server/.venv
apps/mcp-server/.venv/bin/python -m pip install -r apps/mcp-server/requirements.txt pytest pyyaml
apps/mcp-server/.venv/bin/python -m pytest
```

Use `python -m pytest tests apps/librechat/tests` for just the guardrails and
LibreChat renderer. Those suites need pytest, PyYAML, and Node.js. The
[coverage explorer guide](docs/coverage-explorer.md#local-verification) has the viewer test command.

The full eval runs manually and becomes the release gate when releases exist:

```bash
cd apps/mcp-server
timeout -k 10 900 .venv/bin/python -m eval.run_eval --provider voyager --models deepseek-v4-1-flash --label mychange
```

Model-facing changes must regenerate `eval/fixtures/model_surface.json`; see
`AGENTS.md` for the command and merge rules. The
[evaluation guide](docs/evaluation.md) covers provider keys, model selection,
and failure and retry semantics.

## Repository layout

- `apps/` - the three applications above, with Dockerfiles and tests where
  applicable.
- `docs/` - tool, quickstart, provider, evaluation, deployment, methods, and
  design guides, plus research notebooks.
- `examples/` - runnable client example for the MCP tools.
- `docker-compose.dev.yml`, `docker-compose.deploy.yml` - development and
  deployment stacks.
- `config/dex/` - Dex startup script that renders its configuration from
  environment variables.
- `config/deploy/deploy.sh` - forced-command deploy script run on the EC2 host.
- `scripts/` - repository maintenance helpers such as `merge-pr.sh`.
- `.github/workflows/` - tests, scoped eval, image build, and deployment.

Released under the BSD 3-Clause License; see [LICENSE](LICENSE).
