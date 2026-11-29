"""Per-harness session-start hooks: registration without a model.

MCP cannot see a session until a client calls a tool, so for the harnesses that
have a lifecycle hook the registration has to come from the hook instead. This
module installs `subzero hook session-start --harness <name>` into each harness's
own config file and shape, verified against the versions on this machine:

  claude     ~/.claude/settings.json           Claude-shaped groups   (existing)
  codex      $CODEX_HOME/hooks.json            Claude-shaped groups   + trust gate
  cursor     ~/.cursor/hooks.json              flat handlers, camelCase events, version: 1
  grok       $GROK_HOME/hooks/subzero.json     Claude-shaped groups   + folder trust
  agy        ~/.gemini/config/hooks.json       named hook, flat handlers, enabled flag
  opencode   ~/.config/opencode/plugins/*.js   a JS plugin (no command hooks exist)
  pi / omp   ~/.pi/agent/extensions/*.js       an in-process extension (no hooks either)

Two rules the harnesses force on us, both from local evidence:

* The harness name must be ours to set. No payload carries it (only Cursor ships
  `cursor_version`), so it travels as `SUBZERO_HARNESS` in the command.
* A hook must never fail the harness (AGENTS.md). Codex verifies each handler
  against a `trusted_hash` in config.toml and grok trusts folders: installing a
  hook there registers the command, and the person approves it once in the
  harness (`/hooks`). `subzero hooks install` therefore prints what to approve.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

#: `subzero hook` events, in each harness's own spelling. SessionStart is the
#: one coverage at creation needs; stop/end keep the board accurate where the
#: harness documents them (agy documents no session-end event).
SESSION_START_TIMEOUT = 15
END_TIMEOUT = 5

#: Harness -> (config path builder, event name, shape). `groups` is Claude's
#: `{event: [{hooks: [{type, command, timeout}]}]}`; `flat` is a bare handler
#: list; `named` is Antigravity's named-hook map.
HARNESS_HOOKS: dict[str, dict[str, Any]] = {
    "codex": {
        "events": ["SessionStart", "Stop", "SessionEnd"],
        "env": "CODEX_HOME",
        "default": "~/.codex",
        "file": "hooks.json",
        "shape": "groups",
        "trust": "Run `/hooks` in Codex once and approve the subzero entry: Codex "
        "refuses an untrusted handler (config.toml [hooks.state] trusted_hash).",
    },
    "grok": {
        "events": ["SessionStart", "Stop", "SessionEnd"],
        "env": "GROK_HOME",
        "default": "~/.grok",
        "file": "hooks/subzero.json",
        "shape": "groups",
        "trust": "Trust the folder once in grok (`trusted_folders.toml`); an "
        "untrusted folder's hooks do not run.",
    },
    "cursor": {
        "events": ["sessionStart", "stop", "sessionEnd"],
        "env": "CURSOR_HOME",
        "default": "~/.cursor",
        "file": "hooks.json",
        "event": "sessionStart",
        "shape": "flat",
        "version": 1,
        "trust": "",
    },
    "agy": {
        "events": ["SessionStart", "Stop"],
        "env": "AGY_CONFIG_DIR",
        "default": "~/.gemini",
        "file": "config/hooks.json",
        "shape": "named",
        "hook_name": "subzero",
        "trust": "Approve the hook in agy's hooks review; untrusted workspaces "
        "do not run hooks.",
    },
}

#: Extensions for the harnesses whose only lifecycle surface is in-process code.
#: They shell out to the same `subzero hook session-start`, so the server sees
#: one registration path whatever the harness calls its hook system.
EXTENSION_TARGETS = {
    "pi": {
        "env": "PI_CONFIG_DIR",
        "default": "~/.pi/agent",
        "file": "extensions/subzero-session.js",
        "note": "pi has no command hooks; this extension fires on session_start.",
    },
    "omp": {
        "env": "PI_CODING_AGENT_DIR",
        "default": "~/.omp/agent",
        "file": "extensions/subzero-session.js",
        "note": "omp has no command hooks; its extension API mirrors pi's.",
    },
    "opencode": {
        "env": "OPENCODE_CONFIG_DIR",
        "default": "~/.config/opencode",
        "file": "plugins/subzero-session.js",
        "note": "OpenCode takes a JS plugin; the event bus reports session.created.",
    },
}

PI_EXTENSION = """/**
 * subzero: register every pi session when it starts.
 * Installed by `subzero hooks install --target pi`. Harmless if subzero is
 * unconfigured: the shell-out fails and the session continues untouched.
 */
const run = (event, ctx) => {
  try {
    const { spawnSync } = require("node:child_process");
    const session = ctx?.sessionManager?.getSessionId?.() || "";
    const payload = JSON.stringify({
      hook_event_name: "SessionStart",
      session_id: session,
      cwd: process.cwd(),
      source: ctx?.reason || "startup",
    });
    spawnSync("subzero", ["hook", event, "--harness", "PI_HARNESS"], {
      input: payload,
      timeout: 15000,
      env: { ...process.env, SUBZERO_HARNESS: "PI_HARNESS" },
    });
  } catch {
    /* a hook must never break the harness */
  }
};

export default function (pi) {
  pi.on("session_start", (ctx) => run("session-start", ctx));
}
"""

OPENCODE_PLUGIN = """/**
 * subzero: register every OpenCode session when it is created.
 * Installed by `subzero hooks install --target opencode`.
 */
import { spawn } from "node:child_process"

const HARNESS = "opencode"

const post = (sessionID, cwd) => {
  try {
    const child = spawn("subzero", ["hook", "session-start", "--harness", HARNESS], {
      env: { ...process.env, SUBZERO_HARNESS: HARNESS },
      stdio: ["pipe", "ignore", "ignore"],
    })
    child.on("error", () => {})
    child.write(JSON.stringify({ hook_event_name: "SessionStart", session_id: sessionID, cwd }))
    child.end()
  } catch {
    /* a plugin must never break the harness */
  }
}

export const SubzeroSession = async ({ directory }) => ({
  event: async ({ event }) => {
    if (event?.type !== "session.created" && event?.type !== "session.updated") return
    const id = event?.properties?.info?.id
    if (id) post(id, directory || process.cwd())
  },
})
"""


def _home(value: str) -> Path:
    return Path(value).expanduser()


def config_dir(harness: str) -> Path:
    """Where a harness keeps its config, honouring its own override env var."""
    spec = {**HARNESS_HOOKS, **EXTENSION_TARGETS}[harness]
    override = os.environ.get(spec["env"], "").strip()
    return _home(override or spec["default"])


#: Harness event -> (subzero hook argument, timeout seconds).
EVENT_COMMANDS = {
    "SessionStart": ("session-start", SESSION_START_TIMEOUT),
    "sessionStart": ("session-start", SESSION_START_TIMEOUT),
    "Stop": ("stop", END_TIMEOUT),
    "stop": ("stop", END_TIMEOUT),
    "SessionEnd": ("session-end", END_TIMEOUT),
    "sessionEnd": ("session-end", END_TIMEOUT),
    "UserPromptSubmit": ("prompt", END_TIMEOUT),
}


def _command(executable: str, harness: str, event: str) -> str:
    name, _ = EVENT_COMMANDS[event]
    return (
        f"{shlex.quote(executable)} hook {name} --harness {shlex.quote(harness)} "
        "# subzero-hook"
    )


def _handler(executable: str, harness: str, event: str) -> dict[str, Any]:
    _, timeout = EVENT_COMMANDS[event]
    return {"type": "command", "command": _command(executable, harness, event), "timeout": timeout}


def _ours(entry: Any) -> bool:
    text = json.dumps(entry)
    return "subzero hook" in text or "# subzero-hook" in text


def merge_hook(settings: dict[str, Any], harness: str, executable: str) -> dict[str, Any]:
    """Add our session-start hook, leaving every foreign hook in place.

    Idempotent: reinstalling replaces our entry rather than stacking copies.
    """
    spec = HARNESS_HOOKS[harness]
    hooks = settings.setdefault("hooks", {})
    if "version" in spec:
        settings.setdefault("version", spec["version"])
    for event in spec["events"]:
        handler = _handler(executable, harness, event)
        if spec["shape"] == "flat":
            # Cursor: a bare list of handler objects.
            kept = [h for h in hooks.get(event, []) if isinstance(h, dict) and not _ours(h)]
            hooks[event] = [*kept, handler]
        elif spec["shape"] == "named":
            # Antigravity: a map of named hooks, each carrying event keys
            # directly plus an `enabled` flag.
            name = str(spec["hook_name"])
            named = hooks.get(name) if isinstance(hooks.get(name), dict) else {}
            handlers = [h for h in named.get(event, []) if isinstance(h, dict) and not _ours(h)]
            named[event] = [*handlers, handler]
            named["enabled"] = True
            hooks[name] = named
        else:
            # Codex / grok (and Claude): event -> matcher groups -> handlers.
            kept = [g for g in hooks.get(event, []) if isinstance(g, dict) and not _ours(g)]
            kept.append({"hooks": [handler]})
            hooks[event] = kept
    return settings


def strip_hooks(settings: dict[str, Any], harness: str) -> dict[str, Any]:
    """Remove only our entries; a harness config we did not create is untouched."""
    spec = HARNESS_HOOKS[harness]
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return settings
    for event in spec["events"]:
        if spec["shape"] == "flat":
            kept = [h for h in hooks.get(event, []) if not _ours(h)]
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
        elif spec["shape"] == "named":
            name = str(spec["hook_name"])
            named = hooks.get(name)
            if not isinstance(named, dict):
                continue
            named[event] = [h for h in named.get(event, []) if not _ours(h)]
            if not any(named.get(k) for k in named if k != "enabled"):
                hooks.pop(name, None)
        else:
            kept = [g for g in hooks.get(event, []) if not _ours(g)]
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
    if not hooks:
        settings.pop("hooks", None)
    return settings


def hook_file(harness: str) -> Path:
    return config_dir(harness) / str(HARNESS_HOOKS[harness]["file"])


def install_hook(harness: str, executable: str | None = None) -> Path:
    """Write the session-start hook and return the file it landed in."""
    executable = executable or shutil.which("subzero") or sys.executable
    path = hook_file(harness)
    settings: dict[str, Any] = {}
    if path.is_file():
        raw = path.read_text() or "{}"
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{path} is not valid JSON; nothing was changed. ({exc})") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"{path} must hold a JSON object; nothing was changed.")
        backup = path.with_name(f"{path.name}.before-subzero")
        if not backup.exists():
            backup.write_text(raw)
        settings = parsed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merge_hook(settings, harness, executable), indent=2) + "\n")
    return path


def uninstall_hook(harness: str) -> Path:
    path = hook_file(harness)
    if not path.is_file():
        return path
    settings = json.loads(path.read_text() or "{}")
    path.write_text(json.dumps(strip_hooks(settings, harness), indent=2) + "\n")
    return path


def install_extension(harness: str) -> Path:
    """Drop the in-process adapter for a harness that has no command hooks."""
    spec = EXTENSION_TARGETS[harness]
    path = config_dir(harness) / str(spec["file"])
    path.parent.mkdir(parents=True, exist_ok=True)
    body = OPENCODE_PLUGIN if harness == "opencode" else PI_EXTENSION.replace("PI_HARNESS", harness)
    if path.exists() and body in path.read_text():
        return path
    path.write_text(body)
    return path


def extension_path(harness: str) -> Path:
    spec = EXTENSION_TARGETS[harness]
    return config_dir(harness) / str(spec["file"])

