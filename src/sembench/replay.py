"""Give any coding agent the same real issues and compare what each run cost.

Each issue in tasks.json was already fixed in a public repo. A run starts at the commit before that fix, hands
the issue to an agent and lets it work until it commits. Costs come from the agent's own logs, so it has to be
an agent whose logs tokbench.py can read: Claude Code, Antigravity CLI or Grok CLI.
"""

import json
import os
import random
import shlex
import shutil
import statistics
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from sembench import tokbench

TASKS = Path(__file__).with_name("tasks.json")
BASELINE = Path(__file__).with_name("baseline.json")
RUNS = Path("~/.cache/sembench").expanduser()  # not inside this repo, where an agent could find tasks.json

PROMPT = """Implement issue #{number} of this repository, in the current directory.

<issue title="{title}">
{text}
</issue>

Work the way you normally would here: follow the repository's own instructions, add or update tests, run the tests \
that matter, and commit the result locally on the current branch.

This is an offline copy. Only the package registries can be reached, so skip any step that needs GitLab, GitHub, a \
push, a merge or pull request, a deployment, a release or version bump, a running server, or my browser. Dependencies \
are installed. {tests} Bazel, Nix and Docker are not available. Nobody can answer questions, so decide for yourself. \
Finish when the change is committed."""

REGISTRIES = """registry.npmjs.org index.crates.io static.crates.io crates.io proxy.golang.org sum.golang.org
pub.dev""".split()
CACHES = "~/.npm ~/.cargo/registry ~/.cargo/git ~/Library/Caches/go-build ~/go/pkg ~/.pub-cache ~/.config/flutter"
LOGINS = "~/.ssh ~/.aws ~/.netrc ~/.config/gh ~/.config/glab-cli"
GENERATED = [f":(exclude)*{end}" for end in ("package-lock.json", "Cargo.lock", ".png", ".svg")]


class Problem(Exception):
    """Something the user can put right. The message says how."""


def git(folder: Path, *args: str) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"}
    done = subprocess.run(["git", "-C", str(folder), *args], env=env, capture_output=True, text=True, errors="replace")
    if done.returncode:
        raise Problem(f"git {args[0]} failed in {folder}: {done.stderr.strip()}")
    return done.stdout.strip()


def present(paths: str) -> list[str]:
    return [str(p) for p in (Path(x).expanduser() for x in paths.split()) if p.exists()]


def claude(model: str, effort: str) -> str:
    """The command for Claude Code. The sandbox lets its shell write only to the checkout, the package caches and the
    temporary folder, and reach only the package registries. `acceptEdits` holds its edit tools to the checkout too."""
    flutter = shutil.which("flutter")
    caches = present(CACHES) + ([str(Path(flutter).resolve().parent / "cache")] if flutter else [])
    settings = {
        "permissions": {"allow": ["Bash"], "deny": ["WebFetch", "WebSearch"]},
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "network": {"allowedDomains": REGISTRIES, "strictAllowlist": True, "allowLocalBinding": True},
            "filesystem": {
                "allowWrite": [*caches, os.path.realpath(tempfile.gettempdir())],
                "denyRead": present(LOGINS),
            },
        },
    }
    flags = ["--permission-mode", "acceptEdits", "--strict-mcp-config", "--settings", json.dumps(settings)]
    limits = ["--max-budget-usd", "12", "--output-format", "json"]
    return (
        shlex.join(["claude", "-p", "--model", model, "--effort", effort, *flags, *limits]) + ' --session-id "$SESSION"'
    )


def agent_env(prompt: Path, session: str) -> dict[str, str]:
    """What an agent gets to see of your environment: enough to run, and no login it could push or deploy with."""
    env = {k: os.environ[k] for k in "PATH HOME USER LOGNAME SHELL LANG TERM TMPDIR".split() if k in os.environ}
    return env | {
        "PROMPT": str(prompt),
        "SESSION": session,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "false",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GH_TOKEN": "none",
        "GITLAB_TOKEN": "none",
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "KUBECONFIG": os.devnull,
    }


def prep(name: str, task: dict, home: Path) -> Path:
    """Check out the commit before the fix. The checkout has no remote, and the fix is not in it."""
    missing = [tool for tool in task["needs"] if not shutil.which(tool)]
    if missing:
        raise Problem(f"{name} needs {' and '.join(missing)} on your PATH. Install that, or leave this issue out.")
    folder, partial = home / name, home / f".{name}"
    if not folder.exists():
        shutil.rmtree(partial, ignore_errors=True)  # left by a prep that was interrupted
        partial.mkdir(parents=True)
        git(partial, "init", "-q", "--template=", "-b", "work")  # no template: your own git hooks stay out of it
        git(partial, "fetch", "-q", "--no-tags", "--depth", "40", "--", task["repo"], task["start"])
        git(partial, "reset", "-q", "--hard", "FETCH_HEAD")
        for key, value in {
            "user.name": "sembench",
            "user.email": "sembench@localhost",
            "commit.gpgsign": "false",
        }.items():
            git(partial, "config", key, value)  # so a commit works on any machine, and inside a sandbox
        (partial / ".git" / "FETCH_HEAD").unlink()  # it names the repo's address
        if (partial / "package-lock.json").exists():
            install = ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"]
            done = subprocess.run(install, cwd=partial, capture_output=True, text=True)
            if done.returncode:
                raise Problem(f"npm ci failed for {name}: {done.stderr.strip()[-500:]}")
        partial.rename(folder)
    elif git(folder, "rev-parse", "HEAD") != task["start"] or git(folder, "status", "--porcelain"):
        raise Problem(f"{folder} already has work in it. Use another --name, or delete that folder to start over.")
    issue = {**task, "title": task["title"].replace('"', "'")}
    (home / f"{name}.prompt.txt").write_text(PROMPT.format(**issue))
    (home / f"{name}.json").write_text(json.dumps({"began": int(time.time())}))
    return folder


def run(name: str, task: dict, home: Path, cmd: str) -> None:
    """Let an agent work on one issue. `cmd` runs in the checkout, with the prompt on stdin and its path in $PROMPT.
    An agent that can be told its session ID should take $SESSION, so nothing else in that folder counts as the run."""
    folder, prompt, log = prep(name, task, home), home / f"{name}.prompt.txt", home / f"{name}.log"
    began, session = int(time.time()), str(uuid.uuid4())
    with open(prompt) as text, open(log, "w") as out:
        env = agent_env(prompt, session)
        done = subprocess.run(cmd, shell=True, cwd=folder, env=env, stdin=text, stdout=out, stderr=subprocess.STDOUT)
    (home / f"{name}.json").write_text(json.dumps({"began": began, "ended": time.time(), "session": session}))
    if done.returncode:
        raise Problem(f"The agent stopped with exit code {done.returncode} on {name}. Its output is in {log}")
    if git(folder, "rev-parse", "HEAD") == task["start"]:
        raise Problem(f"The agent finished {name} without a commit. Its output is in {log}")
    git(folder, "clean", "-ffdXq")  # dependencies and build output, which can take gigabytes


def measure(runs: Path, tasks: dict) -> dict[str, dict]:
    """{run: {issue: result}} for every run on this machine, priced from the agents' logs."""
    notes = {(p.parent.name, p.stem): json.loads(p.read_text()) for p in sorted(runs.glob("*/*.json"))}
    notes = {(run, name): n for (run, name), n in notes.items() if name in tasks and (runs / run / name).exists()}
    if not notes:
        return {}
    calls = tokbench.read_calls(min(n["began"] for n in notes.values()))
    found: dict[str, dict] = {}
    for (run, name), note in notes.items():
        folder, start, ended = runs / run / name, tasks[name]["start"], note.get("ended")
        used = [c for c in calls if note["began"] <= c.when <= (ended or c.when)]
        used = [c for c in used if Path(c.where or "/").is_relative_to(folder)]
        used = [c for c in used if ended and note["session"] in f"{c.agent} {c.key}"] or used
        lines, _ = tokbench.count_lines(git(folder, "diff", "--numstat", start))
        found.setdefault(run, {})[name] = {
            "usd": round(sum(c.usd for c in used), 4) if used else None,
            "minutes": round((ended - note["began"]) / 60, 1) if ended else None,
            "lines": lines["code"],
            "committed": git(folder, "rev-parse", "HEAD") != start,
            "models": sorted({c.model or "unknown" for c in used}),
        }
    return found


def table(columns: dict[str, dict], tasks: dict) -> str:
    """A row per issue and a column per run. The last row compares each run with the first, on issues both finished."""

    def cell(r: dict | None) -> str:
        if not r:
            return "-"
        cost = "no logs" if r["usd"] is None else f"${r['usd']:.2f}"
        minutes = f" {r['minutes']:.0f}m" if r["minutes"] else ""
        return cost + minutes + ("" if r["committed"] else " no commit")

    def against(first: dict, r: dict) -> str:
        both = [n for n in r if n in first and all(x["usd"] and x["committed"] for x in (r[n], first[n]))]
        times = [r[n]["usd"] / first[n]["usd"] for n in both]
        return f"{statistics.geometric_mean(times):.2f}x over {len(times)}" if times else "-"

    first = next(iter(columns.values()))
    rows = [["issue", *columns]]
    rows += [[n, *(cell(c.get(n)) for c in columns.values())] for n in tasks if any(n in c for c in columns.values())]
    rows += [[f"against {next(iter(columns))}", *(against(first, c) for c in columns.values())]]
    widths = [max(map(len, column)) for column in zip(*rows)]
    return "\n".join("  ".join(x.ljust(w) for x, w in zip(row, widths)).rstrip() for row in rows)


def pack(home: Path, tasks: dict) -> Path:
    """Lay each finished run beside the merged fix, as A and B in random order, for a reviewer who can't tell which is
    which. The answers go in key.json, outside the folders a reviewer needs."""
    review, key = home / "review", {}
    for name, task in tasks.items():
        folder = home / name
        if not folder.exists() or git(folder, "rev-parse", "HEAD") == task["start"]:
            continue
        git(folder, "fetch", "-q", "--no-tags", "--depth", "1", "--", task["repo"], task["fix"])
        mine, merged = (git(folder, "diff", task["start"], x, "--", ".", *GENERATED) for x in ("HEAD", task["fix"]))
        key[name] = random.choice("AB")
        (review / name).mkdir(parents=True, exist_ok=True)
        (review / name / "issue.md").write_text(f"# {task['title']}\n\n{task['text']}\n")
        for side in "AB":
            (review / name / f"{side}.diff").write_text((mine if side == key[name] else merged) + "\n")
    if not key:
        raise Problem(f"No finished runs in {home}. Start one with `sembench run`.")
    (review / "key.json").write_text(json.dumps(key, indent=2) + "\n")
    return review
