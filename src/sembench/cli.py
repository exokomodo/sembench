import json
import re
import shutil
from pathlib import Path
from typing import Annotated, Callable, Optional

import typer

import sembench.replay
import sembench.tokbench

app = typer.Typer(name="sembench", no_args_is_help=True, rich_markup_mode="rich")

Issues = Annotated[list[str], typer.Argument(metavar="ISSUE...", help="Names from `sembench list`, or `all`.")]
Runs = Annotated[Path, typer.Option("--dir", help="Where checkouts and results are kept.")]
Tasks = Annotated[
    Path,
    typer.Option("--tasks", exists=True, dir_okay=False, help="A file of your own issues, laid out like tasks.json."),
]


def plain(name: str) -> bool:
    """Names become folders, and issue files get swapped between people."""
    return bool(re.fullmatch(r"\w[\w.-]*", name))


def each(issues: list[str], tasks: Path, work: Callable[[str, dict], None]) -> None:
    """Do `work` for every issue asked for. One that fails doesn't stop the rest."""
    known, failed = json.loads(tasks.read_text()), False
    for name in known if issues == ["all"] else issues:
        try:
            if name not in known:
                raise sembench.replay.Problem(f"There is no issue called {name}. Pick from: {', '.join(known)}")
            if not plain(name):
                raise sembench.replay.Problem(f"Rename {name!r} in {tasks}. An issue needs a plain name, like app-7.")
            work(name, known[name])
        except sembench.replay.Problem as e:
            typer.echo(e, err=True)
            failed = True
    if failed:
        raise typer.Exit(1)


def run_folder(runs: Path, name: str) -> Path:
    if not plain(name):
        raise typer.BadParameter("use a plain name, like grok or opus-high", param_hint="--name")
    return runs.expanduser().resolve() / name


@app.command()
def usage(
    days: Annotated[int, typer.Option(help="How far back to look.")] = 30,
    author: Annotated[Optional[str], typer.Option(help="Regex for your git name or email.")] = None,
    out: Annotated[
        Optional[Path], typer.Option("--json", help="Also save the table here, to swap with others.")
    ] = None,
):
    """What each change you landed cost, per repo, from the logs your agents already keep."""
    sembench.tokbench.report(days, author, out)


@app.command("list")
def list_issues(tasks: Tasks = sembench.replay.TASKS):
    """The issues to run, and any tool they need that you don't have."""
    for name, t in json.loads(tasks.read_text()).items():
        missing = [tool for tool in t["needs"] if not shutil.which(tool)]
        typer.echo(
            f"{name:22}{t['stack']:13}{t['title'][:70]}" + (f"  (needs {', '.join(missing)})" if missing else "")
        )


@app.command()
def prep(
    issues: Issues,
    name: Annotated[str, typer.Option(help="What to call this run.")] = "by-hand",
    runs: Runs = sembench.replay.RUNS,
    tasks: Tasks = sembench.replay.TASKS,
):
    """Only check the issues out, to work on them with an agent you start yourself."""
    home = run_folder(runs, name)

    def work(issue: str, task: dict) -> None:
        folder = sembench.replay.prep(issue, task, home)
        typer.echo(f"Start your agent in {folder}\nand give it the text in {home / issue}.prompt.txt")

    each(issues, tasks, work)


@app.command()
def run(
    issues: Issues,
    model: Annotated[str, typer.Option(help="Model for Claude Code.")] = "claude-opus-5-6",
    effort: Annotated[str, typer.Option(help="Effort for Claude Code.")] = "medium",
    cmd: Annotated[
        Optional[str],
        typer.Option(
            help="Use another agent: a shell command that finds the prompt on stdin, or in the file $PROMPT names."
        ),
    ] = None,
    name: Annotated[Optional[str], typer.Option(help="What to call this run. Needed with --cmd.")] = None,
    runs: Runs = sembench.replay.RUNS,
    tasks: Tasks = sembench.replay.TASKS,
):
    """Let an agent work on issues, one after another. Claude Code unless you give --cmd."""
    if cmd and not name:
        raise typer.BadParameter("say what to call this run, such as --name grok", param_hint="--name")
    home = run_folder(runs, name or f"{model}-{effort}")
    command = cmd or sembench.replay.claude(model, effort)

    def work(issue: str, task: dict) -> None:
        typer.echo(f"{issue}: running in {home / issue}")
        sembench.replay.run(issue, task, home, command)

    each(issues, tasks, work)
    typer.echo("Done. See the costs with `sembench score`.")


@app.command()
def score(
    files: Annotated[
        Optional[list[Path]],
        typer.Argument(exists=True, dir_okay=False, help="Results somebody else saved with --json."),
    ] = None,
    out: Annotated[Optional[Path], typer.Option("--json", help="Also save your own results here.")] = None,
    runs: Runs = sembench.replay.RUNS,
    tasks: Tasks = sembench.replay.TASKS,
):
    """What every run cost, issue by issue, beside the recorded baseline."""
    known = json.loads(tasks.read_text())
    mine = sembench.replay.measure(runs.expanduser().resolve(), known)
    columns = json.loads(sembench.replay.BASELINE.read_text()) | mine
    try:
        for file in files or []:
            for run_name, results in json.loads(file.read_text()).items():
                columns[f"{run_name} ({file.stem})" if run_name in columns else run_name] = results
        typer.echo(sembench.replay.table(columns, known))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise typer.BadParameter("give it files that somebody saved with `sembench score --json`", param_hint="FILES")
    models = {m for results in mine.values() for r in results.values() for m in r["models"]}
    unpriced = sorted(m for m in models if not sembench.tokbench.price(m) and not m.startswith("grok"))
    if unpriced:
        typer.echo(f"No price for {', '.join(unpriced)}, so it counts as $0. Add it to PRICES in tokbench.py.")
    if not mine:
        typer.echo("You have no runs yet. Start one with `sembench run hymnshare-947`.")
    if out:
        out.write_text(json.dumps(mine, indent=2) + "\n")
        typer.echo(f"Wrote {out}")


@app.command()
def pack(
    name: Annotated[str, typer.Option(help="The run to review.")],
    runs: Runs = sembench.replay.RUNS,
    tasks: Tasks = sembench.replay.TASKS,
):
    """Set a run beside the merged fixes as unlabeled A and B, for a blind review of quality."""
    try:
        review = sembench.replay.pack(run_folder(runs, name), json.loads(tasks.read_text()))
    except sembench.replay.Problem as e:
        typer.echo(e, err=True)
        raise typer.Exit(1)
    typer.echo(f"Give a reviewer one folder at a time from {review}. key.json there says which side is the run.")


def main():
    app()


if __name__ == "__main__":
    main()
