"""Result rows, summaries, comparisons, and rescoring for the eval."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Sequence

from .cases import Call, Case, Clock, Trace
from .http_replay import HttpReplay


def scored_fields(trace: Trace, checks: Dict[str, bool]) -> Dict[str, Any]:
    """Build the result row fields a scored conversation carries."""
    summary_id = next(
        (
            call.parsed["result_id"]
            for call in reversed(trace.calls)
            if call.parsed and call.parsed.get("result_id")
        ),
        None,
    )
    return {
        "status": "ok",
        "passed": all(checks.values()),
        "checks": checks,
        "tool_errors": sum(call.error for call in trace.calls),
        "tool_calls": len(trace.calls),
        "turns": trace.turns,
        "stop": trace.stop,
        "reported_result_id": bool(summary_id and summary_id in trace.final),
    }


def load(paths: Sequence[Path]) -> List[Dict[str, Any]]:
    rows = []
    for path in paths:
        rows.extend(
            json.loads(line)
            for line in Path(path).read_text().splitlines()
            if line.strip()
        )
    return rows


def rate(rows: List[Dict[str, Any]], key: str = "passed") -> str:
    scored = [row for row in rows if row["status"] == "ok"]
    if not scored:
        return "  -  "
    return f"{100 * sum(bool(row[key]) for row in scored) / len(scored):3.0f}%"


def summarize(paths: Sequence[Path]) -> None:
    rows = load(paths)
    labels = sorted({row["label"] for row in rows})
    cases = sorted({row["case"] for row in rows})
    models = sorted(
        {
            (
                row.get("provider") or "unknown",
                row.get("protocol") or "unknown",
                row["model"],
            )
            for row in rows
        }
    )
    protocol_counts = Counter((provider, model_id) for provider, _protocol, model_id in models)
    by = defaultdict(list)
    for row in rows:
        model_key = (
            row.get("provider") or "unknown",
            row.get("protocol") or "unknown",
            row["model"],
        )
        by[(row["label"], model_key, row["case"])].append(row)
        by[(row["label"], model_key, "*")].append(row)
        by[(row["label"], "*", row["case"])].append(row)
        by[(row["label"], "*", "*")].append(row)
    model_labels = {}
    for provider, protocol, model_id in models:
        if provider == "unknown":
            model_labels[(provider, protocol, model_id)] = model_id
        elif protocol_counts[(provider, model_id)] > 1:
            model_labels[(provider, protocol, model_id)] = (
                f"{provider}/{protocol}/{model_id}"
            )
        else:
            model_labels[(provider, protocol, model_id)] = f"{provider}/{model_id}"
    model_width = max(
        34,
        max((len(label) for label in model_labels.values()), default=0) + 2,
    )
    for label in labels:
        print(f"\n== {label}: pass rate by model and case")
        print(
            f"{'model':<{model_width}}"
            + "".join(f"{case[:12]:>13}" for case in cases)
            + f"{'all':>7}{'errs/run':>10}"
        )
        for model in models:
            provider, protocol, model_id = model
            model_label = model_labels[model]
            group = by[(label, model, "*")]
            scored = [row for row in group if row["status"] == "ok"]
            errors = (
                sum(row["tool_errors"] for row in scored) / len(scored)
                if scored
                else 0
            )
            checker_errors = sum(
                1 for row in group if row["status"] == "checker_error"
            )
            infra = len(group) - len(scored) - checker_errors
            line = f"{model_label:<{model_width}}" + "".join(
                f"{rate(by[(label, model, case)]):>13}" for case in cases
            )
            note = f"  ({infra} infra)" if infra else ""
            if checker_errors:
                note += f"  ({checker_errors} checker error)"
            print(line + f"{rate(group):>7}{errors:>10.1f}" + note)
        print(
            f"{'ALL':<{model_width}}"
            + "".join(
                f"{rate(by[(label, '*', case)]):>13}" for case in cases
            )
            + f"{rate(by[(label, '*', '*')]):>7}"
        )
        print(
            "result ID reported in reply: "
            f"{rate(by[(label, '*', '*')], 'reported_result_id').strip()}"
        )
    if len(labels) > 1:
        print("\n== failed checks by label")
        for label in labels:
            counts = defaultdict(int)
            for row in by[(label, "*", "*")]:
                for name, ok in (row.get("checks") or {}).items():
                    counts[name] += not ok
            print(
                f"{label}: "
                + ", ".join(f"{key} {value}" for key, value in sorted(counts.items()))
            )


def rescore(
    paths: Sequence[Path],
    case_builder: Callable[[Clock], List[Case]],
) -> None:
    """Recheck saved traces with the current cases, rewriting the files."""
    clock = Clock(HttpReplay(offline=True).recorded_at)
    cases = {case.id: case for case in case_builder(clock)}
    for path in paths:
        rows = load([path])
        for row in rows:
            if (
                row["status"] not in ("ok", "checker_error")
                or row["case"] not in cases
                or "trace" not in row
            ):
                continue
            raw = row["trace"]
            trace = Trace(
                prompt=raw["prompt"],
                calls=[Call(**call) for call in raw["calls"]],
                final=raw["final"],
                turns=raw["turns"],
                stop=raw["stop"],
            )
            try:
                checks = cases[row["case"]].checks(trace, clock)
            except Exception as exc:
                row.pop("passed", None)
                row.pop("checks", None)
                row.update(
                    status="checker_error",
                    error_category="checker_error",
                    checker_exception=f"{type(exc).__name__}: {exc}",
                )
                continue
            row.pop("checker_exception", None)
            row.pop("error_category", None)
            row.update(scored_fields(trace, checks))
        Path(path).write_text(
            "".join(json.dumps(row, default=str) + "\n" for row in rows)
        )
