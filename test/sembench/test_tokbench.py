"""A fake home folder with one repo and the logs of three agents."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from sembench import tokbench


def varint(n):
    out = b""
    while True:
        n, low = n >> 7, n & 127
        out += bytes([low | (128 if n else 0)])
        if not n:
            return out


def pb(field, value):
    if isinstance(value, int):
        return varint(field << 3) + varint(value)
    return varint(field << 3 | 2) + varint(len(value)) + value


def claude_line(cwd, msg, *, out=100, minute=0):
    usage = {
        "input_tokens": 10,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": 500,
        "cache_creation": {"ephemeral_1h_input_tokens": 500},
        "output_tokens": out,
    }
    line = {
        "message": {"model": "claude-opus-5-6", "id": msg, "usage": usage},
        "requestId": "r-" + msg,
        "type": "assistant",
        "effort": "medium",
        "cwd": str(cwd),
        "timestamp": datetime.fromtimestamp(time.time() - 7200 + 60 * minute, timezone.utc).isoformat(),
    }
    return json.dumps(line)


def make_repo(home, env):
    def git(*args, cwd):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)

    def commit(msg, *who, **files):
        for name, text in files.items():
            (repo / name.replace("_", ".")).write_text(text)
        git("add", ".", cwd=repo)
        git("commit", "-m", msg, *who, cwd=repo)

    repo = home / "code" / "app"
    repo.mkdir(parents=True)
    git("init", "-b", "main", cwd=repo)
    git("remote", "add", "origin", "git@gitlab.example.com:team/app.git", cwd=repo)
    commit("first (#1)", main_scm="(a)\n")
    # landed by me: 30 code lines, plus a lockfile and prose that must not count as code
    (repo / "package-lock.json").write_text("x\n" * 900)
    commit("squash merge (#2)", main_scm="(a)\n" + "(b)\n" * 30, notes_md="y\n" * 50)
    # a transcription kept as data, with the small script that made it
    commit("read 4 pages (#4)", pages_json="z\n" * 400, ocr_py="pass\n" * 20)
    # a release, which is neither code nor prose
    commit("release 0.0.2 (#5)", package_json="{\n}\n")
    commit("theirs (#3)", "--author=Al <al@x.org>", other_scm="(c)\n" * 500)
    # my branch, merged by someone else with a merge commit, the way GitLab does it
    git("checkout", "-b", "feat", cwd=repo)
    commit("wip", feat_rs="fn a(){}\n" * 9)
    git("checkout", "main", cwd=repo)
    al = ("-c", "user.name=Al", "-c", "user.email=al@x.org")
    git(*al, "merge", "--no-ff", "feat", "-m", "Merge branch 'feat'", cwd=repo)
    git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=repo)
    return repo


def log_claude(home, repo):
    logs = home / ".claude" / "projects"
    (logs / "a" / "s1" / "subagents").mkdir(parents=True)
    (logs / "b").mkdir()
    image = json.dumps({"type": "user", "message": {"content": [{"type": "image", "source": "A" * 900_000}]}})
    # m1 is logged twice while it streams: only the final count is right
    lines = [
        claude_line(repo, "m1", out=5),
        claude_line(repo, "m1"),
        image,
        claude_line(repo, "m2", minute=1),
        "{not json",
    ]
    (logs / "a" / "s1.jsonl").write_text("\n".join(lines))
    (logs / "a" / "s1" / "subagents" / "agent-1.jsonl").write_text(claude_line(repo, "m3", minute=2))
    (logs / "b" / "fork.jsonl").write_text(claude_line(repo, "m1"))  # a fork repeats m1
    deleted = home / ".t3" / "worktrees" / "app" / "t3-deleted"  # a removed worktree is matched by name
    (logs / "b" / "worktree.jsonl").write_text(claude_line(deleted, "m4", minute=3))
    (logs / "b" / "renamed.jsonl").write_text(claude_line(home / "code" / "old-name", "m5", out=5000, minute=4))
    reset = datetime.fromtimestamp(time.time() + 5 * 86400, timezone.utc).isoformat()  # the week began two days ago
    week = {"utilization": 20, "utilization_precise": 20.0, "resets_at": reset}
    reading = {"fetchedAtMs": time.time() * 1000, "utilization": {"seven_day": week}}
    account = {"organizationRateLimitTier": "max_test"}
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": account, "cachedUsageUtilization": reading}))


def log_antigravity(home, repo):
    folder = home / ".gemini" / "antigravity-cli" / "conversations"
    folder.mkdir(parents=True)
    use = pb(2, 200) + pb(3, 50) + pb(5, 800) + pb(9, 20) + pb(11, b"resp-1")
    call = pb(1, pb(4, use) + pb(19, b"gemini-4-neon"))
    step = pb(1, pb(1, int(time.time()) - 3600) + pb(2, 1))
    paths = [pb(1, f"file://{home}/.gemini/worktrees/u/subagent-x".encode()), pb(13, f"file://{repo}".encode())]
    for name in ("one", "copy"):  # the same response, stored in two databases
        db = sqlite3.connect(folder / f"{name}.db")
        db.execute("create table gen_metadata(idx integer, data blob)")
        db.execute("create table steps(idx integer, metadata blob)")
        db.execute("create table trajectory_metadata_blob(id text, data blob)")
        db.execute("insert into gen_metadata values(0,?)", (call,))
        db.execute("insert into steps values(0,?)", (step,))
        db.execute("insert into trajectory_metadata_blob values('main',?)", (pb(1, b"".join(paths) + pb(13, b"j")),))
        db.commit()
        db.close()


def log_grok(home, repo):
    folder = home / ".grok" / "sessions" / "x" / "y"
    folder.mkdir(parents=True)
    now = datetime.now(timezone.utc).isoformat()
    (folder / "summary.json").write_text(json.dumps({"created_at": now, "git_root_dir": str(repo)}))
    used = {"inputTokens": 1000, "cachedReadTokens": 900, "outputTokens": 10, "modelCalls": 3}
    model = {"grok-4.7-build": used | {"costUsdTicks": 5_000_000_000}}
    (folder / "usage.json").write_text(json.dumps({"session": {"modelUsage": model}}))


@pytest.fixture(scope="module")
def bench(tmp_path_factory):
    home = tmp_path_factory.mktemp("home").resolve()
    config = home / ".gitconfig"
    config.write_text("[user]\n name = Me\n email = me@example.com\n")
    env = os.environ | {"HOME": str(home), "GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
    repo = make_repo(home, env)
    log_claude(home, repo)
    log_antigravity(home, repo)
    log_grok(home, repo)
    out = home / "out.json"
    command = [sys.executable, "-m", "sembench.cli", "usage", "--json", str(out)]
    done = subprocess.run(command, capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
    repos = {r["repo"]: r for r in json.loads(out.read_text())["repos"]}
    return SimpleNamespace(stdout=done.stdout, repos=repos, app=repos["team/app"])


def test_each_call_counted_once_with_its_final_size(bench):
    assert bench.app["calls"] == 4 + 1 + 3  # m1 to m4, one Antigravity response, three Grok calls
    assert bench.app["output"] == 4 * 100 + 50 + 10
    assert bench.app["cache_read"] == 4 * 1000 + 800 + 900
    assert bench.app["input"] == 4 * 10 + 200 + 100


def test_cost_uses_list_prices_and_groks_own_figure(bench):
    claude = 4 * (10 * 4 + 1000 * 0.2 + 500 * 8 + 100 * 20) / 1e6
    gemini = (200 * 3 + 800 * 0.15 + 50 * 15) / 1e6
    assert bench.app["usd"] == pytest.approx(claude + gemini + 0.5)


@pytest.mark.parametrize(
    "model, read, usd",
    [
        ("claude-opus-5-6", 900_000, 0.18),
        ("claude-opus-5-5-low", 900_000, 0.18),  # the way Antigravity names it
        ("claude-opus-5", 900_000, 0.45),
        ("claude-opus-4-5-20251101", 900_000, 0.45),
        ("claude-sonnet-5-6", 900_000, 0.09),
        ("claude-sonnet-5", 900_000, 0.18),
        ("claude-fable-5-1", 900_000, 0.225),
        ("claude-fable-5", 900_000, 0.9),
        ("claude-haiku-4-5-20251001", 100_001, 0.0100001),
        ("claude-haiku-5-5", 100_000, 0.001),
        ("claude-haiku-5-5", 100_001, 0.00500005),  # the one model that costs more for a long prompt
    ],
)
def test_each_model_has_its_own_price(model, read, usd):
    assert tokbench.cost(model, 0, read, 0, 0, 0) == pytest.approx(usd)


def test_fast_mode_costs_double(tmp_path):
    line, logs = json.loads(claude_line(tmp_path, "m1")), []
    for speed in ("standard", "fast"):
        line["message"]["usage"]["speed"] = speed
        logs.append(tmp_path / f"{speed}.jsonl")
        logs[-1].write_text(json.dumps(line))
    standard, fast = (tokbench.claude_file(str(log))[0].usd for log in logs)
    assert fast == pytest.approx(2 * standard)


def test_a_model_newer_than_the_table_has_no_price():
    assert tokbench.price("claude-opus-5-9") is None


def test_landed_work_is_mine_and_is_code(bench):
    assert bench.app["changes"] == 5  # four squash commits and one branch merged by someone else
    assert bench.app["code_lines"] == 1 + 30 + 9 + 20
    assert bench.app["languages"] == {"Scheme": 31, "Python": 20, "Rust": 9}


def test_changes_are_split_into_code_and_prose(bench):
    # prose: #2 has 50 lines of notes to 30 of code, #4 has 400 lines of pages to 20 of script
    assert bench.app["kinds"] == {"code": 2, "prose": 2, "other": 1}
    assert " 40% " in next(line for line in bench.stdout.splitlines() if line.startswith("team/app"))


def test_plan_week_is_printed(bench):
    assert "max_test" in bench.stdout


@pytest.mark.parametrize(
    "reset, calls",
    [
        ("2026-12-11T05:00:00Z", [("2026-12-08T00:00:00Z", 20)]),  # an ordinary week
        ("2026-12-25T05:00:00Z", [("2026-12-21T18:59:00Z", 10), ("2026-12-21T19:01:00Z", 20)]),  # the offer starts
        ("2027-01-08T05:00:00Z", [("2027-01-03T23:59:00Z", 20), ("2027-01-04T00:01:00Z", 10)]),  # and ends mid-week
        ("2026-12-11T05:00:00Z", [("2026-12-01T00:00:00Z", 999), ("2026-12-08T00:00:00Z", 20)]),  # last week's use
    ],
)
def test_plan_week_counts_use_in_the_holiday_offer_at_half(reset, calls, tmp_path, monkeypatch):
    monkeypatch.setattr(tokbench, "HOME", str(tmp_path))
    reading = {
        "fetchedAtMs": tokbench.seconds(reset) * 1000,
        "utilization": {"seven_day": {"utilization": 20, "resets_at": reset}},
    }
    (tmp_path / ".claude.json").write_text(json.dumps({"cachedUsageUtilization": reading}))
    spent = [SimpleNamespace(harness="Claude Code", when=tokbench.seconds(t), usd=usd) for t, usd in calls]
    assert tokbench.claude_week(spent)["cap_usd"] == pytest.approx(100)


def test_spend_without_a_clone_keeps_its_folder_name(bench):
    assert "(no repo) old-name" in bench.repos


def test_the_file_runs_on_its_own_and_says_where_it_looked(tmp_path):
    done = subprocess.run(
        [sys.executable, "-S", Path(tokbench.__file__)],  # -S: without any installed package
        capture_output=True,
        text=True,
        env=os.environ | {"HOME": str(tmp_path)},
    )
    assert done.returncode == 1
    assert ".claude/projects" in done.stderr
