"""Opt-in Firstmate watcher check and the interactive Subzero goal picker it opens."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import shlex
import shutil
import stat
import sys
from pathlib import Path, PurePath
from typing import Any
from uuid import UUID, uuid4

import click

from subzero import client
from subzero.agents.runner import ToolRun, default_executor

CHECK_ID = "subzero-dispatch"
TMUX = ["tmux", "-L", CHECK_ID]
NOTICE = "@subzero-dispatch-notice"
HARNESSES = (
    "claude",
    "codex",
    "grok",
    "gemini",
    "pi",
    "pi-signed",
    "omp",
    "muse",
    "opencode",
    "cursor",
    "kimi",
    "agy",
    "rovo",
    "devin",
    "commandcode",
)
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
MODEL = re.compile(r"[\w][\w./:+@-]*", re.ASCII)
PROJECT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*")
POLL_SECONDS = 3


def _visible(text: str) -> str:
    return "".join(char if char.isprintable() else " " for char in text)


def _require(result: ToolRun) -> str:
    if result.returncode:
        raise click.ClickException(_visible((result.stderr or result.stdout).strip()))
    return result.stdout.strip()


def _api(method: str, path: str, **kwargs: Any) -> Any:
    return client.api(method, path, timeout=5, **kwargs)


def _queue() -> list[dict[str, Any]]:
    return list(_api("GET", "/api/v1/dispatch")["jobs"])


class Firstmate:
    def __init__(self, home: Path) -> None:
        self.home = home.resolve()
        self.state = self.home / "state"
        if not (self.home / "bin/fm-spawn.sh").is_file() or not self.state.is_dir():
            raise click.ClickException(f"Not an initialized Firstmate home: {self.home}")
        if (self.home / ".fm-secondmate-home").exists() or os.environ.get("FM_TASK_ID"):
            raise click.ClickException("Run the dispatch picker from the primary Firstmate home.")
        self.session = f"dispatch-{hashlib.sha256(os.fsencode(self.home)).hexdigest()[:12]}"
        self.target = f"={self.session}"
        self.argv = [
            sys.executable,
            "-m",
            "subzero.cli",
            "agent",
            "firstmate",
            "--home",
            str(self.home),
        ]

    def _fm(self, script: str, *args: str, timeout: float = 20) -> ToolRun:
        argv = [
            "env",
            "-u",
            "TMUX",
            "-u",
            "FM_ROOT_OVERRIDE",
            "-u",
            "FM_STATE_OVERRIDE",
            "-u",
            "FM_DATA_OVERRIDE",
            "-u",
            "FM_CONFIG_OVERRIDE",
            f"FM_HOME={self.home}",
        ]
        if script == "fm-spawn.sh":
            argv += [f"WT_BASE={Path.home() / 'Code/worktrees'}", f"FM_TMP_ROOT={self._scratch()}"]
        return default_executor([*argv, str(self.home / "bin" / script), *args], timeout)

    def _scratch(self) -> Path:
        config = self.home / "config/tmp-root"
        value = None
        if config.is_file() and not config.is_symlink():
            value = next(
                (
                    line
                    for raw in config.read_text().splitlines()
                    if (line := raw.strip()) and not line.startswith("#")
                ),
                None,
            )
        scratch = (Path.home() / "Code/.scratch").resolve()
        root = Path(value).expanduser().resolve() if value else None
        if root is None or not root.is_dir() or not root.is_relative_to(scratch):
            raise click.ClickException(
                "Set Firstmate's config/tmp-root to an existing directory under ~/Code/.scratch."
            )
        return root

    def install(self) -> None:
        path = self.state / f"{CHECK_ID}.check.sh"
        script = f"#!/bin/sh\nexec {shlex.join([*self.argv, '--check'])}\n"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
        except FileExistsError:
            if not stat.S_ISREG(path.lstat().st_mode) or path.read_text() != script:
                raise click.ClickException(
                    f"Existing hook differs: retire it with fm-check-unregister.sh {CHECK_ID}."
                ) from None
        else:
            with os.fdopen(fd, "w") as file:
                file.write(script)
        click.echo(_require(self._fm("fm-check-register.sh", CHECK_ID)))

    def check(self) -> None:
        """Watcher's slow check: don't read stdin, run a model, or take work."""
        if default_executor([*TMUX, "has-session", "-t", self.target], 2).returncode == 0:
            pending = default_executor([*TMUX, "show-options", "-qv", "-t", self.target, NOTICE], 2)
            if not pending.stdout.strip():
                return
            _require(default_executor([*TMUX, "set-option", "-qu", "-t", self.target, NOTICE], 2))
        else:
            if not _queue():
                return
            result = default_executor(
                [
                    *TMUX,
                    "new-session",
                    "-d",
                    "-s",
                    self.session,
                    "-c",
                    str(self.home),
                    "-e",
                    f"PATH={os.environ.get('PATH', os.defpath)}",
                    *self.argv,
                    "--watch",
                ],
                3,
            )
            if result.returncode:
                if default_executor([*TMUX, "has-session", "-t", self.target], 2).returncode == 0:
                    return  # Another check won the tmux singleton race.
                _require(result)
        click.echo(
            f"Subzero goals need a harness and model. Open: {shlex.join([*TMUX, 'attach', '-t', self.target])}"
        )

    def _notice(self, pending: bool) -> None:
        args = ["-t", self.target, NOTICE]
        default_executor(
            [
                *TMUX,
                "set-option",
                *([] if pending else ["-qu"]),
                *args,
                *(["1"] if pending else []),
            ],
            2,
        )

    def _profile(self) -> tuple[str, str, str]:
        config = self.home / "config/crew-dispatch.json"
        raw = json.loads(config.read_text()) if config.exists() else {}
        defaults = raw.get("default", []) if isinstance(raw, dict) else None
        if isinstance(defaults, dict):
            defaults = [defaults]
        if not isinstance(defaults, list):
            raise click.ClickException(
                "crew-dispatch.json must have a profile or profile list in default."
            )
        profiles: list[tuple[str, str, str]] = []
        for row in defaults:
            if not isinstance(row, dict):
                raise click.ClickException("Invalid default profile in crew-dispatch.json.")
            harness, model, effort = row.get("harness"), row.get("model", ""), row.get("effort", "")
            if (
                harness not in HARNESSES
                or not isinstance(model, str)
                or (model and not MODEL.fullmatch(model))
                or effort not in ("", *EFFORTS)
            ):
                raise click.ClickException(
                    "Invalid harness, model or effort in crew-dispatch.json."
                )
            profiles.append((harness, model, effort))
        if not profiles and not config.exists():
            fallback = self._fm("fm-harness.sh", "crew")
            if fallback.stdout.strip() in HARNESSES:
                profiles.append((fallback.stdout.strip(), "", ""))
        for i, (harness, model, effort) in enumerate(profiles, 1):
            click.echo(f"  {i}. {harness} / {model or 'harness default'} {effort}".rstrip())
        click.echo("Harnesses: " + ", ".join((*HARNESSES, "crew", "me")))
        while True:
            choice = (
                click.prompt("Harness, profile number, or q to go back", type=str).lower().strip()
            )
            if choice == "q":
                raise click.Abort
            if choice == "me":
                return "me", "", ""
            if choice == "crew" and len(profiles) == 1:
                choice = "1"
            if choice in {str(i) for i in range(1, len(profiles) + 1)}:
                harness, model, effort = profiles[int(choice) - 1]
                break
            if choice in HARNESSES:
                matches = [profile for profile in profiles if profile[0] == choice]
                harness, model, effort = matches[0] if len(matches) == 1 else (choice, "", "")
                break
            click.echo("Choose a listed harness or a numbered crew profile.")
        while True:
            picked = click.prompt(
                "Model (default for harness default, q to go back)", default=model or "default"
            )
            if picked == "q":
                raise click.Abort
            if MODEL.fullmatch(picked):
                return harness, "" if picked == "default" else picked, effort
            click.echo("Enter one model identifier.")

    def _project(self, job: dict[str, Any], harness: str) -> Path:
        if job.get("space") or job.get("worktree") or job.get("cwd"):
            raise click.ClickException(
                "This goal specifies an existing workspace. Choose me to take it without moving it."
            )
        if harness == "claude":
            permissions = self.home / "config/claude-permission-mode"
            if permissions.exists() and permissions.read_text().strip() != "bypass":
                raise click.ClickException(
                    "Firstmate's Claude permission mode is not bypass; choose another harness."
                )
        if not shutil.which(harness):
            raise click.ClickException(f"{harness} is not installed on this machine.")
        home = job.get("home") or ""
        name = home.removeprefix("projects/") if home.startswith("projects/") else ""
        if not name:
            name = click.prompt("Local project name under ~/Code", type=str)
        if not PROJECT.fullmatch(name) or name in ("firstmate", "worktrees"):
            raise click.ClickException(
                "Choose a project checkout, not a path or the Firstmate home."
            )
        code = (Path.home() / "Code").resolve()
        project = (code / name).resolve()
        if (
            project.parent != code
            or project == self.home
            or client.repo_root(str(project)) != project
        ):
            raise click.ClickException(f"No local project checkout for {name}.")
        remote = client.git(str(project), "remote", "get-url", "origin")
        repo = (
            PurePath(remote.removesuffix(".git").rsplit(":", 1)[-1]).name
            if remote
            else project.name
        )
        pool = code / "worktrees"
        parent = pool / repo
        if not PROJECT.fullmatch(repo) or not parent.is_dir() or parent.resolve() != parent:
            raise click.ClickException(
                f"Pre-create the managed worktree parent for {name} before dispatching."
            )
        self._scratch()
        return project

    def _prepare(self, job: dict[str, Any], project: Path, task: str) -> list[str]:
        mode = job["mode"]
        brief_flags, spawn_flags = ["--scout"], ["--scout"]
        if mode == "ship":
            posture = _require(self._fm("fm-project-mode.sh", "--raw", project.name)).split()
            if not posture or posture[0] not in ("no-mistakes", "direct-PR", "local-only"):
                raise click.ClickException(
                    "This project's delivery mode needs a Firstmate intake decision."
                )
            delivery, yolo = posture
            prefix = _require(self._fm("fm-project-mode.sh", "--branch-prefix", project.name))
            forge = _require(self._fm("fm-project-mode.sh", "--forge", project.name))
            common = ["--mode", delivery, "--branch-prefix", prefix]
            brief_flags = [*common, "--project", str(project)]
            if forge != "none":
                brief_flags += ["--forge", forge]
            spawn_flags = [*common, "--yolo", yolo]
        _require(self._fm("fm-brief.sh", task, project.name, *brief_flags))
        brief = self.home / "data" / task / "brief.md"
        template = brief.read_text()
        goal = "\n".join(f"> {line}" for line in job["goal"].splitlines())
        report = (
            "At the normal Firstmate completion gate, also return the actual result to Subzero: "
            f"`subzero done {job['id']} --result '<summary and any report/PR reference>'`. "
            "If this task cannot be completed, use `--failed` and give the reason. "
            "Do not mark a launch or interim progress as done."
        )
        brief.write_text(template.replace("{FIRSTMATE_SPEC}", report, 1).replace("{TASK}", goal, 1))
        # Firstmate requires a native lifecycle row before creating the worker.
        _require(
            self._fm(
                "fm-tasks-axi.sh",
                "add",
                task,
                "Subzero: " + _visible(job["goal"])[:100],
                "--kind",
                mode,
                "--repo",
                project.name,
            )
        )
        return spawn_flags

    def _assign(self, job: dict[str, Any], active: dict[str, str]) -> None:
        click.echo(_visible(job["goal"]))
        quota = default_executor(["quota-axi", "--no-credential-refresh", "--max-age", "90s"], 15)
        click.echo(
            quota.stdout.rstrip()
            if quota.returncode == 0 and quota.stdout
            else "Quota unavailable; headroom is unknown."
        )
        harness, model, effort = self._profile()
        project = None if harness == "me" else self._project(job, harness)
        if (
            project
            and sum("kind=secondmate" not in meta.read_text() for meta in self.state.glob("*.meta"))
            >= 2
        ):
            raise click.ClickException(
                "Both local Firstmate slots are occupied. The goal stays queued."
            )
        place = f" in {project}" if project else ""
        if not click.confirm(
            f"Claim {job['id'][:8]} for {harness} / {model or 'default'}{place}?", default=False
        ):
            return
        job_id = str(UUID(job["id"]))
        task = f"sz-{UUID(job_id).hex[:16]}-{uuid4().hex[:8]}"
        session = _api(
            "POST", "/api/v1/agents/start", json_body={"harness": harness, "name": task}
        )["id"]
        claimed = _api(
            "POST",
            "/api/v1/dispatch/claim",
            json_body={
                "session_id": session,
                "goal_id": job_id,
                "targets": [job["target"]],
            },
        )["job"]
        if not claimed:
            _api("POST", f"/api/v1/agents/{session}/end")
            click.echo("The goal could not be claimed; no worker was launched.")
            return
        if project is None:
            click.echo(
                f"Claimed for you. When finished: subzero done {job_id} --result '<what happened>'"
            )
            active[job_id] = session
            return
        prepared = False
        try:
            flags = self._prepare(claimed, project, task)
            prepared = True
            profile = ["--harness", harness]
            if model:
                profile += ["--model", model]
            if effort:
                profile += ["--effort", effort]
            result = self._fm("fm-spawn.sh", task, str(project), *flags, *profile, timeout=300)
            if result.returncode == 75:
                prepared = False
                # Exit 75 is Firstmate's guarantee that no worker or worktree was created.
                _require(self._fm("fm-tasks-axi.sh", "rm", task))
                brief = self.home / "data" / task / "brief.md"
                brief.unlink()
                _api(
                    "POST", f"/api/v1/dispatch/{job_id}/release", json_body={"session_id": session}
                )
                _api("POST", f"/api/v1/agents/{session}/end")
                click.echo(
                    _visible(result.stdout.strip()) or "Firstmate deferred; the goal stays queued."
                )
                return
            click.echo(_visible(_require(result)))
        except (click.ClickException, OSError) as exc:
            if prepared and not (self.state / f"{task}.meta").exists():
                removed = self._fm("fm-tasks-axi.sh", "rm", task)
                if removed.returncode:
                    click.echo(
                        f"Could not retire native backlog item {task}; inspect it in Firstmate.",
                        err=True,
                    )
            _api(
                "POST",
                f"/api/v1/dispatch/{job_id}/finish",
                json_body={"status": "failed", "result": str(exc)},
            )
            _api("POST", f"/api/v1/agents/{session}/end")
            raise
        active[job_id] = session

    def pick(self, *, watch: bool) -> None:
        if not sys.stdin.isatty():
            raise click.ClickException("Use a terminal for the Firstmate dispatch picker.")
        muted: set[str] = set()
        shown: tuple[str, ...] = ()
        active: dict[str, str] = {}
        first = True
        reprompt = False
        while True:
            try:
                jobs = {job["id"]: job for job in _queue()}
                for job_id, session in tuple(active.items()):
                    job = _api("GET", f"/api/v1/dispatch/{job_id}")
                    if job["status"] in ("done", "failed", "cancelled"):
                        _api("POST", f"/api/v1/agents/{session}/end")
                        del active[job_id]
                        click.echo(
                            f"\n{job_id[:8]} {job['status']}: {_visible(job.get('result') or '')}"
                        )
                        reprompt = True
            except client.ClientError:
                if not watch:
                    raise
                select.select([], [], [], POLL_SECONDS)
                continue
            muted.intersection_update(jobs)
            offered = tuple(job_id for job_id in jobs if job_id not in muted)
            if not watch and not offered and not active:
                return
            if offered != shown:
                if offered:
                    if watch and not shown and not first:
                        self._notice(True)
                    click.echo("\nWaiting Subzero goals:")
                    for job_id in offered:
                        job = jobs[job_id]
                        click.echo(
                            f"  {job_id[:8]}  [{job['target']}/{job['mode']}] {_visible(job['goal'])[:100]}"
                        )
                    reprompt = True
                else:
                    if watch:
                        self._notice(False)
                    click.echo("\nNo goals offered.")
                shown = offered
            if reprompt and offered:
                click.echo("Choose a job ID (q to cancel this batch; r to resume): ", nl=False)
            reprompt = False
            first = False
            if not select.select([sys.stdin], [], [], POLL_SECONDS)[0]:
                continue
            line = sys.stdin.readline()
            if not line:
                return
            choice = line.strip().lower()
            if choice == "q":
                if not watch:
                    return
                muted.update(jobs)
            elif choice == "r":
                muted.clear()
            else:
                matches = [job_id for job_id in offered if choice and job_id.startswith(choice)]
                if len(matches) == 1:
                    try:
                        self._assign(jobs[matches[0]], active)
                    except click.Abort:
                        pass
                    except (client.ClientError, click.ClickException, OSError, ValueError) as exc:
                        click.echo(_visible(str(exc)), err=True)
                elif offered:
                    click.echo("Enter a unique job ID from the list.")
                reprompt = True
