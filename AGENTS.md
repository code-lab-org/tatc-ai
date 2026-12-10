# Repository guidance

Read `README.md` before changing the stack or its deployment setup.

## Code map

- `apps/mcp-server/src/` contains package modules for clients, coverage, instruments, studies, results, visualization, and utils; `server.py` composes FastMCP and registers the `tools/` functions.
- `apps/mcp-server/tests/` groups offline checks by source domain. `apps/librechat/tests/` covers rendered configuration, and `tests/` covers repository guardrails.
- `apps/mcp-server/eval/run_eval.py` runs evals, `cases.py` builds cases and checks, `eval/model_client.py` handles provider protocols, `eval/reporting.py` writes results, `scoped_cases.py` maps tools to cases, `ci.py` gates scoped CI runs, and `fixtures/` stores the model-facing snapshot and source library.
- `config/providers.json` and `config/models.json` are the shared provider/model catalog for LibreChat and the eval.
- `apps/librechat/librechat.yaml` is the shared LibreChat config, with marked blocks for development and deployment settings.
- `apps/librechat/render-config.cjs` renders that shared file into `/app/librechat.yaml` at container start; both compose files run it.
- Keep shared LibreChat UI settings in `librechat.yaml` and model entries in the catalog. The renderer inserts the model lists and environment-specific blocks. Preserve MCP URLs and authentication for each environment. The ChatGPT Plan endpoint and specs are development only.
- `apps/chatgpt-bridge/` handles ChatGPT plan sign-in and translates requests. See `docs/providers.md`.
- `docker-compose.dev.yml` and `docker-compose.deploy.yml` define the development and deployment stacks.
- `config/` contains the provider/model catalog, Dex, and EC2 deployment scripts. `docs/` contains research notebooks.
- `apps/mcp-server/data/README.md` defines the configuration registry, source library, and claim form.

## TAT-C first

This server is a model-facing interface to TAT-C, not a reimplementation of it.

- Keep the MCP server standalone and independent of clients and model providers: standard MCP access must work directly, even alongside custom UI enhancements, without LibreChat, MongoDB, the ChatGPT bridge, or LLM provider credentials. UI and provider integrations depend on the server, never the reverse; keep TAT-C validation, scientific calculation, and standard tool contracts in the server, and client-specific presentation/orchestration and provider authentication outside it. Authentication on the deployed MCP server is allowed.
- Before writing orbit, access, coverage, revisit, swath, illumination, or grid math, check the installed `tatc` package (`tatc.analysis`, `tatc.generation`, `tatc.utils`, `tatc.schemas`) and call it when it covers the need.
- Do not add fallback formulas for when TAT-C is missing. It is a hard dependency.
- Our code may stage inputs, validate them, store results, and reshape TAT-C output into what the tools return. When it must compute something TAT-C lacks, such as per-UTC-day area rows, say so in a docstring.
- Keep tools general: no satellite, instrument, or region defaults in tool code. Viewing geometry comes from the researcher or the OSCAR resolver with a source.
- Changing a tool name, argument, description, or the server instructions is a model-facing change. Regenerate the snapshot with `python -m eval.run_eval --write-snapshot` from `apps/mcp-server` and commit the updated `eval/fixtures/model_surface.json` in the same pull request. CI maps the changed tools to eval cases and runs the scoped eval. Unit tests do not show whether models can still use the tools.

## Development and checks

Run deterministic tests first. For local LLM evals, use the developer's explicit provider/model or their EVAL_PROVIDER and EVAL_MODEL settings in apps/mcp-server/.env. If unset or credentials are missing, ask before running a live eval; never silently switch provider/model. CI uses its explicitly configured provider/model. Prefer scoped evals for affected tools; see docs/evaluation.md.

- Match the Python minor version in `apps/mcp-server/Dockerfile` for local server work and checks.
- With `apps/mcp-server/requirements.txt` and `pytest` installed, run `python -m pytest apps/mcp-server/tests` from the repository root.
- Pull requests that change `apps/mcp-server/**` or `.github/workflows/test-mcp-server.yml` run tests with fixed reference cases.
- Run `python -m pytest tests` for workflow and merge guardrails, and `python -m pytest apps/librechat/tests` for LibreChat configuration. Both need pytest and PyYAML. LibreChat tests also need Node.js. Docs-only pull requests run the repository guardrails.
- Every pull request reports two checks: the `test` job and the `scoped-eval` job. A checker failure, a checker that raises, or a run that exits without result rows is a failed check; a timeout before any row is written is retried. A provider or harness error retries once while the job budget allows, then is recorded as unmeasured and does not block. A gaps-only change passes green with the gaps in the step summary; the reviewer decides whether to add a case. Agents must verify both checks before merging; see [Merging](#merging).
- The `scoped-eval` job runs the eval only when the model-facing snapshot changed. A fork pull request skips the eval and gets a green check, so a maintainer runs the scoped eval before merge. The full eval is a manual command (see `docs/evaluation.md`) until releases exist, when it becomes the release gate.
- Report checks that you could not run and the reason.
- Preserve UTC timestamps, latitude and longitude in degrees, altitude in meters, and GeoJSON coordinates in `[longitude, latitude]` order.
- Keep credentials in private local environment files. Never commit API keys, OIDC secrets, or generated credentials.
- When changing behavior, interfaces or tools, configuration, setup, deployment, or verification, review and update the affected README and docs in the same change. Include the matching `.env.example` placeholder and safe setup instructions for a new environment setting. Avoid duplicate or stale guidance, and report when no documentation update is needed.

## Merging

- Merge with `scripts/merge-pr.sh <number>`. The script runs `gh pr checks <number>`, pins the merge to the checked head commit with `--match-head-commit`, and calls `gh pr merge` only when no check is failing or pending. For `code-lab-org/tatc-ai`, it also requires both GitHub Actions check runs (`test` and `scoped-eval`) on the pinned head commit. Pass `--repo <owner/repo>` (or `-R`, also `--repo=...`) to target a repository other than the checkout default; the script forwards it to checks, view, and merge. A skipped check is allowed. Additional arguments go to `gh pr merge`.
- Do not merge if `test` or `scoped-eval` failed. A skipped check is fine for a pull request that does not touch that area.
- If a required check is red, fix it or report it instead of merging.

## LLM and tool responsibilities

Use the calling LLM to interpret user requests and instrument descriptions, and pass its assessment through structured tool inputs. Keep schemas, units, numeric ranges and calculations, source-evidence requirements, and permissions enforced in code. Check interpretation quality with behavioral evals and keep uncertainty and approximation warnings explicit.

## Changes and deployment

- Make changes on a branch and use a pull request.
- Before opening each pull request, create or identify an issue that explains why the change is needed.
- Link the issue from every pull request. Use `Closes #number` when the pull request resolves it.
- Every push to `main`, including documentation changes, triggers an EC2 deployment and restarts LibreChat.
- Pushes that change `apps/mcp-server/**` rebuild the MCP image first and deploy only after it is published.

### Pull request descriptions

Name the change in the title. Start the description with what the pull request does and why it's needed.
