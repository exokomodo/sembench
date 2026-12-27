# Sembench

What AI coding work costs in tokens, across agents and models.

- `sembench usage` shows what each change you landed cost, per repo.
- `sembench run` gives any agent the same 13 real issues, and `sembench score` compares what the runs cost.

It reads the logs that Claude Code, Antigravity CLI and Grok CLI already keep on your machine. Dollars are API list
prices, used as one yardstick across models. They are not your bill.

## Setup

```sh
uv tool install git+https://github.com/exokomodo/sembench
```

To work on it, run `make venv` with Python 3.13 instead, then `. venv/bin/activate`.

## What your own work costs

```sh
sembench usage                    # the last 30 days, one row per repo
sembench usage --json me.json     # also saves the table, to swap with somebody
```

It only reads your logs and your local clones, and never uses the network. The same table comes from
[`tokbench.py`](./src/sembench/tokbench.py) alone, on Python 3.9 or newer with nothing installed:

```sh
python3 tokbench.py --json me.json
```

## The same issues for every agent

```sh
sembench list
sembench run hymnshare-947                               # Claude Code with Opus 5.6 at medium effort
sembench run --model claude-haiku-5-5 hymnshare-947
sembench run --name antigravity hymnshare-947 \
  --cmd 'agy -p "$(cat "$PROMPT")" --dangerously-skip-permissions --sandbox'
sembench score
```

Every issue was already fixed in a public repo. A run starts at the commit before that fix, in a checkout without the
fix or a remote, and ends when the agent has committed.

`score` sets your runs beside a baseline: Claude Code with Opus 5.6 at medium effort, once per issue, on December 26,
2026, in one developer's everyday setup. Add `--json mine.json` to save your runs, and give it somebody else's file to
see both: `sembench score theirs.json`.

A cheap run can still be a bad one. `sembench pack --name antigravity` lays each run beside the merged fix as unlabeled
A and B, for a person or another model to review blind.

### Before you compare

- **Your setup counts too.** Your global instructions, plugins and hooks apply to every run. MCP servers don't, in
  Claude Code.
- **One run is noisy.** Three of the issues had been done before in the same setup. Their reruns cost 0.86, 1.04 and
  1.29 times as much.
- **The fixes are public.** Claude Code runs in its own sandbox and can reach only the package registries. With `--cmd`,
  turn on your agent's sandbox and turn off its web search yourself.
- **Agents see little of your environment.** No tokens or keys are passed on, so an agent has to be signed in already.
- **Repo instructions aren't loaded for free.** Claude Code didn't load a repo's own `CLAUDE.md` in these checkouts, so
  the agent has to open it.
- **Grok is half tested.** Its logs are read and priced, but nobody has tried a run with it yet.

### Your own issues

Copy the layout of [`tasks.json`](./src/sembench/tasks.json) and pass your file with `--tasks`. `start` is the commit
before the fix, and `fix` is the merged one.

## Automation Included

- [Check](./.github/workflows/check.yml)
  - Lint
  - Format check
- [CI](./.github/workflows/ci.yml)
  - Run tests

## License

[MIT-0](./LICENSE). The text of the issues comes from the public projects linked in `tasks.json`, which are all
CC0-1.0 or MIT-0.
