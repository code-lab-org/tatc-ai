import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "merge-pr.sh"
HEAD_SHA = "abc123def4567890abc123def4567890abc123de"
TATC_REPO = "code-lab-org/tatc-ai"


def make_check_run(
    name,
    *,
    status="completed",
    conclusion="success",
    app_slug="github-actions",
    include_app=True,
):
    run = {
        "name": name,
        "status": status,
        "conclusion": conclusion,
    }
    if include_app:
        run["app"] = None if app_slug is None else {"slug": app_slug}
    return run


def tatc_required_check_runs(
    *,
    test_conclusion="success",
    scoped_eval_conclusion="skipped",
):
    return [
        make_check_run("test", conclusion=test_conclusion),
        make_check_run("scoped-eval", conclusion=scoped_eval_conclusion),
    ]


def install_fake_gh(
    tmp_path,
    checks_exit,
    head_before=HEAD_SHA,
    head_after=HEAD_SHA,
    repo="org/repo",
    check_runs=None,
    check_runs_pages=None,
    statuses=None,
    status_pages=None,
):
    """Stub gh with projected API rows and command logging."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    log = tmp_path / "gh.log"
    if check_runs_pages is None:
        check_runs_pages = [{"check_runs": list(check_runs or [])}]
    if status_pages is None:
        status_pages = [{"statuses": list(statuses or [])}]

    fake_gh = fake_bin / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'printf "%s\\n" "$*" >> "$GH_LOG"\n'
        'if [ "$1" = pr ] && [ "$2" = checks ]; then\n'
        '  exit "$GH_CHECKS_EXIT"\n'
        "fi\n"
        'if [ "$1" = pr ] && [ "$2" = view ]; then\n'
        '  if [ -f "$GH_VIEW_COUNT" ]; then\n'
        '    printf "%s\\n" "$GH_HEAD_AFTER"\n'
        "  else\n"
        '    : > "$GH_VIEW_COUNT"\n'
        '    printf "%s\\n" "$GH_HEAD_BEFORE"\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = repo ] && [ "$2" = view ]; then\n'
        '  printf "%s\\n" "$GH_REPO"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = api ]; then\n'
        '  if [ "$2" = "--paginate" ]; then path=$3; else path=$2; fi\n'
        '  case "$path" in\n'
        '    */check-runs) printf "%s\\n" "$GH_CHECK_RUNS" ;;\n'
        '    */status) printf "%s\\n" "$GH_BAD_STATUSES" ;;\n'
        "    *) exit 2 ;;\n"
        "  esac\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = pr ] && [ "$2" = merge ]; then\n'
        "  exit 0\n"
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}:{env['PATH']}"
    env["GH_LOG"] = str(log)
    env["GH_CHECKS_EXIT"] = str(checks_exit)
    env["GH_HEAD_BEFORE"] = head_before
    env["GH_HEAD_AFTER"] = head_after
    env["GH_VIEW_COUNT"] = str(tmp_path / "view-count")
    env["GH_REPO"] = repo
    env["GH_CHECK_RUNS"] = "\n".join(
        "|".join((
            run["status"],
            run["conclusion"] or "",
            (run.get("app") or {}).get("slug", ""),
            run["name"],
        ))
        for page in check_runs_pages
        for run in page["check_runs"]
    )
    env["GH_BAD_STATUSES"] = ",".join(
        item["context"]
        for page in status_pages
        for item in page["statuses"]
        if item["state"] != "success"
    )
    return env, log


def run_script(env, *args):
    return subprocess.run(
        [str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "checks_exit",
    [
        pytest.param(0, id="clean"),
        pytest.param(1, id="failing"),
        pytest.param(8, id="pending"),
    ],
)
def test_merge_pr_requires_clean_checks(tmp_path, checks_exit):
    env, log = install_fake_gh(tmp_path, checks_exit)

    completed = run_script(env, "19", "--delete-branch")

    commands = log.read_text(encoding="utf-8").splitlines()
    view = "pr view 19 --json headRefOid --jq .headRefOid"
    if checks_exit:
        assert completed.returncode != 0
        assert commands == [view, "pr checks 19"]
    else:
        assert completed.returncode == 0, completed.stderr
        assert commands[:3] == [view, "pr checks 19", view]
        assert commands[3] == "repo view --json nameWithOwner --jq .nameWithOwner"
        assert commands[4].startswith(
            f"api --paginate repos/org/repo/commits/{HEAD_SHA}/check-runs"
        )
        assert commands[5].startswith(
            f"api --paginate repos/org/repo/commits/{HEAD_SHA}/status"
        )
        assert commands[6] == (
            f"pr merge 19 --match-head-commit {HEAD_SHA} --merge --delete-branch"
        )


@pytest.mark.parametrize(
    "repo_flag",
    [
        pytest.param(["--repo", "org/repo"], id="separate-value"),
        pytest.param(["--repo=org/repo"], id="equals-value"),
    ],
)
def test_merge_pr_passes_repo_to_checks_and_view(tmp_path, repo_flag):
    env, log = install_fake_gh(tmp_path, 0)

    completed = run_script(env, "19", *repo_flag)

    assert completed.returncode == 0, completed.stderr
    commands = log.read_text(encoding="utf-8").splitlines()
    flag = "--repo org/repo"
    view = f"pr view 19 {flag} --json headRefOid --jq .headRefOid"
    assert commands[:3] == [view, f"pr checks 19 {flag}", view]
    assert commands[3].startswith(
        f"api --paginate repos/org/repo/commits/{HEAD_SHA}/check-runs"
    )
    assert commands[4].startswith(
        f"api --paginate repos/org/repo/commits/{HEAD_SHA}/status"
    )
    assert commands[5] == f"pr merge 19 --match-head-commit {HEAD_SHA} --merge {flag}"


def test_merge_pr_refuses_when_the_head_moves(tmp_path):
    before = "a" * 40
    after = "b" * 40
    env, log = install_fake_gh(tmp_path, 0, head_before=before, head_after=after)

    completed = run_script(env, "19")

    assert completed.returncode != 0
    view = "pr view 19 --json headRefOid --jq .headRefOid"
    assert log.read_text(encoding="utf-8").splitlines() == [
        view,
        "pr checks 19",
        view,
    ]


@pytest.mark.parametrize(
    "bad_run",
    [
        pytest.param(
            make_check_run("test", status="completed", conclusion="failure"),
            id="failed",
        ),
        pytest.param(
            make_check_run("test", status="in_progress", conclusion=None),
            id="pending",
        ),
    ],
)
def test_merge_pr_refuses_when_the_pinned_sha_has_bad_checks(tmp_path, bad_run):
    env, log = install_fake_gh(tmp_path, 0, check_runs=[bad_run])

    completed = run_script(env, "19")

    assert completed.returncode != 0
    assert "not all green" in completed.stderr
    assert "test" in completed.stderr
    assert not any(
        "pr merge" in line for line in log.read_text(encoding="utf-8").splitlines()
    )


def test_merge_pr_refuses_when_the_pinned_sha_has_bad_statuses(tmp_path):
    env, log = install_fake_gh(
        tmp_path,
        0,
        statuses=[{"context": "ci/test", "state": "failure"}],
    )

    completed = run_script(env, "19")

    assert completed.returncode != 0
    assert "not all green" in completed.stderr
    assert not any(
        "pr merge" in line for line in log.read_text(encoding="utf-8").splitlines()
    )


def test_merge_pr_paginates_the_combined_status(tmp_path):
    env, log = install_fake_gh(
        tmp_path,
        0,
        status_pages=[
            {"statuses": [{"context": "ci/first-page", "state": "success"}]},
            {"statuses": [{"context": "ci/late-page", "state": "pending"}]},
        ],
    )

    completed = run_script(env, "19")

    assert completed.returncode != 0
    assert "ci/late-page" in completed.stderr
    status_calls = [
        line
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.startswith("api --paginate") and "/status" in line
    ]
    assert status_calls, "the combined status call must paginate"


@pytest.mark.parametrize(
    ("repo_args", "expected_repo", "repo_from_view"),
    [
        pytest.param([], TATC_REPO, TATC_REPO, id="checkout-default"),
        pytest.param(["--repo", TATC_REPO], TATC_REPO, "org/other", id="explicit-flag"),
        pytest.param([f"--repo={TATC_REPO}"], TATC_REPO, "org/other", id="explicit-equals"),
        pytest.param(
            ["-R", "Code-Lab-Org/TATC-AI"],
            "Code-Lab-Org/TATC-AI",
            "org/other",
            id="case-insensitive-short-flag",
        ),
    ],
)
def test_merge_pr_tatc_passes_with_both_required_github_actions_checks(
    tmp_path, repo_args, expected_repo, repo_from_view
):
    env, log = install_fake_gh(
        tmp_path,
        0,
        repo=repo_from_view,
        check_runs_pages=[
            {"check_runs": [make_check_run("test", conclusion="success")]},
            {
                "check_runs": [
                    make_check_run("scoped-eval", conclusion="skipped"),
                    make_check_run("test-chatgpt-bridge", conclusion="neutral"),
                ]
            },
        ],
    )

    completed = run_script(env, "42", *repo_args)

    assert completed.returncode == 0, completed.stderr
    commands = log.read_text(encoding="utf-8").splitlines()
    check_run_calls = [
        line
        for line in commands
        if line.startswith(
            f"api --paginate repos/{expected_repo}/commits/{HEAD_SHA}/check-runs"
        )
    ]
    assert len(check_run_calls) == 1
    assert any(
        line.startswith(f"pr merge 42 --match-head-commit {HEAD_SHA} --merge")
        for line in commands
    )


@pytest.mark.parametrize(
    ("check_runs", "expected_missing"),
    [
        pytest.param(
            [make_check_run("scoped-eval")],
            ("test",),
            id="missing-test",
        ),
        pytest.param(
            [make_check_run("test")],
            ("scoped-eval",),
            id="missing-scoped-eval",
        ),
        pytest.param(
            [],
            ("test", "scoped-eval"),
            id="missing-both-empty",
        ),
        pytest.param(
            [make_check_run("test-chatgpt-bridge")],
            ("test", "scoped-eval"),
            id="unrelated-green-actions-check-only",
        ),
    ],
)
@pytest.mark.parametrize(
    ("repo_args", "repo_from_view"),
    [
        pytest.param([], TATC_REPO, id="checkout-default"),
        pytest.param(["--repo", TATC_REPO], "org/other", id="explicit-repo"),
    ],
)
def test_merge_pr_tatc_rejects_missing_required_checks(
    tmp_path, check_runs, expected_missing, repo_args, repo_from_view
):
    env, log = install_fake_gh(
        tmp_path,
        0,
        repo=repo_from_view,
        check_runs=check_runs,
    )

    completed = run_script(env, "42", *repo_args)

    assert completed.returncode != 0
    assert "required GitHub Actions checks are missing" in completed.stderr
    for name in expected_missing:
        assert name in completed.stderr
    assert not any(
        "pr merge" in line for line in log.read_text(encoding="utf-8").splitlines()
    )


@pytest.mark.parametrize(
    ("check_runs", "expected_missing"),
    [
        pytest.param(
            [
                make_check_run("test", app_slug="third-party-ci"),
                make_check_run("scoped-eval", app_slug="github-actions"),
            ],
            ("test",),
            id="wrong-app-slug-for-test",
        ),
        pytest.param(
            [
                make_check_run("test", app_slug="github-actions"),
                make_check_run("scoped-eval", app_slug="other-bot"),
            ],
            ("scoped-eval",),
            id="wrong-app-slug-for-scoped-eval",
        ),
        pytest.param(
            [
                make_check_run("test", app_slug=None),
                make_check_run("scoped-eval", include_app=False),
            ],
            ("test", "scoped-eval"),
            id="null-or-absent-app",
        ),
    ],
)
def test_merge_pr_tatc_rejects_wrong_check_origin(
    tmp_path, check_runs, expected_missing
):
    env, log = install_fake_gh(
        tmp_path,
        0,
        repo=TATC_REPO,
        check_runs=check_runs,
    )

    completed = run_script(env, "42")

    assert completed.returncode != 0
    assert "required GitHub Actions checks are missing" in completed.stderr
    for name in expected_missing:
        assert name in completed.stderr
    assert not any(
        "pr merge" in line for line in log.read_text(encoding="utf-8").splitlines()
    )


def test_merge_pr_tatc_still_rejects_extra_failing_check(tmp_path):
    env, log = install_fake_gh(
        tmp_path,
        0,
        repo=TATC_REPO,
        check_runs=[
            *tatc_required_check_runs(),
            make_check_run("test-chatgpt-bridge", conclusion="failure"),
        ],
    )

    completed = run_script(env, "42")

    assert completed.returncode != 0
    assert "not all green" in completed.stderr
    assert "test-chatgpt-bridge" in completed.stderr
    assert not any(
        "pr merge" in line for line in log.read_text(encoding="utf-8").splitlines()
    )


def test_merge_pr_other_repo_does_not_require_tatc_jobs(tmp_path):
    env, log = install_fake_gh(
        tmp_path,
        0,
        repo="other-org/other-repo",
        check_runs=[make_check_run("lint", app_slug="third-party-ci")],
    )

    completed = run_script(env, "42", "--repo", "other-org/other-repo")

    assert completed.returncode == 0, completed.stderr
    assert any(
        line.startswith(f"pr merge 42 --match-head-commit {HEAD_SHA} --merge")
        for line in log.read_text(encoding="utf-8").splitlines()
    )


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["--match-head-commit", "deadbeef"], id="separate-value"),
        pytest.param(["--match-head-commit=deadbeef"], id="equals-value"),
    ],
)
def test_merge_pr_rejects_a_caller_head_pin(tmp_path, args):
    env, log = install_fake_gh(tmp_path, 0)

    completed = run_script(env, "19", *args)

    assert completed.returncode == 2
    assert not log.exists()


@pytest.mark.parametrize("flag", ["--repo", "-R"])
def test_merge_pr_rejects_an_empty_repo_value(tmp_path, flag):
    env, log = install_fake_gh(tmp_path, 0)

    completed = run_script(env, "19", flag, "")

    assert completed.returncode == 2
    assert not log.exists()


def test_merge_pr_rejects_a_repo_flag_without_value():
    completed = run_script(os.environ.copy(), "19", "--repo")

    assert completed.returncode == 2
