# Repository guidance

- Check `tatc` (`tatc.analysis`, `tatc.generation`, `tatc.utils`, `tatc.schemas`) before writing orbit, coverage, swath, or grid math.
- Ask before running live paid LLM evals when `EVAL_PROVIDER`, `EVAL_MODEL`, or credentials are unset.
- Merge pull requests with `scripts/merge-pr.sh <number>` only when checks pass.
- Work on a branch and link an issue (`Closes #number`).
- Pushes to `main` deploy to EC2 and restart LibreChat.
- For model-facing tool or instruction changes, regenerate `apps/mcp-server/eval/fixtures/model_surface.json` with `python -m eval.run_eval --write-snapshot` from `apps/mcp-server`.
