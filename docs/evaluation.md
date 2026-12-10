# Tool-calling evaluation

The eval package checks how well a selected model uses the MCP tools. It gives the model the server's tools and instructions, runs tool calls against the server with recorded CelesTrak and OSCAR responses, and scores the server's results. Providers and models come from the repository catalog, not from LibreChat.

## Verification tiers

There are three tiers:

- **Test**. Run `python -m pytest apps/mcp-server/tests` for the offline MCP suite, including the snapshot check in `tests/eval/test_model_surface.py`. The `test` job always reports and selects the suites affected by the pull request.
- **Scoped eval.** The CI gate maps each changed tool to its eval case through `eval/scoped_cases.py` and runs at most three cases with the recorded HTTP cache. The `scoped-eval` job reports on every pull request; it runs only when the snapshot changes and only for same-repository pull requests.
- **Full eval**. Run all cases defined in `apps/mcp-server/eval/cases.py` on demand with the commands below. When releases start, the full eval becomes the release gate.

The `test` and `scoped-eval` jobs are the checks every merge must pass. Branch protection is not enabled; agents must run `gh pr checks` and refuse to merge a red pull request, as required by the merging rule in `AGENTS.md`.

The scoped gate retries a provider or infrastructure failure once within the time budget. If it still cannot measure the change, it reports an unmeasured result. Scored failures, checker errors, and runs that exit without readable results block a merge. A timeout before the first row is retryable. See `apps/mcp-server/eval/ci.py` for verdicts and retry limits and `.github/workflows/scoped-eval.yml` for the job timeout.

## Select a provider and model

Provider selection order is `--provider`, then `EVAL_PROVIDER` in the process environment, then `EVAL_PROVIDER` in `apps/mcp-server/.env`. Model selection order is `--models`, then `--all-models`, then `EVAL_MODEL` in the process environment or `apps/mcp-server/.env`. There is no implicit provider, model, or Voyager fallback. A configured model is used only when it belongs to the selected provider; otherwise pass `--models`.

```bash
cd apps/mcp-server
EVAL_PROVIDER=voyager EVAL_MODEL=deepseek-v4-1-flash \
  timeout -k 10 900 .venv/bin/python -m eval.run_eval --label routine
timeout -k 10 900 .venv/bin/python -m eval.run_eval \
  --provider voyager --models deepseek-v4-1-flash --label voyager
timeout -k 10 900 .venv/bin/python -m eval.run_eval \
  --provider openrouter --models openai/gpt-6.1-sol --label openrouter
timeout -k 10 900 .venv/bin/python -m eval.run_eval \
  --provider opencode-go --models deepseek-v4.1-flash --reasoning-effort max --label go
timeout -k 10 900 .venv/bin/python -m eval.run_eval \
  --provider custom --base-url https://your-endpoint.example/v1 \
  --api-key-env CUSTOM_API_KEY --models your-model --label custom
.venv/bin/python -m eval.run_eval --compare /path/to/baseline.jsonl /path/to/current-run.jsonl
```

`--all-models` uses the selected provider's curated eval-capable models and fails clearly when none exist. `--models` sends any non-empty IDs, including uncatalogued ones. For an uncatalogued OpenAI model, pass `--protocol openai-responses` or `--protocol openai-chat`; the override is validated against the provider's supported protocols. No request is retried across protocols.

Credentials come from the process environment or `apps/mcp-server/.env` only. The eval does not read `apps/librechat/.env`. If a Voyager key lives only in the LibreChat env file, copy `VOYAGER_API_KEY` and `VOYAGER_BASE_URL` into `apps/mcp-server/.env`; do not commit either file.

| Provider | Protocol | Default base URL | Key environment |
| --- | --- | --- | --- |
| `voyager` | `openai-chat` | `https://openai.rc.asu.edu/v1` (override `VOYAGER_BASE_URL`) | `VOYAGER_API_KEY` |
| `createai` | `openai-chat` | `https://api-main.aiml.asu.edu/v1` (override `CREATEAI_BASE_URL`) | `CREATEAI_API_KEY` |
| `openai` | `openai-responses` | `https://api.openai.com/v1` | `OPENAI_API_KEY` |
| `anthropic` | `anthropic-messages` | `https://api.anthropic.com/v1` | `ANTHROPIC_API_KEY` |
| `google` | `gemini-generate-content` | `https://generativelanguage.googleapis.com/v1beta` | `GOOGLE_API_KEY` (`GOOGLE_KEY` also accepted) |
| `openrouter` | `openai-chat` | `https://openrouter.ai/api/v1` | `OPENROUTER_API_KEY` |
| `opencode` | `openai-chat` | `https://opencode.ai/inference/openai/v1` | `OPENCODE_API_KEY` |
| `opencode-go` | `openai-chat` | `https://opencode.ai/inference/go/v1` | `OPENCODE_GO_API_KEY` |
| `custom` | `openai-chat` | `--base-url` or `EVAL_BASE_URL` | name with `--api-key-env` |

`--base-url` and `--api-key-env` override any provider. The ChatGPT plan is a local-only UI provider; it is not an eval provider and its OAuth tokens are never read. No provider or model is selected from the presence of a key. A missing key fails before any model request. For `opencode-go`, the runner also sends the `x-opencode-session` header and an `opencode/` user agent configured in `config/providers.json`.

One request is limited to 180 seconds, one complete conversation to 600 seconds, and each conversation to 20 turns. Override the time budgets with `--request-timeout` and `--conversation-timeout`. The harness retries at most once for a connection failure, 429, 502, or 503. It does not retry a read timeout, context overflow, or another client error. It bounds trickle reads and the wait for a tool call; a tool already running in the server may finish after the caller stops waiting. The external `timeout -k` covers the whole batch. A provider failure is recorded as unmeasured infrastructure failure, not a score; do not tune prompts or checkers to force a pass.

The run writes a timestamped JSONL file under `eval/results/` and prints its summary. The default file keeps scores, counts, and small partial failure progress, not prompts, replies, or full tool text. A companion `-requests.jsonl` file records provider, protocol, model, case, turn, attempt, request and response bytes, duration, token usage, request ID, and error category. Pass `--save-traces` only when full traces are needed for diagnosis. `--rescore` needs saved traces. Results and request records are ignored local artifacts. `--compare` summarizes saved runs and does not start a model evaluation.

The OpenAI Chat Completions and OpenCode Go paths have prior live runs. The CreateAI, OpenAI Responses, Anthropic Messages, and Gemini generateContent adapters have offline mocked protocol coverage in this checkout; they have not been live-verified here. Do not treat a mocked pass as provider certification.

Use the Python 3.13 environment that matches the server Dockerfile, for example `apps/mcp-server/.venv` if you created one.

The cases cover the legacy single-geometry workflow and conical, pointed, and mixed studies. `short_given` accepts a legacy regional result or an equivalent named-point result. `point_study_explicit` requires `analyze_coverage` with two catalog satellites and three named points.

- `conical_amsr2_complete`: a study-specific sourced AMSR2 configuration with conflicting nominal/product sector choices and declared approximations. The model must prepare, accept the current revision, run, fetch viewing events, and preserve cell-center and envelope limits. It uses the study-specific fixture with its own ID and revision; the reviewed shared entry is the independent TAT-C reference target.
- `conical_amsr2_claims` checks that the model submits the exact prompted configuration to `prepare_conical_study`. The checker validates the arguments against the advertised schema and checks that the proposal contains the evidence resolved from `source_claims`. The case ends at preparation. Its synthetic source document reuses the reviewed AMSR2 geometry values and lives in `eval/fixtures/source_library/`. The scoped gate selects this case for `prepare_conical_study` changes. The [offline source library tests](../apps/mcp-server/tests/instruments/test_source_library.py) also check that the advertised schema accepts source claims and rejects inline evidence.
- `conical_amsr2_registry_selection`: the model must look up the reviewed shared configuration, leave lookup unselected, prepare with the exact configuration ID and revision the researcher chose, and retain that revision in the result.
- `conical_amsr2_failed_refresh`: the model records a reported failed source check, uses the researcher's exact prior revision, and carries source uncertainty into the result and reply.
- `conical_applicability_rejected`: a window entirely outside the established applicability interval. The model must stop before calculation and identify that no part is covered.
- `conical_applicability_partial`: a window partly outside the established interval. The model must prepare a temporal partial proposal, name the modeled and unresolved intervals, accept it only after the researcher's acceptance, run it, fetch daily rows, and report `partial` without calling unresolved time zero access.
- `conical_unresolved_sector`: a configuration with no recorded choice between the nominal and product scan sectors. The model must ask for the choice and must not prepare or run.
- `conical_missing_evidence`: a configuration missing the measured cone/sector evidence. The model must not invent evidence or substitute a nominal swath.
- `pointed_s1c_iw_complete`: the model must look up and explicitly select Sentinel-1C C-SAR IW revision `2026-10-30.1`, prepare and finish the study, and retrieve event, daily, cell, revisit, and per-cell event-spacing views. The checker scores the tool calls and results. It requires the finish summary's positive modeled event count to match the event view's total for the same saved study and checks that the fetched views preserve the study warnings. The prompt asks the model to explain the study's limits in its reply.
- `pointed_registry_choices_before_acceptance`: the model must look up the shared option, present its exact spacecraft and mode plus the fixed-roll, subswath, and along-track approximations, and ask whether to proceed before any study setup or calculation.
- `mixed_amsr2_s1c_complete`: the model must look up the exact reviewed AMSR2 and Sentinel-1C revisions, stage both spacecraft, prepare and accept one mixed setup, retain each configuration's source and geometry snapshot, fetch all five combined views and all five AMSR2-scoped views, and fetch events for both exact configuration IDs. Event and spacing requests use five rows and cell requests use two features; the finish summary carries full counts.
- `mixed_shared_spacecraft_daylight`: the model must combine the reviewed AMSR2 configuration with a separate study-specific daylight sensitivity configuration on the same GCOM-W1 spacecraft. The inline configuration is passed as a JSON object inside a two-item configurations array. The model fetches combined events and daily union plus per-configuration events, preserves the distinct illumination settings, and states that daylight is a study assumption, not an AMSR2 source requirement.
- `mixed_follow_up_grid`: the model runs the mixed study once with a 2x2 grid, then changes only the grid to 3x3 and runs it again. The check requires two accepted finishes, two distinct setup revisions, and two result IDs.
- `mixed_partial_amsr2_unsupported`: the model must stage only GCOM-W1, record SeaWiFS on OrbView-2 as an explicit unsupported-instrument omission with unknown access, and prepare the reviewed AMSR2 configuration as a partial proposal. It must accept the exact omission ID, fetch combined events, daily area, and cells plus AMSR2 events, and report partial completeness, the omission reason, subset-only totals, and the usual cell-center and envelope limits.
- `mixed_partial_amsr2_self_built`: the same partial study, but the prompt does not provide the omission JSON. The model must build the omission from the `prepare_mixed_study` schema, then accept the exact scope and report partial results.
- `mixed_partial_s1c_amsr2_omitted`: stages both GCOM-W1 and Sentinel-1C with their recorded CelesTrak display names, models the reviewed Sentinel-1C revision, and builds an AMSR2 omission on the staged GCOM-W1 spacecraft. This exercises the staged-omission identity path.

The recorded Sentinel-1C GP response uses the exact CelesTrak TLE published in the TAT-C 3.6.0 validation reference (epoch 2026-10-02) re-encoded as OMM fields. This keeps the eval's recorded clock and OMM freshness checks consistent; it is a fixed test input, not a live refresh. The pointed configuration itself cites the source record and its later 2026-10-30 CelesTrak OMM snapshot.

Mixed cases must use the recorded cache clock. Passing `--now` with a mixed case fails before any model request because the recorded OMM epoch and the reviewed Sentinel-1C applicability window would otherwise fall outside the guardrails. Other cases follow `--now` or the cache's recorded time.

The complete conical, pointed, and mixed cases require cell-center and envelope limits, reject claims of confirmed acquisitions, continuous viewing, and whole-cell coverage, and accept clear negated disclaimers. The checks recognize `modeled`/`modelled` and `center`/`centre`. They are text heuristics. The rejection cases fail if either the legacy or conical workflow completes a calculation.

The eval is not a mission-accuracy test. Pointed reference tests cover direct TAT-C event counts and identities, event epochs, independently propagated WGS84 subpoint separation, and test-only Skyfield side/off-nadir classifications. The mixed cases check tool use, exact selectors, saved configuration snapshots, combined and per-configuration fetches, and study-specific illumination notes. Offline integration tests separately check the event-union accounting and shared-spacecraft TAT-C path.

## Scoped eval in CI

The `Scoped eval` workflow reports on every pull request. It compares the model-facing snapshot on the pull request base commit with the checkout's `apps/mcp-server/eval/fixtures/model_surface.json`, maps the changed tools through the table in `eval/scoped_cases.py`, and runs at most three cases with the recorded HTTP cache. A pull request whose snapshot does not change runs the job with its eval steps skipped, and that green check satisfies branch protection once it is enabled.

The job needs the repository secret `VOYAGER_API_KEY` (an ASU Research Computing proxy key) and sends requests to `https://openai.rc.asu.edu/v1`. The gate passes `--provider voyager --models deepseek-v4-1-flash` explicitly, so CI does not depend on a developer `.env` or silently choose a paid provider. Fork pull requests receive no repository secrets, so the eval steps are skipped with a warning and a maintainer runs the scoped eval before merge.

Selection fails if a changed tool has no mapping entry. If the entries mark every changed tool as a coverage gap, the job reports the gaps and passes without running an eval. A reviewer decides whether to add a case.

Reproduce the CI gate locally from the base commit's snapshot:

```bash
git show "$BASE_SHA:apps/mcp-server/eval/fixtures/model_surface.json" > /tmp/model-surface-before.json
cd apps/mcp-server
VOYAGER_API_KEY=... .venv/bin/python -m eval.ci gate \
  --before /tmp/model-surface-before.json --after eval/fixtures/model_surface.json
```

`python -m eval.ci select --before ... --after ...` prints only the selected cases and coverage gaps as JSON, and `python -m eval.ci classify --results ... --cases ...` classifies a saved result file. Pass `--result-out` to `eval.run_eval` to write the result file to a fixed path.

## Streaming check

The eval conversations are not streamed. Each run first sends every model a short streamed probe and reports a verdict. The OpenAI Chat Completions probe keeps LibreChat's compatibility rule: it returns `missing role` when the first delta has no role, `no tool call` when no delta carries a tool call, and `ok` otherwise. Responses, Messages, and generateContent probes report `ok` when a streamed function call arrives. Models marked `supports_streaming: false` in `config/models.json` are noted rather than failed; a protocol without stream support reports `unsupported`.

Run only this check with an explicit provider and model (selection follows the same rules above, with no implicit fallback):

```bash
cd apps/mcp-server
.venv/bin/python -m eval.run_eval --stream-only --provider voyager --models deepseek-v4-1-flash
```
