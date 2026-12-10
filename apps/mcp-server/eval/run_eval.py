"""Tool-calling eval for the TATC MCP server.

Each model gets the server's real tool list and instructions, the way
LibreChat presents them (tools named <tool>_mcp_tatc, server instructions
in the system message), and works through the coverage, conical, pointed,
and mixed study cases. Tool calls run in-process against the real server
through a FastMCP client; CelesTrak and OSCAR responses replay from a
recorded cache. Checks score what the server actually computed.

The eval reads the neutral provider/model catalog under config/. It does not
import LibreChat, its YAML, its Node renderer, or MongoDB. Credentials come
from the process environment or apps/mcp-server/.env.

Usage, from apps/mcp-server:
    .venv/bin/python -m eval.run_eval --provider voyager --models deepseek-v4-1-flash --label baseline
    .venv/bin/python -m eval.run_eval --provider opencode-go --models deepseek-v4.1-flash --label trial
    .venv/bin/python -m eval.run_eval --compare eval/results/a.jsonl eval/results/b.jsonl
    .venv/bin/python -m eval.run_eval --stream-only --provider voyager --models deepseek-v4-1-flash
    .venv/bin/python -m eval.run_eval --write-snapshot

Provider selection is explicit: --provider, then EVAL_PROVIDER in the
process environment, then EVAL_PROVIDER in apps/mcp-server/.env. Model
selection is --models, --all-models, then EVAL_MODEL only when it belongs to
the selected provider. No provider or model is assumed.
"""

import argparse
import asyncio
import contextvars
import json
import shutil
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from fastmcp import Client

from src.instruments.configuration_registry import isolated_refresh_state

from . import reporting
from .cases import Call, Clock, Trace, build_cases
from .http_replay import HttpReplay
from .model_client import (
    ConversationTimeout,
    ContextOverflow,
    ModelCallError,
    ModelClient,
    PROVIDER_CHOICES,
    RequestTimeout,
    SUPPORTED_PROTOCOLS,
    _env_value as _model_env_value,
    _error_category,
    _provider_credentials,
    _remaining,
    judge_stream as _model_judge_stream,
    provider_models,
    resolve_protocol,
    resolve_provider,
    select_models,
)

# Reexported for tests and callers that import them from the eval entrypoint.
_env_value = _model_env_value
judge_stream = _model_judge_stream


HERE = Path(__file__).resolve().parent
ENV_FILE = HERE.parent / ".env"
RESULTS = HERE / "results"
SNAPSHOT = HERE / "fixtures" / "model_surface.json"
# The claim-form eval case cites the committed fixture library; the harness
# combines it with the production source library for the run.
SOURCE_LIBRARY_FIXTURE = HERE / "fixtures" / "source_library"
PRODUCTION_SOURCE_LIBRARY = HERE.parent / "data" / "sources"
SUFFIX = "_mcp_tatc"
MAX_TURNS = 20
REQUEST_TIMEOUT = 180
CONVERSATION_TIMEOUT = 600
STREAM_PROMPT = "Look up the ISS with the satellite search tool."


def _selected_models(args: argparse.Namespace) -> List[str]:
    """Backward-compatible wrapper around explicit provider/model selection."""
    provider_id, _provider = resolve_provider(args)
    return select_models(args, provider_id)


def _list_tools(server):
    """List the real server's tools through the in-process FastMCP client."""

    async def run():
        async with Client(server.mcp) as client:
            return await client.list_tools()

    return asyncio.run(run())


def model_surface(hide: Sequence[str] = ()) -> Dict[str, Any]:
    """Build the model-facing surface the eval sends to a model.

    Returns the tool list exactly as it reaches the model (LibreChat's
    ``_mcp_tatc`` suffix, description, input schema) and the server
    instructions as the system message presents them. The eval runner and
    the committed snapshot fixture both call this, so the snapshot cannot
    describe a different surface than the one models see. Volatile values
    such as the eval clock stay out; callers add them around this surface.
    ``hide`` drops tools the way the runner's ``--hide`` option does.
    """
    import src.server as server

    hidden = set(hide)
    return {
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": tool.name + SUFFIX,
                    "description": tool.description or "",
                    "parameters": tool.inputSchema,
                },
            }
            for tool in _list_tools(server)
            if tool.name not in hidden
        ],
        "server_instructions": (
            "## MCP Server Instructions\n### tatc\n" + server.SERVER_INSTRUCTIONS
        ),
    }


def snapshot_text(surface: Dict[str, Any]) -> str:
    """Serialize the model-facing surface for the committed snapshot."""
    return json.dumps(surface, indent=2, sort_keys=True) + "\n"


class Harness:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        hide: Sequence[str],
        clock: Clock,
        *,
        provider_id: str = "voyager",
        provider: Optional[Dict[str, Any]] = None,
        protocol: str = "openai-chat",
        request_timeout: float = REQUEST_TIMEOUT,
        conversation_timeout: float = CONVERSATION_TIMEOUT,
        user_agent: str = "tatc-ai-eval/1.0",
        session_id: str = "",
        reasoning_effort: Optional[str] = None,
    ):
        import src.coverage.generic_coverage as gc
        import src.server as server
        import src.instruments.source_library as source_library

        # Pin "now" for OMM freshness so a replayed cache keeps validating.
        original = gc._validate_omm_freshness
        gc._validate_omm_freshness = lambda records, norad, now=None: original(
            records, norad, clock.now
        )
        # Combine the eval fixture document with the production library so
        # the claim-form case and the reviewed registry records both resolve.
        self._source_library = tempfile.TemporaryDirectory(
            prefix="tatc-eval-sources-"
        )
        self.source_library_dir = Path(self._source_library.name)
        self._source_library_module = source_library
        self._previous_sources_dir = source_library.SOURCES_DIR
        for tree, name in (
            (SOURCE_LIBRARY_FIXTURE, "fixture"),
            (PRODUCTION_SOURCE_LIBRARY, "production"),
        ):
            for source in sorted(tree.rglob("*.json")):
                target = self.source_library_dir / name / source.relative_to(tree)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        source_library.SOURCES_DIR = self.source_library_dir
        self.server = server
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.clock = clock
        self.request_timeout = request_timeout
        self.conversation_timeout = conversation_timeout
        self.user_agent = user_agent
        self.session_id = session_id
        self.reasoning_effort = reasoning_effort
        tools = model_surface(hide)
        self.tool_names = [
            tool["function"]["name"][: -len(SUFFIX)] for tool in tools["tools"]
        ]
        self.tools = tools["tools"]
        # LibreChat appends server instructions to the system message; it
        # adds no date by default, so the eval states "now" explicitly.
        # The instructions block itself comes from model_surface.
        self.system = (
            f"Current date and time: {clock.now.strftime('%Y-%m-%d %H:%M')} UTC.\n\n"
            + tools["server_instructions"]
        )
        self.client = ModelClient(
            provider_id,
            provider or {"max_output_tokens": 8192},
            self.base_url,
            self.api_key,
            protocol,
            request_timeout=request_timeout,
            conversation_timeout=conversation_timeout,
            user_agent=user_agent,
            session_id=session_id,
            reasoning_effort=reasoning_effort,
        )
        self.client.tools = self.tools

    def close(self) -> None:
        """Restore the production library before removing the staged copy."""
        self._source_library_module.SOURCES_DIR = self._previous_sources_dir
        self._source_library.cleanup()

    def call_tool(
        self, name: str, args: Dict[str, Any], *, deadline: Optional[float] = None
    ):
        """Run one MCP tool call inside the conversation's hard deadline."""
        deadline = deadline or time.monotonic() + self.conversation_timeout
        result: Dict[str, Any] = {}

        def run():
            try:
                async def call():
                    async with Client(self.server.mcp) as client:
                        return await client.call_tool(name, args, raise_on_error=False)

                result["value"] = asyncio.run(call())
            except BaseException as exc:  # handed back to the conversation thread
                result["error"] = exc

        context = contextvars.copy_context()
        thread = threading.Thread(target=lambda: context.run(run), daemon=True)
        thread.start()
        thread.join(max(0.0, _remaining(deadline)))
        if thread.is_alive():
            raise ConversationTimeout(
                f"tool {name} exceeded the conversation budget"
            )
        if "error" in result:
            raise result["error"]
        value = result["value"]
        text = "\n".join(getattr(part, "text", "") for part in value.content)
        return value.is_error, text

    def chat(
        self,
        model: str,
        messages: List[Dict[str, Any]],
        *,
        deadline: Optional[float] = None,
        case_id: Optional[str] = None,
        turn: Optional[int] = None,
        recorder: Any = None,
        state: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        deadline = deadline or time.monotonic() + self.conversation_timeout
        record = None
        if recorder is not None:
            record = lambda **row: recorder(
                model=model, case=case_id, turn=turn, **row
            )
        return self.client.chat(
            model,
            messages,
            state=state if state is not None else {},
            deadline=deadline,
            record=record,
        )

    def probe_stream(self, model: str) -> str:
        return self.client.probe_stream(model, self.tools, self.system)

    def converse(
        self,
        model: str,
        prompt: str,
        *,
        case_id: Optional[str] = None,
        recorder: Any = None,
        deadline: Optional[float] = None,
    ) -> Trace:
        trace = Trace(prompt=prompt)
        deadline = deadline or time.monotonic() + self.conversation_timeout
        state: Dict[str, Any] = {}
        messages: List[Dict[str, Any]] = [
            {"role": "system", "content": self.system},
            {"role": "user", "content": prompt},
        ]
        for _ in range(MAX_TURNS):
            if _remaining(deadline) <= 0:
                trace.stop = "timeout"
                trace.error_category = "timeout"
                trace.error = "conversation budget expired before the next turn"
                return trace
            trace.turns += 1
            try:
                message = self.chat(
                    model,
                    messages,
                    deadline=deadline,
                    case_id=case_id,
                    turn=trace.turns,
                    recorder=recorder,
                    state=state,
                )
            except ContextOverflow:
                trace.stop = "context_overflow"
                return trace
            except (RequestTimeout, ConversationTimeout) as exc:
                trace.stop = "timeout"
                trace.error_category = "timeout"
                trace.error = str(exc)[:300]
                return trace
            except ModelCallError as exc:
                if exc.category == "incomplete":
                    # A truncated provider reply is a failed measured run, not
                    # an infrastructure outage; score its checks like a completed
                    # but unusable answer so the CI gate can block.
                    trace.stop = "incomplete"
                    trace.error = str(exc)[:300]
                    return trace
                trace.stop = "infra_error"
                trace.error_category = exc.category
                trace.error = str(exc)[:300]
                return trace
            calls = message.get("tool_calls") or []
            if not calls:
                trace.final = message.get("content") or ""
                trace.stop = "answered"
                return trace
            assistant_message = {
                "role": "assistant",
                "content": message.get("content") or "",
                "tool_calls": calls,
            }
            if message.get("gemini_parts"):
                assistant_message["gemini_parts"] = message["gemini_parts"]
            if message.get("reasoning_details") is not None:
                assistant_message["reasoning_details"] = message["reasoning_details"]
            messages.append(assistant_message)
            for tool_call in calls:
                if _remaining(deadline) <= 0:
                    trace.stop = "timeout"
                    trace.error_category = "timeout"
                    trace.error = "conversation budget expired before a tool call"
                    return trace
                call_id = tool_call.get("id") or uuid.uuid4().hex[:12]
                tool_call["id"] = call_id
                raw_name = tool_call["function"]["name"]
                name = raw_name[: -len(SUFFIX)] if raw_name.endswith(SUFFIX) else raw_name
                try:
                    raw_arguments = tool_call["function"].get("arguments")
                    args = json.loads(
                        "{}" if raw_arguments is None else raw_arguments
                    )
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be a JSON object")
                except ValueError as exc:
                    args, error, text = (
                        {},
                        True,
                        f"Error: tool arguments were not valid JSON: {exc}",
                    )
                else:
                    if name not in self.tool_names:
                        error, text = True, f"Error: tool not found: {raw_name}"
                    else:
                        try:
                            error, text = self.call_tool(name, args, deadline=deadline)
                        except ConversationTimeout as exc:
                            trace.stop = "timeout"
                            trace.error_category = "timeout"
                            trace.error = str(exc)[:300]
                            trace.calls.append(
                                Call(name, args, True, f"Error: {exc}", None)
                            )
                            return trace
                        except Exception as exc:
                            # Keep the small partial record instead of losing
                            # the calls made before a tool client failure.
                            trace.stop = "infra_error"
                            trace.error_category = _error_category(exc)
                            trace.error = str(exc)[:300]
                            trace.calls.append(
                                Call(name, args, True, f"Error: {exc}", None)
                            )
                            return trace
                parsed = None
                if not error:
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        pass
                trace.calls.append(
                    Call(
                        name,
                        args,
                        error,
                        text,
                        parsed if isinstance(parsed, dict) else None,
                    )
                )
                messages.append(
                    {"role": "tool", "tool_call_id": call_id, "content": text}
                )
        trace.stop = "turn_limit"
        return trace


def probe_streams(
    harness: Harness,
    models: Sequence[str],
    no_streaming: Sequence[str] = (),
) -> List[str]:
    """Report one line per model; known no-stream models are noted, not failed."""
    with ThreadPoolExecutor(len(models)) as pool:
        verdicts = list(pool.map(harness.probe_stream, models))
    lines = []
    for model, verdict in zip(models, verdicts):
        if model in no_streaming:
            note = " (disableStreaming)"
        elif verdict == "ok":
            note = ""
        elif verdict.startswith("unsupported"):
            note = "  <- unsupported"
        else:
            note = "  <- FAIL"
        lines.append(f"stream: {model:32} {verdict}{note}")
    return lines


def _converse_with_case_state(
    harness: Harness, model: str, case, recorder: Any = None
) -> Trace:
    """Keep mutable registry refreshes local to each concurrent eval conversation."""
    with isolated_refresh_state():
        return harness.converse(
            model,
            case.prompt,
            case_id=getattr(case, "id", None),
            recorder=recorder,
        )


def summarize(paths: Sequence[Path]) -> None:
    reporting.summarize(paths)


def rescore(paths: Sequence[Path]) -> None:
    reporting.rescore(paths, build_cases)


def run(args: argparse.Namespace) -> None:
    replay = HttpReplay(offline=args.offline)
    replay.install()
    clock = Clock(
        datetime.fromisoformat(args.now)
        if getattr(args, "now", None)
        else replay.recorded_at
    )
    provider_id, provider = resolve_provider(args)
    models = select_models(args, provider_id)
    base_url, api_key = _provider_credentials(args)
    protocols = {
        resolve_protocol(
            provider_id,
            provider,
            model,
            getattr(args, "protocol", None),
        )
        for model in models
    }
    if len(protocols) != 1:
        raise ValueError(
            "Selected models require different protocols "
            f"({', '.join(sorted(protocols))}); run them separately or pass "
            "--protocol only when every selected model supports it."
        )
    protocol = protocols.pop()
    reasoning_effort = getattr(args, "reasoning_effort", None)
    if reasoning_effort and protocol not in ("openai-chat", "openai-responses"):
        raise ValueError(
            f"--reasoning-effort is not supported by protocol {protocol!r}. "
            "Remove it or select an OpenAI-compatible protocol."
        )
    cases = [case for case in build_cases(clock) if not args.cases or case.id in args.cases]
    if getattr(args, "now", None) and any("mixed" in case.tags for case in cases):
        raise ValueError(
            "Mixed cases use the recorded CelesTrak clock and the reviewed "
            "Sentinel-1C applicability window. Remove --now or exclude the mixed cases."
        )
    user_agent = provider.get("user_agent") or "tatc-ai-eval/1.0"
    session_id = str(uuid.uuid4()) if provider.get("session_header") else ""
    no_streaming = {
        entry["id"]
        for entry in provider_models(provider_id)
        if not entry.get("supports_streaming", True)
    }
    harness = Harness(
        base_url,
        api_key,
        args.hide,
        clock,
        provider_id=provider_id,
        provider=provider,
        protocol=protocol,
        request_timeout=args.request_timeout,
        conversation_timeout=args.conversation_timeout,
        user_agent=user_agent,
        session_id=session_id,
        reasoning_effort=reasoning_effort,
    )
    try:
        streams = probe_streams(harness, models, no_streaming)
    except Exception:
        harness.close()
        raise
    if args.stream_only:
        print("\n".join(streams))
        harness.close()
        return
    # Run each case and repeat with the selected models together.
    jobs = [
        (model, case, repeat)
        for case in cases
        for repeat in range(args.repeats)
        for model in models
    ]

    RESULTS.mkdir(exist_ok=True)
    if getattr(args, "result_out", None):
        out = Path(args.result_out)
        out.parent.mkdir(parents=True, exist_ok=True)
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = RESULTS / f"{stamp}-{args.label}.jsonl"
    request_log = out.with_name(out.stem + "-requests.jsonl")
    lock = threading.Lock()
    print(
        f"{len(jobs)} conversations, provider: {provider_id}, protocol: {protocol}, "
        f"reasoning effort: {reasoning_effort or 'provider default'}, "
        f"tools: {', '.join(harness.tool_names)}",
        flush=True,
    )
    print(f"request records: {request_log}", flush=True)

    def record_request(**row):
        entry = {
            "provider": provider_id,
            "protocol": protocol,
            "reasoning_effort": reasoning_effort,
            "model": row["model"],
            "case": row["case"],
            "turn": row["turn"],
            "attempt": row["attempt"],
            "bytes": {
                "request": row["request_bytes"],
                "response": row["response_bytes"],
            },
            "duration_seconds": round(row["duration"], 3),
            "usage": row["usage"],
            "request_id": row["request_id"],
            "error_category": row["error_category"],
        }
        with lock:
            with request_log.open("a") as handle:
                handle.write(json.dumps(entry, default=str) + "\n")

    def job(item):
        model, case, repeat = item
        started = time.time()
        record = {
            "label": args.label,
            "provider": provider_id,
            "protocol": protocol,
            "reasoning_effort": reasoning_effort,
            "model": model,
            "case": case.id,
            "tags": case.tags,
            "repeat": repeat,
        }
        try:
            trace = _converse_with_case_state(harness, model, case, record_request)
            if trace.error_category:
                record.update(
                    status="infra_error",
                    error_category=trace.error_category,
                    stop=trace.stop,
                    turns=trace.turns,
                    tool_calls=len(trace.calls),
                    partial={
                        "stop": trace.stop,
                        "turns": trace.turns,
                        "tool_calls": [
                            {"name": call.name, "error": call.error}
                            for call in trace.calls
                        ],
                    },
                )
            else:
                try:
                    checks = case.checks(trace, clock)
                except Exception as exc:
                    # A checker that raises is a broken check, not an
                    # unmeasured provider run. The gate treats this as a
                    # checker failure and blocks.
                    record.update(
                        status="checker_error",
                        error_category="checker_error",
                        checker_exception=f"{type(exc).__name__}: {exc}",
                    )
                else:
                    record.update(reporting.scored_fields(trace, checks))
            if args.save_traces:
                record["trace"] = asdict(trace)
        except Exception as exc:  # infra failures are reported, not scored
            record.update(
                status="infra_error",
                error_category=_error_category(exc),
            )
        record["seconds"] = round(time.time() - started, 1)
        with lock:
            with out.open("a") as handle:
                handle.write(json.dumps(record, default=str) + "\n")
            if record["status"] == "checker_error":
                mark = "check"
            elif record["status"] != "ok":
                mark = "infra"
            else:
                mark = "PASS" if record["passed"] else "fail"
            print(
                f"{mark:5} {model:32} {case.id:15} r{repeat} {record['seconds']}s",
                flush=True,
            )

    try:
        with ThreadPoolExecutor(args.workers) as pool:
            list(pool.map(job, jobs))
    finally:
        replay.save()
        harness.close()
    summarize([out])
    print("\n" + "\n".join(streams))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--label", default="run", help="name for this tool set in the results")
    model_selection = parser.add_mutually_exclusive_group()
    parser.add_argument(
        "--provider",
        choices=PROVIDER_CHOICES,
        help="model provider; no default. Falls back to EVAL_PROVIDER",
    )
    parser.add_argument(
        "--base-url",
        help="override the provider base URL",
    )
    parser.add_argument(
        "--api-key-env",
        help="environment variable holding the API key when the provider needs an override",
    )
    parser.add_argument(
        "--protocol",
        choices=SUPPORTED_PROTOCOLS,
        help="override the wire protocol when the provider supports another one",
    )
    model_selection.add_argument(
        "--models",
        nargs="+",
        help="explicit model IDs for the selected provider; no default",
    )
    model_selection.add_argument(
        "--all-models",
        action="store_true",
        help="run every curated eval-capable model for the selected provider",
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=["low", "medium", "high", "max"],
        help="optional reasoning effort sent to OpenAI-compatible protocols",
    )
    parser.add_argument("--cases", nargs="+", help="case IDs to run, default all")
    parser.add_argument(
        "--result-out",
        type=Path,
        help="write the result JSONL to this path instead of a timestamped name",
    )
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--request-timeout",
        type=float,
        default=REQUEST_TIMEOUT,
        help="wall-clock seconds for one model request (default 180)",
    )
    parser.add_argument(
        "--conversation-timeout",
        type=float,
        default=CONVERSATION_TIMEOUT,
        help="wall-clock seconds for one complete conversation (default 600)",
    )
    parser.add_argument(
        "--save-traces",
        action="store_true",
        help="keep full prompts, replies, and tool text in the result file",
    )
    parser.add_argument("--hide", nargs="+", default=[], help="server tools to leave out")
    parser.add_argument("--stream-only", action="store_true", help="only run the streaming probe")
    parser.add_argument("--offline", action="store_true", help="fail on HTTP responses not in the cache")
    parser.add_argument("--now", help="freeze the eval clock at this ISO UTC time")
    parser.add_argument("--compare", nargs="+", type=Path, help="summarize saved result files and exit")
    parser.add_argument("--rescore", action="store_true", help="with --compare, recheck traces first")
    parser.add_argument(
        "--write-snapshot",
        action="store_true",
        help="record the model-facing surface in the committed snapshot and exit",
    )
    args = parser.parse_args(argv)
    if args.request_timeout <= 0 or args.conversation_timeout <= 0:
        parser.error("request and conversation timeouts must be positive")
    if args.write_snapshot:
        if args.hide:
            parser.error("--write-snapshot records the full surface; do not pass --hide")
        SNAPSHOT.write_text(snapshot_text(model_surface()))
        print(f"wrote model-facing surface snapshot: {SNAPSHOT}")
        return 0
    if args.compare:
        if args.rescore:
            rescore(args.compare)
        summarize(args.compare)
        return 0
    try:
        run(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
