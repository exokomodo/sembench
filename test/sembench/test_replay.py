"""A fake public repo, one issue, and an agent that logs like Claude Code."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import sembench.replay

AGENT = """
import datetime, json, os, pathlib, subprocess, sys
git = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True)
home = pathlib.Path(os.environ["HOME"])
(home / "seen.json").write_text(json.dumps({
    "stdin": sys.stdin.read(), "file": open(os.environ["PROMPT"]).read(), "env": dict(os.environ),
    "app": open("app.py").read(), "remotes": git("remote").stdout, "author": git("config", "user.email").stdout,
    "has_fix": git("cat-file", "-e", sys.argv[1]).returncode == 0}))
if "idle" not in sys.argv:
    open("app.py", "w").write("x = 2\\ny = 3\\n")
    git("commit", "-qam", "my own fix")
now = datetime.datetime.now(datetime.timezone.utc).isoformat()
for session in [] if "silent" in sys.argv else [os.environ["SESSION"], "somebody-looking-on"]:
    log = home / ".claude" / "projects" / "p" / (session + ".jsonl")
    log.parent.mkdir(parents=True, exist_ok=True)
    usage = {"input_tokens": 0, "output_tokens": 50000}
    log.write_text(json.dumps({
        "message": {"model": "claude-opus-5-6", "id": session, "usage": usage}, "requestId": "r",
        "type": "assistant", "cwd": os.getcwd(), "timestamp": now}))
"""


@pytest.fixture(scope="module")
def public(tmp_path_factory):
    home = tmp_path_factory.mktemp("public").resolve()
    config = home / ".gitconfig"
    config.write_text("[user]\n name = Me\n email = me@example.com\n[uploadpack]\n allowAnySHA1InWant = true\n")
    env = os.environ | {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_NOSYSTEM": "1"}
    env |= {"GITHUB_TOKEN": "a-real-login", "COLUMNS": "200"}
    env.pop("GITHUB_ACTIONS", None)  # it makes Typer print in color

    def git(*args):
        done = subprocess.run(["git", "-C", str(origin), *args], env=env, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    origin = home / "origin"
    origin.mkdir()
    git("init", "-q", "-b", "main")
    (origin / "app.py").write_text("x = 1\n")
    git("add", ".")
    git("commit", "-qm", "before")
    (origin / "app.py").write_text("x = 2\n")
    git("commit", "-qam", "the real fix")
    fix = git("rev-parse", "HEAD")
    issue = {"repo": origin.as_uri(), "start": git("rev-parse", "HEAD~1"), "fix": fix, "number": 7, "stack": "Python"}
    issue |= {"needs": ["git"], "title": 'Make "x" two', "text": "It is one.", "tests": "Run them."}
    tasks, agent = home / "tasks.json", home / "agent.py"
    tasks.write_text(json.dumps({"app-7": issue, "far-1": issue | {"needs": ["no-such-tool"]}}))
    agent.write_text(AGENT)
    return SimpleNamespace(env=env, tasks=tasks, agent=agent, fix=fix)


@pytest.fixture
def world(tmp_path, public):
    home = tmp_path.resolve()
    env = public.env | {"HOME": str(home)}

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "sembench.cli", *args], env=env, capture_output=True, text=True)

    def sembench(command, *args):
        return cli(command, "--dir", str(home / "runs"), "--tasks", str(public.tasks), *args)

    def run(*flags, name="mine", issue="app-7"):
        command = " ".join([sys.executable, str(public.agent), public.fix, *flags])
        return sembench("run", "--name", name, "--cmd", command, issue)

    def seen():
        return json.loads((home / "seen.json").read_text())

    return SimpleNamespace(home=home, runs=home / "runs", cli=cli, sembench=sembench, run=run, seen=seen)


def test_agent_starts_before_the_fix_and_cannot_reach_it(world):
    done = world.run()
    assert done.returncode == 0, done.stderr
    seen = world.seen()
    assert (seen["app"], seen["has_fix"], seen["remotes"]) == ("x = 1\n", False, "")
    assert seen["author"].strip() == "sembench@localhost"  # a machine without a git identity can still commit


def test_agent_gets_the_issue_but_none_of_your_logins(world):
    world.run()
    seen = world.seen()
    assert "Implement issue #7" in seen["stdin"] and "It is one." in seen["stdin"]
    assert seen["file"] == seen["stdin"]
    assert "a-real-login" not in seen["env"].values()
    assert seen["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_score_prices_each_run_and_sets_it_beside_someone_elses(world):
    world.run()
    theirs, out = world.home / "theirs.json", world.home / "out.json"
    theirs.write_text(json.dumps({"mine": {"app-7": {"usd": 4.0, "minutes": 9.0, "lines": 5, "committed": True}}}))
    done = world.sembench("score", "--json", str(out), str(theirs))
    assert done.returncode == 0, done.stderr
    result = json.loads(out.read_text())["mine"]["app-7"]
    assert (result["usd"], result["lines"], result["committed"]) == (1.0, 3, True)  # 50,000 tokens at $20 a million
    row = next(line for line in done.stdout.splitlines() if line.startswith("app-7"))
    assert "$1.00" in row and "$4.00" in row
    assert "mine (theirs)" in done.stdout


def test_cost_is_not_zero_when_the_agent_left_no_logs(world):
    world.run("silent")
    assert "no logs" in world.sembench("score").stdout


def test_a_run_is_never_overwritten(world):
    world.run()
    again = world.run()
    assert again.returncode == 1 and "--name" in again.stderr
    assert (world.runs / "mine" / "app-7" / "app.py").read_text() == "x = 2\ny = 3\n"
    assert world.run(name="second").returncode == 0


def test_an_agent_that_never_commits_is_reported(world):
    done = world.run("idle")
    assert done.returncode == 1 and "without a commit" in done.stderr
    assert "no commit" in world.sembench("score").stdout


def test_a_run_without_a_commit_does_not_look_cheap():
    done = {"usd": 2.0, "minutes": 1.0, "lines": 1, "committed": True}
    quit_early = done | {"usd": 0.1, "committed": False}
    columns = {"first": {"a": done, "b": done}, "second": {"a": done | {"usd": 1.0}, "b": quit_early}}
    assert sembench.replay.table(columns, {"a": {}, "b": {}}).endswith("0.50x over 1")


def test_pack_does_not_say_which_side_is_the_run(world):
    world.run()
    done = world.sembench("pack", "--name", "mine")
    assert done.returncode == 0, done.stderr
    review = world.runs / "mine" / "review"
    assert {p.name for p in (review / "app-7").iterdir()} == {"issue.md", "A.diff", "B.diff"}
    side = json.loads((review / "key.json").read_text())["app-7"]
    assert "+y = 3" in (review / "app-7" / f"{side}.diff").read_text()
    assert "+y = 3" not in (review / "app-7" / f"{'AB'.replace(side, '')}.diff").read_text()


def test_prep_leaves_a_checkout_for_an_agent_you_start_yourself(world):
    done = world.sembench("prep", "app-7")
    assert done.returncode == 0, done.stderr
    assert str(world.runs / "by-hand" / "app-7") in done.stdout


def test_mistakes_say_what_to_do(world):
    assert "Usage" in world.cli().stdout + world.cli().stderr
    assert "no-such-tool" in world.run(issue="far-1").stderr
    assert "app-7" in world.run(issue="nope").stderr
    assert "--name" in world.sembench("run", "--cmd", "true", "app-7").stderr
    assert "plain name" in world.run(name="../elsewhere").stderr
    assert "sembench run" in world.sembench("score").stdout
    assert "sembench run" in world.sembench("pack", "--name", "mine").stderr
    assert "does not exist" in world.sembench("score", "nope.json").stderr
    assert "does not exist" in world.cli("list", "--tasks", "nope.json").stderr


def test_a_swapped_issue_file_cannot_run_commands_or_leave_the_folder(world, public):
    issue, mark = json.loads(public.tasks.read_text())["app-7"], world.home / "mark"
    crafted = world.home / "crafted.json"
    crafted.write_text(json.dumps({"x": issue | {"repo": f"--upload-pack=touch {mark}"}, "/../../y": issue}))
    done = world.cli("prep", "--dir", str(world.runs), "--tasks", str(crafted), "all")
    assert done.returncode == 1 and "plain name" in done.stderr
    assert not mark.exists() and not (world.home / "y").exists()


def test_score_explains_a_file_it_cannot_use(world):
    wrong = world.home / "usage.json"
    wrong.write_text(json.dumps({"days": 30, "repos": []}))
    done = world.sembench("score", str(wrong))
    assert done.returncode != 0 and "sembench score --json" in done.stderr


def test_claude_can_only_reach_the_package_registries():
    command = sembench.replay.claude("claude-opus-5-6", "medium")
    assert "bypass" not in command and '"allowUnsandboxedCommands": false' in command
    assert '"allow": ["Bash"]' in command  # or Claude Code turns down sandboxed commands it can't read ahead
    assert "gitlab.com" not in command and "github.com" not in command


def test_listed_issues_are_complete():
    issues = json.loads(sembench.replay.TASKS.read_text())
    for name, t in issues.items():
        assert all(t[k] for k in ("title", "text", "needs", "stack", "number")), name
        assert re.fullmatch(r"https://git(lab|hub)\.com/[\w.-]+/[\w.-]+\.git", t["repo"]), name
        assert re.fullmatch("[0-9a-f]{40}", t["start"]) and re.fullmatch("[0-9a-f]{40}", t["fix"]), name
    assert set(json.loads(sembench.replay.BASELINE.read_text())["baseline"]) <= set(issues)
    assert not Path(sembench.replay.RUNS).is_relative_to(sembench.replay.TASKS.parent)
