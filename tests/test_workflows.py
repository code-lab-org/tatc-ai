import re
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = REPO_ROOT / ".github" / "workflows"
WORKFLOW_JOBS = {
    path.name: set((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("jobs", {}))
    for path in WORKFLOW_DIR.glob("*.yml")
}


def test_job_ids_are_unique_across_workflows():
    owners = {}
    for workflow, job_ids in sorted(WORKFLOW_JOBS.items()):
        for job_id in sorted(job_ids):
            assert job_id not in owners, (
                f"job {job_id!r} is defined in both {owners[job_id]} and {workflow}"
            )
            owners[job_id] = workflow


@pytest.mark.parametrize(
    ("job_id", "expected_workflow"),
    [
        ("test", "test-mcp-server.yml"),
        ("scoped-eval", "scoped-eval.yml"),
    ],
)
def test_required_jobs_have_one_workflow(job_id, expected_workflow):
    owners = {workflow for workflow, job_ids in WORKFLOW_JOBS.items() if job_id in job_ids}

    assert owners == {expected_workflow}


def _load_workflow(filename):
    return yaml.safe_load((WORKFLOW_DIR / filename).read_text(encoding="utf-8"))


class _Command(NamedTuple):
    argv: tuple[str, ...]
    append_raw: str | None
    unconditional: bool


def _unquote_shell_word(raw: str) -> str:
    """Unquote a shell word using POSIX single/double-quote and backslash rules."""
    out = []
    quote = None
    i = 0
    while i < len(raw):
        ch = raw[i]
        if quote is None:
            if ch == "\\" and i + 1 < len(raw):
                out.append(raw[i + 1])
                i += 2
                continue
            if ch in {"'", '"'}:
                quote = ch
                i += 1
                continue
            out.append(ch)
        elif quote == "'":
            if ch == "'":
                quote = None
            else:
                out.append(ch)
        else:
            if ch == "\\" and i + 1 < len(raw) and raw[i + 1] in {'$', '`', '"', '\\'}:
                out.append(raw[i + 1])
                i += 2
                continue
            if ch == '"':
                quote = None
            else:
                out.append(ch)
        i += 1
    return "".join(out)


REDIR_PREFIX = re.compile(r"\d+(?:>>|>&|<<-|<<|<&|>|<)")
REDIR_TOKEN = re.compile(r"(\d*)(>>|>&|<<-|<<|<&|&>>|&>|>|<)")


def _tokenize_shell_line(line: str) -> list[str]:
    """Tokenize one shell line, preserving raw quotes and word-attached `#`."""
    tokens = []
    i = 0
    n = len(line)
    while i < n:
        while i < n and line[i] in " \t\r\n":
            i += 1
        if i >= n or line[i] == "#":
            break
        if m := REDIR_PREFIX.match(line, i):
            tokens.append(m[0])
            i = m.end()
            continue
        if line[i:i + 3] in {"<<-", "&>>"}:
            tokens.append(line[i:i + 3])
            i += 3
            continue
        if line[i:i + 2] in {"&&", "||", ">>", "<<", ">&", "<&", "&>"}:
            tokens.append(line[i:i + 2])
            i += 2
            continue
        if line[i] in ";|&<>()":
            tokens.append(line[i])
            i += 1
            continue
        start = i
        quote = None
        inline_paren = 0
        while i < n:
            ch = line[i]
            if quote is None:
                if inline_paren == 0:
                    if ch in " \t\r\n;|&<>":
                        break
                    if (
                        ch == ")"
                        and not (i > start and line[i - 1] == "(")
                    ):
                        break
                if line[i:i + 2] in {"$(", "=("}:
                    inline_paren += 1
                    i += 2
                    continue
                if inline_paren > 0:
                    if ch == "(":
                        inline_paren += 1
                    elif ch == ")":
                        inline_paren -= 1
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch in {"'", '"'}:
                    quote = ch
                i += 1
            elif quote == "'":
                if ch == "'":
                    quote = None
                i += 1
            else:
                if ch == "\\" and i + 1 < n:
                    i += 2
                    continue
                if ch == '"':
                    quote = None
                i += 1
        tokens.append(line[start:i])
    return tokens


def _shell_tokens(script):
    heredocs = []
    lines = iter(script.splitlines(keepends=True))
    for line in lines:
        if heredocs:
            if line.rstrip("\n") == heredocs[0]:
                heredocs.pop(0)
            continue

        while line.endswith("\\\n"):
            line = line[:-2] + next(lines, "")
        tokens = _tokenize_shell_line(line)
        heredocs.extend(
            _unquote_shell_word(target)
            for op, target in zip(tokens, tokens[1:])
            if (m := REDIR_TOKEN.fullmatch(op)) and m[2] in {"<<", "<<-"}
        )
        yield from tokens
        yield "\n"


BLOCK_CLOSERS_BY_OPENER = {
    "if": "fi",
    "while": "done",
    "until": "done",
    "for": "done",
    "select": "done",
    "case": "esac",
    "{": "}",
    "(": ")",
}
BLOCK_CONT = {"then", "elif", "else", "do"}
BLOCK_CLOSERS = set(BLOCK_CLOSERS_BY_OPENER.values())


def _flush_chain(chain, *, masked=False):
    has_fallback_or_bg = masked or any(after in {"||", "&"} for _, _, _, _, _, after in chain)
    for argv, append_raw, depth, negated, before, after in chain:
        unconditional = (
            depth == 0
            and not negated
            and before in {";", "&", "\n"}
            and after not in {"|", "||", "&"}
            and not has_fallback_or_bg
        )
        yield _Command(argv, append_raw, unconditional)


def _shell_commands(script):
    """Read the simple commands, redirects, and compound blocks used in workflow steps."""
    words = []
    blocks = []
    separator = "\n"
    chain = []
    chain_masked = False
    for token in _shell_tokens(script):
        if token not in {";", "&", "&&", "||", "|", "\n"}:
            words.append(token)
            continue
        if not words:
            if not blocks:
                if token in {"||", "&"}:
                    chain_masked = True
                if token in {";", "&"} or (token == "\n" and separator not in {"&&", "||", "|"}):
                    if chain:
                        yield from _flush_chain(chain, masked=chain_masked)
                        chain = []
                        chain_masked = False
                    separator = token
                elif token != "\n":
                    separator = token
            elif token != "\n":
                separator = token
            continue

        while words and words[0] in (BLOCK_CLOSERS_BY_OPENER.keys() | BLOCK_CONT | BLOCK_CLOSERS):
            keyword = words.pop(0)
            if keyword in BLOCK_CLOSERS_BY_OPENER:
                blocks.append(BLOCK_CLOSERS_BY_OPENER[keyword])
            elif keyword in BLOCK_CLOSERS and blocks and blocks[-1] == keyword:
                blocks.pop()

        negated = False
        while words and words[0] == "!":
            words.pop(0)
            negated = not negated

        if words and words[-1] == "{" and (len(words) == 1 or words[-2].endswith("()")):
            blocks.append("}")
        elif words:
            cmd_depth = len(blocks)
            argv = []
            append_raw = None
            closed_group = False
            remaining = iter(words)
            for word in remaining:
                if word in {")", "}"} and blocks and blocks[-1] == word:
                    blocks.pop()
                    closed_group = True
                elif m := REDIR_TOKEN.fullmatch(word):
                    fd_str, op = m[1], m[2]
                    target = next(remaining, None)
                    if not closed_group and (
                        op in {"&>", "&>>"} or (op in {">", ">>", ">&"} and fd_str in {"", "1"})
                    ):
                        append_raw = target if op in {">>", "&>>"} else None
                else:
                    argv.append(_unquote_shell_word(word))
            if argv:
                chain.append((tuple(argv), append_raw, cmd_depth, negated, separator, token))

        if not blocks:
            if token in {"||", "&"}:
                chain_masked = True
            if token in {";", "&", "\n"} and chain:
                yield from _flush_chain(chain, masked=chain_masked)
                chain = []
                chain_masked = False

        words = []
        separator = token

    if chain:
        yield from _flush_chain(chain, masked=chain_masked)


def _step_commands(job):
    for step in job["steps"]:
        for command in _shell_commands(step.get("run", "")):
            yield step, command


def _python_module(argv):
    if argv[:2] in {("python", "-m"), ("python3", "-m")}:
        return argv[2:]
    return argv


def _installs_guardrail_deps(command):
    if not command.unconditional:
        return False
    argv = _python_module(command.argv)
    if argv[:2] not in {("pip", "install"), ("pip3", "install")}:
        return False
    packages = {re.split(r"[\[<>=!~]", arg, maxsplit=1)[0].lower() for arg in argv[2:]}
    return {"pytest", "pyyaml"} <= packages


GITHUB_OUTPUT_TARGETS = {
    "$GITHUB_OUTPUT",
    "${GITHUB_OUTPUT}",
    '"$GITHUB_OUTPUT"',
    '"${GITHUB_OUTPUT}"',
}


def _sets_guardrails_unconditionally(script):
    output = "run_guardrails=true"
    return any(
        command.unconditional
        and command.append_raw in GITHUB_OUTPUT_TARGETS
        and command.argv in {
            ("echo", output),
            ("printf", output),
            ("printf", output + r"\n"),
            ("printf", "%s", output),
            ("printf", r"%s\n", output),
        }
        for command in _shell_commands(script)
    )


def _runs_pytest_suite(command, suite):
    return (
        command.unconditional
        and (argv := _python_module(command.argv))[:1] == ("pytest",)
        and suite in argv[1:]
    )


def _condition_alternatives(condition):
    start = depth = 0
    for match in re.finditer(r"'(?:[^']|'')*'|[()]|\|\|", condition):
        token = match[0]
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        elif token == "||" and depth == 0:
            yield condition[start:match.start()]
            start = match.end()
    yield condition[start:]


def _allows_guardrails(condition, *, allow_alternatives=False):
    if condition is None:
        return True
    if not isinstance(condition, str):
        return False
    condition = condition.strip().removeprefix("${{").removesuffix("}}").strip()
    alternatives = _condition_alternatives(condition) if allow_alternatives else [condition]
    return any(
        re.fullmatch(
            r"steps\.scope\.outputs\.run_guardrails\s*==\s*'true'", alternative.strip()
        )
        for alternative in alternatives
    )


def test_test_workflow_runs_lint_and_all_suites():
    workflow = _load_workflow("test-mcp-server.yml")
    job = workflow["jobs"]["test"]
    commands = list(_step_commands(job))
    assert any(
        command.unconditional and _python_module(command.argv)[:2] == ("ruff", "check")
        for _, command in commands
    )
    for suite in ("apps/mcp-server/tests", "tests", "apps/librechat/tests"):
        assert any(_runs_pytest_suite(command, suite) for _, command in commands), (
            f"missing pytest suite {suite}"
        )
    assert any(
        command.unconditional
        and step.get("working-directory") == "apps/mcp-server/tests/ui"
        and (command.argv[:2] == ("npm", "test") or command.argv[:3] == ("npm", "run", "test"))
        for step, command in commands
    )

    scope_step = next(step for step in job["steps"] if step.get("id") == "scope")
    assert _sets_guardrails_unconditionally(scope_step["run"])
    assert any(
        _runs_pytest_suite(command, "tests") and _allows_guardrails(step.get("if"))
        for step, command in commands
    )
    assert any(
        _installs_guardrail_deps(command)
        and _allows_guardrails(step.get("if"), allow_alternatives=True)
        for step, command in commands
    ), "guardrail job must pip-install pytest and pyyaml when guardrails run"


def test_scoped_eval_workflow_watches_snapshot_and_runs_gate():
    workflow = _load_workflow("scoped-eval.yml")
    job = workflow["jobs"]["scoped-eval"]
    scope_step = next(step for step in job["steps"] if step.get("id") == "scope")
    snapshot = "apps/mcp-server/eval/fixtures/model_surface.json"
    assert snapshot in scope_step.get("run", "") or any(
        snapshot in str(value) for value in scope_step.get("env", {}).values()
    )
    assert any(
        command.unconditional
        and step.get("working-directory") == "apps/mcp-server"
        and command.argv[:2] in {("python", "-m"), ("python3", "-m")}
        and command.argv[2:4] == ("eval.ci", "gate")
        for step, command in _step_commands(job)
    )


def _needs(job):
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def test_deploy_workflow_triggers_on_main_and_guards_mcp_rebuild():
    workflow = _load_workflow("deploy.yml")
    triggers = workflow.get("on", workflow.get(True))
    assert "main" in triggers["push"]["branches"]

    jobs = workflow["jobs"]
    assert any(
        (argv := command.argv)[:2] == ("git", "diff")
        and "--" in argv
        and {"apps/mcp-server", ".github/workflows/deploy.yml"} <= set(argv[argv.index("--") + 1:])
        for _, command in _step_commands(jobs["changes"])
    )
    assert "changes" in _needs(jobs["build"])
    assert {"changes", "build"} <= _needs(jobs["deploy"])


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("pip3 install --no-cache-dir 'PyYAML>=6' pytest", True),
        ("python3 -m pip install 'pytest[dev]' -U \"PyYAML~=6.0\"", True),
        ("pip install pytest # pyyaml", False),
        ("if false; then pip install pytest pyyaml; fi", False),
    ],
)
def test_guardrail_dependency_command(script, expected):
    assert any(map(_installs_guardrail_deps, _shell_commands(script))) == expected


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("echo 'run_guardrails=true' >> $GITHUB_OUTPUT", True),
        (r'''printf '%s\n' run_guardrails=true >> "$GITHUB_OUTPUT"''', True),
        ('echo run_guardrails=true >> "${GITHUB_OUTPUT}"', True),
        ('echo run_guardrails=true 1>> "$GITHUB_OUTPUT" 2>&1', True),
        ('echo run_guardrails=true >> $GITHUB_OUTPUT >&2', False),
        ('echo run_guardrails=true 2>> $GITHUB_OUTPUT', False),
        ('echo "run_guardrails=true" >> "$GITHUB_OUTPUT"#backup', False),
        ("echo run_guardrails=true >> $GITHUB_OUTPUT#backup", False),
        ("echo run_guardrails=true >> '$GITHUB_OUTPUT'", False),
        (r"echo run_guardrails=true >> \$GITHUB_OUTPUT", False),
        (r'''echo run_guardrails=true >> "\$GITHUB_OUTPUT"''', False),
        ("if test -n \"$changed\"; then echo run_guardrails=true >> $GITHUB_OUTPUT; fi", False),
        ("true &&\n  echo run_guardrails=true >> $GITHUB_OUTPUT", False),
        ("cat <<'EOF'\necho run_guardrails=true >> $GITHUB_OUTPUT\nEOF", False),
    ],
)
def test_guardrail_output_command(script, expected):
    assert _sets_guardrails_unconditionally(script) == expected


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("python -m pytest tests", True),
        ("python -m pytest tests 2>&1", True),
        ("(echo setup) >/dev/null\npython -m pytest tests", True),
        ("if false; then python -m pytest tests; fi", False),
        ("if false; then\n  x=$(git rev-parse HEAD)\n  python -m pytest tests\nfi", False),
        ("if false; then\n  arr=(a b)\n  python -m pytest tests\nfi", False),
        ("case $x in\n  foo)\n    python -m pytest tests\n    ;;\nesac", False),
        ("while false; do python -m pytest tests; done", False),
        ("for x in ; do python -m pytest tests; done", False),
        ("false && python -m pytest tests", False),
        ("python -m pytest tests || true", False),
        ("python -m pytest tests | tee results.log || true", False),
        ("python -m pytest tests && true || true", False),
        ("python -m pytest tests &&\n  echo passed || echo failed", False),
        ("python -m pytest tests &\nwait", False),
        ("python -m pytest tests &&\n  echo passed &\nwait", False),
        ("python -m pytest tests && { echo passed; } &\nwait", False),
        ("python -m pytest tests && { echo passed; } || true", False),
        ("python -m pytest tests && { echo Passed at $(date -u); } || true", False),
        ("python -m pytest tests && (echo passed) >/dev/null &\nwait", False),
        ("python -m pytest tests && if true; then echo passed; fi &\nwait", False),
        ("! python -m pytest tests", False),
    ],
)
def test_pytest_suite_command_requires_unconditional_execution(script, expected):
    assert any(_runs_pytest_suite(cmd, "tests") for cmd in _shell_commands(script)) == expected
