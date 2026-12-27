#!/usr/bin/env python3
"""What a landed change costs in AI tokens, per repo.

Reads the logs that Claude Code, Antigravity CLI and Grok CLI already keep on this
machine, prices every call at API list prices, and divides by the code you landed on
each repo's default branch. Read only, standard library only.

Dollars are list prices, used as one yardstick across models. They are not your bill.
Compare code with code and prose with prose: agents that read scans or sources to write text
spend far more per line than agents that write code. The prose column is the share of changes
that were mostly text. Transcripts you have deleted cannot be counted.

This file also runs on its own, with nothing installed, on Python 3.9 or newer: python3 tokbench.py --help
"""

import argparse
import collections
import functools
import glob
import json
import multiprocessing
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from datetime import datetime
from multiprocessing.pool import ThreadPool
from pathlib import Path
from urllib.parse import unquote

HOME = os.path.expanduser("~")
CLAUDE = HOME + "/.claude/projects"
ANTIGRAVITY = [
    HOME + "/.gemini/antigravity-cli/conversations",
    HOME + "/.t3/userdata/providers/antigravity/*/antigravity-acp/conversations",
]
GROK = HOME + "/.grok/sessions"

# $ per million tokens: input, cache read, 5-minute cache write, 1-hour cache write, output. First match wins.
# From https://platform.claude.com/docs/en/about-claude/pricing and https://aistudio.google.com/docs/pricing,
# checked 2026-12-27.
# ponytail: Google also charges for Gemini 4 cache writes from 2027-01-12, which nothing here counts
PRICES = [
    (re.compile(r"(?:%s)(?!-\d\b)" % k), v)  # a version that isn't listed gets no price, not its neighbor's
    for k, v in (
        ("claude-(fable|mythos)-5-2", (8, 0.2, 10, 16, 40)),
        ("claude-(fable|mythos)-5-1", (10, 0.25, 12.5, 20, 50)),
        ("claude-(fable|mythos)-5", (10, 1, 12.5, 20, 50)),
        ("claude-opus-5-[56]", (4, 0.2, 5, 8, 20)),
        ("claude-opus-(5|4-[5-8])", (5, 0.5, 6.25, 10, 25)),
        ("claude-sonnet-5-[56]", (2, 0.1, 2.5, 4, 10)),
        ("claude-sonnet-5", (2, 0.2, 2.5, 4, 10)),
        ("claude-sonnet-4-[56]", (3, 0.3, 3.75, 6, 15)),
        ("claude-haiku-5-5", (0.1, 0.01, 0.125, 0.2, 0.5)),
        ("claude-haiku-4-5", (1, 0.1, 1.25, 2, 5)),
        # ponytail: the Antigravity flash worker has no public price, so it is priced as Hydrogen
        ("hydrogen|helium|gemini-flash", (1.5, 0.075, 0, 0, 7.5)),
        ("carbon", (4, 0.2, 0, 0, 20)),
        ("neon|orchestrator", (3, 0.15, 0, 0, 15)),
    )
]

LANG = {
    e: lang
    for lang, exts in {
        "Scheme": "scm ss sld sls sps",
        "Rust": "rs",
        "Go": "go",
        "Dart": "dart",
        "Clojure": "clj cljs cljc edn",
        "TS/JS": "ts tsx js jsx mjs cjs mts",
        "Astro": "astro",
        "Vue": "vue",
        "Svelte": "svelte",
        "CSS": "css scss",
        "HTML": "html",
        "C": "c h cc cpp hpp",
        "Swift": "swift",
        "Kotlin": "kt",
        "Java": "java",
        "Python": "py",
        "Ruby": "rb",
        "PHP": "php",
        "Shell": "sh bash",
        "Nix": "nix",
        "SQL": "sql",
        "Asm": "s asm",
        "Starlark": "bzl star bazel",
        "Terraform": "tf",
    }.items()
    for e in exts.split()
}
NOT_WRITTEN = re.compile(  # generated, vendored or recorded files are not work
    r"(^|/)(vendor|third_party|node_modules|dist|build|generated|gen|goldens?|fixtures|testdata|__snapshots__)/"
    r"|(^|/)l10n/.*\.dart$|\.(g|freezed|gr|mocks)\.dart$|\.pb\.go$|_gen\.go$|\.min\.js$|\.d\.ts$"
)
PROSE = set("md mdx markdown txt tex dj djot rst adoc org usfm usx sfm bib po musicxml abc ly".split())
DATA = set("json jsonl xml tsv csv yml yaml".split())  # transcriptions are kept in these, but scripts also write them
SETTINGS = re.compile(
    r"(^|/)\.|(^|/)(package|tsconfig|composer|manifest|renovate|knip)[^/]*\.json$|[.-]lock|\.config\."
)

Call = collections.namedtuple("Call", "harness key when model effort where agent input read write5 write1 output usd")


def context(call):
    """How many tokens the model was sent."""
    return call.input + call.read + call.write5 + call.write1


def price(model):
    return next((p for rx, p in PRICES if rx.search(model or "")), None)


def cost(model, *tokens):
    p = price(model)
    usd = sum(a * b for a, b in zip(p, tokens)) / 1e6 if p else 0.0
    # Haiku 5.5 is the one model priced by prompt length. Cached tokens count toward it.
    return usd * 5 if "haiku-5-5" in (model or "") and sum(tokens[:4]) > 100_000 else usd


def seconds(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def claude_file(path):
    """One transcript. A response is logged once per content block, so keep its largest (final) count."""
    calls: dict = {}
    start = None
    with open(path, "rb", buffering=1 << 20) as f:
        for line in f:
            if b'"type":"assistant"' not in line[-6000:] and b'"type": "assistant"' not in line[-6000:]:
                continue  # skips embedded images without parsing them
            try:
                d = json.loads(line)
            except ValueError:
                continue
            m = d.get("message") or {}
            u = m.get("usage")
            if d.get("type") != "assistant" or not u or m.get("model") == "<synthetic>":
                continue
            start = start or d.get("cwd")
            write = u.get("cache_creation_input_tokens") or 0
            hour = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0
            t = (
                u.get("input_tokens") or 0,
                u.get("cache_read_input_tokens") or 0,
                write - hour,
                hour,
                u.get("output_tokens") or 0,
            )
            key = "%s:%s" % (m.get("id"), d.get("requestId"))
            if key not in calls or t[4] >= calls[key].output:
                calls[key] = Call(
                    "Claude Code",
                    key,
                    seconds(d["timestamp"]),
                    m.get("model"),
                    d.get("effort"),
                    start,
                    path,
                    *t,
                    cost(m.get("model"), *t) * (2 if u.get("speed") == "fast" else 1),
                )
    return list(calls.values())


def fields(b):
    """Yield (field number, value) from one protobuf message."""

    def varint(i):
        v = shift = 0
        while True:
            v, shift, more, i = v | (b[i] & 127) << shift, shift + 7, b[i] > 127, i + 1
            if not more:
                return v, i

    i = 0
    while i < len(b):
        k, i = varint(i)
        if k & 7 == 0:
            v, i = varint(i)
        else:
            n, i = {1: (8, i), 5: (4, i)}.get(k & 7) or varint(i)
            end = i + n
            v, i = b[i:end], end
        yield k >> 3, v


def workspaces(b):
    """Every file:// path inside a protobuf message."""
    try:
        for _, v in fields(b):
            if isinstance(v, bytes):
                yield from [unquote(v[7:].decode("utf8", "replace"))] if v.startswith(b"file://") else workspaces(v)
    except IndexError:  # not a nested message
        return


def antigravity_file(path):
    """One conversation database. Field numbers were checked against T3 Code's own count, call by call."""
    db, out = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5), []
    try:
        blob = b"".join(r[0] or b"" for r in db.execute("select data from trajectory_metadata_blob"))
        paths = list(workspaces(blob))  # a subagent's own worktree is often deleted, but its parent repo is listed too
        where = next(filter(clone, paths), paths[0] if paths else None)
        when = os.path.getmtime(path)
        for (b,) in db.execute("select metadata from steps where metadata is not null order by idx limit 1"):
            for _, v in fields(b):
                if isinstance(v, bytes) and 4 < len(v) < 16:
                    when = dict(fields(v)).get(1, when)
                    break
        for (b,) in db.execute("select data from gen_metadata order by idx"):
            for f, gen in fields(b):
                if f != 1:
                    continue
                g = list(fields(gen))
                model = next((v.decode() for n, v in g if n == 19), "")
                for u in (dict(fields(v)) for n, v in g if n == 4):
                    t = (u.get(2, 0), u.get(5, 0), 0, 0, u.get(3, 0))
                    key = (u.get(11) or u.get(7) or b"").decode("utf8", "replace")
                    out.append(Call("Antigravity", key, when, model, None, where, path, *t, cost(model, *t)))
    except (sqlite3.Error, ValueError, IndexError) as e:
        print("skipped %s: %s" % (path, e), file=sys.stderr)
    finally:
        db.close()
    return out


def grok_session(path):
    """One session. Grok records totals per model, plus its own cost in ticks of 1e-10 dollars."""
    folder, out = os.path.dirname(path), []
    with open(path) as f, open(folder + "/summary.json") as g:
        usage, s = json.load(f)["session"]["modelUsage"], json.load(g)
    where = s.get("git_root_dir") or (s.get("info") or {}).get("cwd")
    for model, u in usage.items():
        n = max(u["modelCalls"], 1)
        read = u["cachedReadTokens"] / n
        t = (u["inputTokens"] / n - read, read, 0, 0, u["outputTokens"] / n)
        out += [
            Call(
                "Grok",
                "%s:%s:%d" % (folder, model, i),
                seconds(s["created_at"]),
                model,
                s.get("reasoning_effort"),
                where,
                None,
                *t,
                u["costUsdTicks"] / 1e10 / n,
            )
            for i in range(n)
        ]
    return out


def read_calls(since):
    """Every model call the agents have logged on this machine since then, each counted once."""

    def fresh(pattern):
        return [f for f in glob.iglob(pattern, recursive=True) if os.path.getmtime(f) >= since]

    jobs = [
        (claude_file, fresh(CLAUDE + "/**/*.jsonl")),
        (antigravity_file, [f for d in ANTIGRAVITY for f in fresh(d + "/*.db")]),
        (grok_session, fresh(GROK + "/*/*/usage.json")),
    ]
    calls: dict = {}
    with multiprocessing.Pool(min(5, max(1, (os.cpu_count() or 2) // 2))) as pool:
        for reader, files in jobs:
            for batch in pool.imap_unordered(reader, sorted(files, key=os.path.getsize, reverse=True)):
                for c in batch:
                    k = (c.harness, c.key)  # forks and resumed sessions repeat earlier calls
                    if c.when >= since and (k not in calls or c.output > calls[k].output):
                        calls[k] = c
    return list(calls.values())


def git(where, *args):
    r = subprocess.run(["git", "-C", str(where), *args], capture_output=True, text=True, errors="replace")
    return r.stdout.strip() if r.returncode == 0 else ""


@functools.lru_cache(None)
def clone(where):
    """(repo name, git folder, remote) for a folder, or for its nearest parent if it was deleted."""
    p = Path(where or "/nowhere")
    while not p.is_dir():
        p = p.parent
    for remote in ("upstream", "origin"):  # in a fork, work lands upstream
        url = git(p, "config", "--get", "remote.%s.url" % remote)
        if url:
            # worktrees share one git folder, so its history is read once
            return (
                re.sub(r"^\w+://[^/]+/|^[^/:]+:|\.git/?$", "", url),
                git(p, "rev-parse", "--path-format=absolute", "--git-common-dir"),
                remote,
            )
    return None


def branch(folder, remote):
    """(time of last commit, folder, ref) for the remote's default branch, as last fetched."""
    for name in ("HEAD", "main", "master"):
        ref = "refs/remotes/%s/%s" % (remote, name)
        when = git(folder, "log", "-1", "--format=%ct", ref)
        if when:
            return int(when), folder, ref
    return 0, folder, ""


def count_lines(numstat):
    """Lines changed by kind of file, and code lines by language, from `git diff --numstat` output."""
    lines: collections.Counter = collections.Counter()
    langs: collections.Counter = collections.Counter()
    for row in numstat.splitlines():
        if row.count("\t") != 2:
            continue
        added, deleted, path = row.rstrip("}").split("\t")
        ext = path.rsplit(".", 1)[-1].lower()
        if added == "-" or NOT_WRITTEN.search(path):
            continue
        n = int(added) + int(deleted)
        if ext in LANG:
            langs[LANG[ext]] += n
            lines["code"] += n
        elif not SETTINGS.search(path):
            lines["prose" if ext in PROSE else "data" if ext in DATA else "other"] += n
    return lines, langs


def kind(lines):
    """Whether a change is code or prose, by where most of its lines are. Ten data lines weigh as one line of text."""
    text = lines["prose"] + lines["data"] / 10
    return "prose" if text > max(lines["code"], 2) else "code" if lines["code"] else "other"


def landed(tip, since, author):
    """Changes, their kinds and code lines by `author` on one branch, given as `branch` returns it."""
    when, folder, ref = tip
    who = author or "|".join(
        re.escape(x) for x in (git(folder, "config", "user.email"), git(folder, "config", "user.name")) if x
    )
    if not ref or not who:
        return {}
    kinds: collections.Counter = collections.Counter()
    langs: collections.Counter = collections.Counter()
    log = git(
        folder, "log", "--first-parent", "-m", "--numstat", "--since=%d" % since, "--format=%x01%P%x02%an <%ae>", ref
    )
    for change in log.split("\x01")[1:]:
        head, _, body = change.partition("\n")
        parents, name = head.split("\x02")
        parents = parents.split()
        if len(parents) > 1:  # a merge belongs to whoever wrote the branch, not whoever pressed the button
            name = git(folder, "log", "--format=%an <%ae>", "%s..%s" % tuple(parents[:2]))
        if not re.search(who, name, re.I):
            continue
        lines, written = count_lines(body)
        kinds[kind(lines)] += 1
        langs += written
    return dict(
        changes=sum(kinds.values()),
        kinds=dict(kinds),
        code_lines=sum(langs.values()),
        languages=dict(langs.most_common()),
        branch_updated=when,
    )


# Claude's holiday offer: use between these times counts half toward the limit.
# https://support.claude.com/en/articles/19096155 (delete once these weeks are out of range)
OFFER = seconds("2026-12-21T19:00:00Z"), seconds("2027-01-04T00:00:00Z")


def claude_week(calls):
    """What an ordinary week of the Claude plan is worth, from the usage reading Claude Code caches on disk.

    The file is undocumented, so a missing or changed one just means no answer. Use of the same
    plan on other machines or on claude.ai is not in these logs and makes the cap read low.
    A limit reset partway through the week makes it read high.
    """
    try:
        with open(HOME + "/.claude.json") as f:
            d = json.load(f)
        reading = d["cachedUsageUtilization"]
        week = reading["utilization"]["seven_day"]
        used, end = week.get("utilization_precise") or week["utilization"], seconds(week["resets_at"])
        week = [
            c
            for c in calls
            if c.harness == "Claude Code" and end - 7 * 86400 <= c.when <= reading["fetchedAtMs"] / 1000
        ]
        counted = sum(c.usd / 2 if OFFER[0] <= c.when < OFFER[1] else c.usd for c in week)
        return dict(
            plan=(d.get("oauthAccount") or {}).get("organizationRateLimitTier"),
            used_percent=used,
            spent_usd=sum(c.usd for c in week),
            cap_usd=100 * counted / used if used >= 5 else None,
        )  # too little used to extrapolate
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def report(days=30, author=None, out=None):
    """Print what landed changes cost, per repo. `out` also saves the table as JSON."""
    since = time.time() - days * 86400

    calls = read_calls(since)
    if not calls:
        sys.exit(
            "No usage logs from the last %d days. Looked in:\n  %s\n"
            "Try a larger --days, or run this on the machine where you use the agents."
            % (days, "\n  ".join([CLAUDE, *ANTIGRAVITY, GROK]))
        )

    folders = list({c.where for c in calls})
    with ThreadPool(8) as pool:
        names = dict(zip(folders, pool.map(clone, folders)))
    known = {n[0].rsplit("/", 1)[-1].lower(): n for n in names.values() if n}

    def repo(where):
        hit = names[where] or next((known[p.lower()] for p in Path(where or "").parts if p.lower() in known), None)
        return hit[0] if hit else "(no repo) " + Path(where or "?").name

    total, by = sum(c.usd for c in calls) or 1, collections.defaultdict(list)
    for c in calls:
        by[repo(c.where)].append(c)
    for name in [n for n, cs in by.items() if n.startswith("(no repo) ") and sum(c.usd for c in cs) < 0.01 * total]:
        by["(no repo)"] += by.pop(name)
    clones = collections.defaultdict(set)
    for n in names.values():
        if n:
            clones[n[0]].add(n[1:])

    with ThreadPool(4) as pool:  # several clones of one repo: use the one fetched most recently
        work = dict(
            pool.map(
                lambda n: (n, landed(max(branch(*x) for x in clones[n]), since, author)),
                [n for n in by if clones[n]],
                chunksize=1,
            )
        )
    rows = []
    for name, cs in by.items():
        first: dict = {}
        for c in cs:
            if c.agent and (c.agent not in first or c.when < first[c.agent].when):
                first[c.agent] = c
        rows.append(
            dict(
                repo=name,
                usd=sum(c.usd for c in cs),
                calls=len(cs),
                input=round(sum(c.input for c in cs)),
                cache_read=round(sum(c.read for c in cs)),
                cache_write=round(sum(c.write5 + c.write1 for c in cs)),
                output=round(sum(c.output for c in cs)),
                context_per_call=round(sum(map(context, cs)) / len(cs)),
                opening_context=round(statistics.median(map(context, first.values()))) if first else None,
                last_used=max(c.when for c in cs),
                **{
                    "changes": 0,
                    "kinds": {},
                    "code_lines": 0,
                    "languages": {},
                    "branch_updated": None,
                    **work.get(name, {}),
                },
            )
        )
    rows.sort(key=lambda r: -r["usd"])

    print(
        "Last %d days: %s. List-price value $%s.\n"
        % (
            days,
            ", ".join(
                "%s %s calls" % (h, format(n, ","))
                for h, n in collections.Counter(c.harness for c in calls).most_common()
            ),
            format(round(total), ","),
        )
    )
    print(
        "%-30s %-14s %8s %6s %8s %6s %9s %11s %11s %9s %9s %9s"
        % (
            "repo",
            "mostly",
            "$ total",
            "share",
            "changes",
            "prose",
            "$/change",
            "lines/chg",
            "$/100 lines",
            "calls/chg",
            "ctx/call",
            "opening",
        )
    )

    def div(x, y, f):
        return f % (x / y) if y else "-"

    for r in rows:
        if r["usd"] < 0.005 * total and not r["changes"]:
            continue
        n, code = r["changes"], r["code_lines"]
        print(
            "%-30s %-14s %8.0f %5.1f%% %8d %6s %9s %11s %11s %9s %8.0fk %8s"
            % (
                r["repo"][:30],
                "/".join(x for x, v in r["languages"].items() if v >= 0.2 * code) or "-",
                r["usd"],
                100 * r["usd"] / total,
                n,
                div(100 * r["kinds"].get("prose", 0), n, "%.0f%%"),
                div(r["usd"], n, "%.2f"),
                div(code, n, "%.0f"),
                div(100 * r["usd"], code, "%.2f"),
                div(r["calls"], n, "%.0f"),
                r["context_per_call"] / 1e3,
                "%.0fk" % (r["opening_context"] / 1e3) if r["opening_context"] else "-",
            )
        )

    models: collections.Counter = collections.Counter()
    for c in calls:
        models["%s%s" % (c.model or "unknown", " (%s)" % c.effort if c.effort else "")] += c.usd
    print("\nSpend by model: " + ", ".join("%s %.0f%%" % (m, 100 * v / total) for m, v in models.most_common(6)))
    week = claude_week(calls)
    if week and week["cap_usd"]:
        print(
            "Claude plan (%s): %.0f%% of this week's limit went on $%s. "
            "An ordinary week is worth about $%s at list prices.%s"
            % (
                week["plan"],
                week["used_percent"],
                format(week["spent_usd"], ",.0f"),
                format(round(week["cap_usd"], -1), ",.0f"),
                " The holiday offer doubles that until January 3." if time.time() < OFFER[1] else "",
            )
        )
    for r in rows:
        if r["branch_updated"] and r["last_used"] - r["branch_updated"] > 3 * 86400:
            print(
                "Note: %s's default branch looks old here. Run `git fetch` in it, or its changes are undercounted."
                % r["repo"]
            )
    unpriced = collections.Counter(c.model for c in calls if c.harness != "Grok" and not price(c.model))
    if sum(unpriced.values()) > 0.005 * len(calls):
        print(
            "Note: no price for %s, so these count as $0. Add them to PRICES."
            % ", ".join("%s (%d calls)" % (m or "an unnamed model", n) for m, n in unpriced.items())
        )
    if out:
        Path(out).write_text(
            json.dumps(dict(days=days, claude_week=week, repos=rows, spend_by_model=dict(models)), indent=1)
        )
        print("Wrote %s" % out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--days",
        type=int,
        default=30,
        help="how far back to look (default 30; Claude Code deletes transcripts after 30 days unless you raise "
        "cleanupPeriodDays)",
    )
    ap.add_argument("--author", help="regex for your git name or email (default: each repo's git user)")
    ap.add_argument("--json", metavar="FILE", help="also write the table as JSON, to swap with someone else")
    a = ap.parse_args()
    report(a.days, a.author, a.json)


if __name__ == "__main__":
    main()
