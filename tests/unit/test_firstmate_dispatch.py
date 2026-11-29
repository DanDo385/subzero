from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from click.testing import CliRunner, _NamedTextIOWrapper

from subzero.agents import firstmate
from subzero.agents.runner import ToolRun
from subzero.cli import main

A = str(UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"))
B = str(UUID("bbbbbbbb-cccc-dddd-eeee-ffffffffffff"))


@pytest.fixture
def firstmate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("FM_TASK_ID", raising=False)
    home = tmp_path / "firstmate"
    for folder in ("bin", "state", "config", "data"):
        (home / folder).mkdir(parents=True)
    (home / "bin/fm-spawn.sh").touch()
    (home / "config/crew-dispatch.json").write_text(
        json.dumps({"default": [{"harness": "omp", "model": "provider/model", "effort": "medium"}]})
    )
    (home / "config/tmp-root").write_text("~/Code/.scratch/firstmate/tmp\n")
    (tmp_path / "Code/.scratch/firstmate/tmp").mkdir(parents=True)
    (tmp_path / "Code/worktrees/demo").mkdir(parents=True)
    (tmp_path / "Code/demo").mkdir()
    monkeypatch.setattr(firstmate.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(firstmate.client, "repo_root", lambda cwd: Path(cwd))
    monkeypatch.setattr(firstmate.client, "git", lambda *args: None)
    return home


def test_empty_hook_does_not_open_tmux_session(firstmate_home: Path, monkeypatch):
    def api(method, path, **kwargs):
        assert (method, path) == ("GET", "/api/v1/dispatch")
        return {"jobs": []}

    def run(argv, timeout):
        assert argv[3] == "has-session", argv
        return ToolRun(1, "", "no server running")

    monkeypatch.setattr(firstmate.client, "api", api)
    monkeypatch.setattr(firstmate, "default_executor", run)
    out = CliRunner().invoke(main, ["agent", "firstmate", "--home", str(firstmate_home), "--check"])
    assert out.exit_code == 0, out.output
    assert out.output == ""


@pytest.mark.parametrize("deferred", [False, True])
def test_picker_runs_exact_goal_and_keeps_other_jobs_waiting(
    firstmate_home: Path, monkeypatch, deferred: bool
):
    jobs = {
        A: {
            "id": A,
            "mode": "scout",
            "target": "crew",
            "home": "projects/demo",
            "goal": "First goal",
        },
        B: {
            "id": B,
            "mode": "scout",
            "target": "claude",
            "home": "projects/demo",
            "goal": "Second goal",
        },
    }
    waiting = dict(jobs)
    held: set[str] = set()
    terminal: dict[str, str] = {}
    launched: list[str] = []
    native_rows: set[str] = set()

    def api(method: str, path: str, **kwargs: Any) -> dict:
        body = kwargs.get("json_body") or {}
        if method == "GET" and path == "/api/v1/dispatch":
            return {"jobs": list(waiting.values())}
        if path == "/api/v1/agents/start":
            return {"id": "firstmate-worker"}
        if path == "/api/v1/dispatch/claim":
            goal_id = body["goal_id"]
            assert body["targets"] == [jobs[goal_id]["target"]]
            held.add(goal_id)
            return {"job": waiting.pop(goal_id)}
        if path == f"/api/v1/dispatch/{B}/release":
            assert deferred and held == {B} and not native_rows
            held.remove(B)
            waiting[B] = jobs[B]
            return {}
        if path == f"/api/v1/dispatch/{B}" and method == "GET":
            return {"status": "done", "result": terminal[B]}
        if path == "/api/v1/agents/firstmate-worker/end":
            return {}
        pytest.fail(f"Unexpected API call: {method} {path}")

    def run(argv: list[str], timeout: float) -> ToolRun:
        if argv[0] == "quota-axi":
            return ToolRun(0, "provider quota snapshot", "")
        index = next(i for i, arg in enumerate(argv) if arg.endswith(".sh"))
        script, *args = argv[index:]
        task = args[1] if script.endswith("fm-tasks-axi.sh") else args[0]
        brief = firstmate_home / "data" / task / "brief.md"
        assert held == {B} and A in waiting
        if script.endswith("fm-brief.sh"):
            assert args[-1] == "--scout"
            brief.parent.mkdir()
            brief.write_text("## Captain's intent\n{TASK}\n## Firstmate spec\n{FIRSTMATE_SPEC}\n")
        elif script.endswith("fm-tasks-axi.sh"):
            if args[0] == "add":
                native_rows.add(task)
            else:
                assert args[0] == "rm"
                native_rows.remove(task)
        else:
            assert script.endswith("fm-spawn.sh")
            assert task in native_rows
            assert args[2:] == [
                "--scout",
                "--harness",
                "omp",
                "--model",
                "provider/model",
                "--effort",
                "medium",
            ]
            assert "Second goal" in brief.read_text()
            assert f"subzero done {B}" in brief.read_text()
            launched.append(task)
            if deferred:
                return ToolRun(75, "deferred: full", "")
            terminal[B] = "README title: Demo"
        return ToolRun(0, "", "")

    monkeypatch.setattr(firstmate.client, "api", api)
    monkeypatch.setattr(firstmate, "default_executor", run)
    monkeypatch.setattr(_NamedTextIOWrapper, "isatty", lambda self: True)
    monkeypatch.setattr(firstmate.select, "select", lambda readers, *args: (readers, [], []))
    out = CliRunner().invoke(
        main,
        ["agent", "firstmate", "--home", str(firstmate_home)],
        input="bbbbbbbb\ncrew\n\ny\nq\n",
    )
    assert out.exit_code == 0, out.exception or out.output
    assert len(launched) == 1, out.output
    assert "provider quota snapshot" in out.output
    assert "aaaaaaaa" in out.output and "bbbbbbbb" in out.output
    if deferred:
        assert set(waiting) == {A, B}
        assert "deferred: full" in out.output
    else:
        assert set(waiting) == {A}
        assert "bbbbbbbb done: README title: Demo" in out.output
