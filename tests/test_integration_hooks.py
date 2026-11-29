"""The CLI and Claude Code hooks against a live server, end to end."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from conftest import requires_db
from subzero import client, prompt
from subzero.cli import main

pytestmark = requires_db


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config, state, claude = tmp_path / "config", tmp_path / "state", tmp_path / "claude"
    monkeypatch.setattr(client, "CONFIG_DIR", config)
    monkeypatch.setattr(client, "STATE_DIR", state)
    monkeypatch.setattr(prompt, "CONFIG_DIR", config)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.delenv("SUBZERO_CLIENT_URL", raising=False)
    monkeypatch.delenv("SUBZERO_CLIENT_TOKEN", raising=False)
    monkeypatch.delenv("SUBZERO_AGENT_SESSION", raising=False)
    return tmp_path


async def _run(*args: str, stdin: str | None = None, cwd: Path | None = None):
    def go():
        runner = CliRunner()
        if cwd is None:
            return runner.invoke(main, list(args), input=stdin, catch_exceptions=False)
        with runner.isolated_filesystem(temp_dir=cwd.parent):
            import os

            os.chdir(cwd)
            return runner.invoke(main, list(args), input=stdin, catch_exceptions=False)

    return await asyncio.to_thread(go)


@pytest.fixture
async def connected(services, live_server, home):
    await services.db.execute(
        "INSERT INTO pairing_codes (code, device_name, scopes) VALUES ('HOOKS42', 'mbp', '{ingest,agents}')"
    )
    result = await _run(
        "connect", str(live_server.base_url), "--code", "HOOKS42", "--machine", "mbp"
    )
    assert result.exit_code == 0, result.output
    return home


async def test_connect_saves_a_private_config_and_templates(connected) -> None:
    saved = json.loads((client.CONFIG_DIR / "client.json").read_text())
    assert saved["machine"] == "mbp" and saved["token"].startswith("szd_")
    assert oct((client.CONFIG_DIR / "client.json").stat().st_mode)[-3:] == "600"
    assert (client.CONFIG_DIR / "MEMORY.md").is_file()
    assert (client.CONFIG_DIR / "MACHINES.md").is_file()


async def test_hooks_install_merges_and_is_repeatable(home) -> None:
    claude = home / "claude"
    claude.mkdir()
    other = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "say done"}]}]}}
    (claude / "settings.json").write_text(json.dumps({"model": "opus", **other}))
    assert (await _run("hooks", "install")).exit_code == 0
    assert (await _run("hooks", "install")).exit_code == 0
    settings = json.loads((claude / "settings.json").read_text())
    assert settings["model"] == "opus"
    stop = [h["command"] for e in settings["hooks"]["Stop"] for h in e["hooks"]]
    assert stop[0] == "say done" and sum("subzero hook stop" in c for c in stop) == 1
    assert set(settings["hooks"]) == {"SessionStart", "UserPromptSubmit", "Stop", "SessionEnd"}
    assert (claude / "commands" / "dispatch.md").is_file()
    assert (claude / "settings.json.before-subzero").is_file()

    assert (await _run("hooks", "uninstall")).exit_code == 0
    settings = json.loads((claude / "settings.json").read_text())
    assert settings["hooks"] == other["hooks"]
    assert not (claude / "commands" / "dispatch.md").exists()


async def test_hooks_install_refuses_broken_json(home) -> None:
    (home / "claude").mkdir()
    (home / "claude" / "settings.json").write_text("{not json")
    result = await _run("hooks", "install")
    assert result.exit_code == 1
    assert (home / "claude" / "settings.json").read_text() == "{not json"


async def test_a_lesson_session_from_start_to_end(connected, services) -> None:
    lesson = connected / "zig-lessons"
    lesson.mkdir()
    (lesson / ".subzero").write_text("lesson/zig\n")
    payload = {"session_id": "cc-42", "cwd": str(lesson), "hook_event_name": "SessionStart"}

    started = await _run("hook", "session-start", stdin=json.dumps(payload))
    assert started.exit_code == 0
    assert "# subzero" in started.output
    assert "registered as `claude-code@mbp:zig-lessons` in lesson/zig" in started.output
    assert "MEMORY.md" in started.output
    row = await services.db.fetchrow(
        "SELECT * FROM agent_sessions WHERE external_id = 'claude-code:cc-42'"
    )
    assert row["home"] == "lesson/zig"

    # Another session messages everyone in the lesson; it arrives on the next prompt.
    sent = await _run("msg", "lesson/zig", "use", "0.15", "syntax")
    assert sent.exit_code == 0, sent.output
    turn = await _run("hook", "prompt", stdin=json.dumps({**payload, "prompt": "^cfa2 go on"}))
    assert "use 0.15 syntax" in turn.output
    assert (
        await services.db.fetchval("SELECT home FROM agent_sessions WHERE id = $1", row["id"])
        == "lesson/zig"
    )

    # The agent hands the keyboard over; the end of its turn must not clear that.
    waiting = await _run(
        "agent", "status", "waiting", "Type the comptime fn in list.zig:30", cwd=lesson
    )
    assert waiting.exit_code == 0, waiting.output
    await _run("hook", "stop", stdin=json.dumps(payload))
    assert (
        await services.db.fetchval("SELECT status FROM agent_sessions WHERE id = $1", row["id"])
        == "waiting"
    )

    # The person replies: working again.
    await _run("hook", "prompt", stdin=json.dumps({**payload, "prompt": "done"}))
    assert (
        await services.db.fetchval("SELECT status FROM agent_sessions WHERE id = $1", row["id"])
        == "working"
    )

    await _run("hook", "session-end", stdin=json.dumps({**payload, "reason": "exit"}))
    assert (
        await services.db.fetchval("SELECT status FROM agent_sessions WHERE id = $1", row["id"])
        == "done"
    )


async def test_dispatch_claim_done_from_the_cli(connected) -> None:
    queued = await _run(
        "dispatch", "--home", "lesson/zig", "--to", "claude", "write the allocator test"
    )
    assert "for claude as scout (explicit)" in queued.output
    runner_dir = connected / "runner"
    runner_dir.mkdir()
    session_id = (
        await _run("agent", "start", "--harness", "firstmate", cwd=runner_dir)
    ).output.strip()
    claimed = await _run("claim", "--as", "claude", "--session", session_id)
    job = json.loads(claimed.output)
    assert job["home"] == "lesson/zig" and job["goal"] == "write the allocator test"
    holding = await _run("claim", "--as", "claude", "--session", session_id)
    assert "already holds job" in holding.output
    assert (await _run("done", job["id"], "--result", "PR #12")).exit_code == 0
    assert (await _run("claim", "--as", "claude", "--session", session_id)).output == ""
    listing = await _run("agents")
    assert "firstmate" in listing.output


async def test_hooks_never_fail_the_harness(home) -> None:
    # Not connected at all: the hook exits 0, prints nothing, logs the reason.
    result = await _run("hook", "prompt", stdin='{"session_id": "x"}')
    assert result.exit_code == 0 and result.output == ""
    assert "Not connected" in (client.STATE_DIR / "hook-errors.log").read_text()
    garbage = await _run("hook", "session-start", stdin="not json")
    assert garbage.exit_code == 0


def test_prompt_offline_has_the_rules_and_stays_small(home, tmp_path: Path) -> None:
    prompt.ensure_personal_files()
    (tmp_path / "AGENTS.md").write_text("# AGENTS.md\n\nRun the tests.\n" + "x" * 20000)
    text = prompt.build(cwd=str(tmp_path))
    assert text.startswith("# subzero")
    assert "Run the tests." in text and "Name the project when there is one" in text
    assert len(text) <= prompt.MAX_CHARS + 20
    assert "## AGENTS.md" in text
    assert "## AGENTS.md" not in prompt.build(cwd=str(tmp_path), agents_md=False)


async def test_the_short_id_from_the_prompt_works_everywhere(connected, services) -> None:
    folder = connected / "shared"
    folder.mkdir()
    full = (await _run("agent", "start", "--harness", "cli", cwd=folder)).output.strip()
    short = full[:8]
    waiting = await _run("agent", "status", "waiting", "type it", "--session", short)
    assert waiting.exit_code == 0, waiting.output
    row = await services.db.fetchrow("SELECT status FROM agent_sessions WHERE id = $1::uuid", full)
    assert row["status"] == "waiting"
    sent = await _run("msg", "me", "from the short id", "--session", short)
    assert sent.exit_code == 0, sent.output
    label = await services.db.fetchval("SELECT from_label FROM agent_messages")
    assert label != "me"
    await _run("dispatch", "--to", "claude", "scaffold it")
    claimed = await _run("claim", "--as", "claude", "--session", short)
    assert json.loads(claimed.output)["goal"].startswith("scaffold it")


async def test_hooks_install_covers_every_supported_harness(home, monkeypatch) -> None:
    """One command installs a session-start hook per harness, in each shape.

    The shapes differ per vendor (Claude-shaped groups, Cursor's flat list with
    a version, agy's named-hook map), so a single installer test proves each
    file is written where that harness reads it, foreign hooks survive, and a
    second install does not stack copies.
    """
    (home / "claude").mkdir()
    (home / "codex").mkdir()
    (home / "cursor").mkdir()
    (home / "grok").mkdir()
    (home / "gemini").mkdir()
    (home / "pi").mkdir()
    (home / "omp").mkdir()
    (home / "opencode").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.setenv("CURSOR_HOME", str(home / "cursor"))
    monkeypatch.setenv("GROK_HOME", str(home / "grok"))
    monkeypatch.setenv("AGY_CONFIG_DIR", str(home / "gemini"))
    monkeypatch.setenv("PI_CONFIG_DIR", str(home / "pi"))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(home / "omp"))
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(home / "opencode"))

    (home / "codex" / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "say hi"}]}]}}
        )
    )

    result = await _run("hooks", "install", "--target", "all")
    assert result.exit_code == 0, result.output

    codex = json.loads((home / "codex" / "hooks.json").read_text())
    commands = [h["command"] for g in codex["hooks"]["SessionStart"] for h in g["hooks"]]
    assert any("--harness codex" in c for c in commands), commands
    assert "say hi" in commands, "a foreign hook must survive"
    # Lifecycle beyond creation, so the board stops showing dead sessions.
    assert set(codex["hooks"]) == {"SessionStart", "Stop", "SessionEnd"}
    end = [h["command"] for g in codex["hooks"]["SessionEnd"] for h in g["hooks"]]
    assert any("hook session-end --harness codex" in c for c in end), end

    cursor = json.loads((home / "cursor" / "hooks.json").read_text())
    assert cursor["version"] == 1
    assert any("--harness cursor" in h["command"] for h in cursor["hooks"]["sessionStart"])

    agy = json.loads((home / "gemini" / "config" / "hooks.json").read_text())
    named = agy["hooks"]["subzero"]
    assert named["enabled"] is True
    assert any("--harness agy" in h["command"] for h in named["SessionStart"])
    # agy documents no SessionEnd event: installing one would be a guess.
    assert set(named) == {"SessionStart", "Stop", "enabled"}

    grok = json.loads((home / "grok" / "hooks" / "subzero.json").read_text())
    assert any("--harness grok" in h["command"] for h in grok["hooks"]["SessionStart"][0]["hooks"])

    # pi and omp have no command hooks, so an in-process adapter is written
    # instead: the placeholder is replaced with the harness name and it shells
    # out to the same `subzero hook session-start`.
    pi_adapter = (home / "pi" / "extensions" / "subzero-session.js").read_text()
    assert "PI_HARNESS" not in pi_adapter, "the harness name must be substituted"
    assert '"pi"' in pi_adapter
    assert '"session-start"' in pi_adapter
    assert (home / "omp" / "extensions" / "subzero-session.js").is_file()
    assert (home / "opencode" / "plugins" / "subzero-session.js").is_file()
    assert "session.created" in (home / "opencode" / "plugins" / "subzero-session.js").read_text()

    # Reinstall is idempotent.
    await _run("hooks", "install", "--target", "all")
    again = json.loads((home / "cursor" / "hooks.json").read_text())
    assert len(again["hooks"]["sessionStart"]) == 1

    removed = await _run("hooks", "uninstall", "--target", "all")
    assert removed.exit_code == 0, removed.output
    # Uninstall removes our handler and leaves an empty (or absent) hooks map.
    assert not json.loads((home / "cursor" / "hooks.json").read_text()).get("hooks")
    assert not (home / "opencode" / "plugins" / "subzero-session.js").exists()
    assert "say hi" in json.dumps(json.loads((home / "codex" / "hooks.json").read_text()))


async def test_a_codex_hook_registers_a_session_at_creation(connected, services, tmp_path) -> None:
    """The whole path: installer output -> harness fires -> a row exists.

    Nothing here asks a model to call a tool. `subzero hook session-start` is
    run exactly as the installed command line runs it, with the JSON payload
    Codex sends on stdin.
    """
    folder = tmp_path / "codex-project"
    folder.mkdir()
    payload = {
        "hook_event_name": "SessionStart",
        "session_id": "0198a2b3-codex-live",
        "cwd": str(folder),
        "model": "gpt-5-codex",
        "source": "startup",
    }
    started = await _run(
        "hook", "session-start", "--harness", "codex-cli", stdin=json.dumps(payload)
    )
    assert started.exit_code == 0
    assert "# subzero" in started.output

    agent = await services.db.fetchrow(
        "SELECT id, conversation_id FROM agent_sessions WHERE external_id = $1",
        "codex-cli:0198a2b3-codex-live",
    )
    assert agent["conversation_id"] is not None, "the hook created the memory row too"
    row = await services.db.fetchrow(
        "SELECT provider, harness, source, mode FROM conversations WHERE id = $1",
        agent["conversation_id"],
    )
    assert (row["provider"], row["harness"], row["source"]) == ("codex", "codex-cli", "hook")
