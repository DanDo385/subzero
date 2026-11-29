# Session capture coverage matrix

Generated 2026-11-29 for the connectivity-fallback work. Every row says how a
session from that app reaches a `conversations` row, whether the transcript is
captured, and which test proves it. "Registered at creation" means a row exists
when the session starts, without a model choosing to call a tool.

The hard constraint, restated because it shapes every row: **MCP is not a
transcript tap.** The server only learns about a chat when a client calls a tool.
So capture-at-creation has to come from somewhere other than the model - a
lifecycle hook, a watcher over the app's own files, or the extension reading the
URL. Where none of those exist (native mobile apps), it cannot be done at
creation, and the row says so.

## Legend

- **Creation route:** `bootstrap` = `context_bootstrap` registers on first call;
  `hook` = harness session-start hook; `watch` = history watcher; `ingest` =
  browser extension on URL appearance; `import` = export importer.
- **Transcript:** `yes` = turns are stored; `registration only` = the row exists
  but turns are not extracted (yet).
- **Tested by:** the file that exercises it end to end.

## Chat apps (browser / connector, OAuth MCP)

| App | Registered at creation | Transcript | Creation route | Tested by | Notes |
| --- | --- | --- | --- | --- | --- |
| ChatGPT | yes | yes | `bootstrap` (model) + `ingest` (extension on URL) | `tests/e2e/test_session_registration.py`, `tests/e2e/test_capture.py` | Extension captures the open chat; bootstrap registers even if it is abandoned. |
| Claude | yes | yes | `bootstrap` + `ingest` | same | Same two routes as ChatGPT. |
| Gemini | yes | yes | `bootstrap` + `ingest` | same | DOM capture; no history-list API, so the open chat only. |
| Grok | yes | yes | `bootstrap` + `ingest` | same | |
| Muse | yes | yes | `bootstrap` + `ingest` + `watch` | `tests/unit/test_history_watchers.py` (muse) | Muse has no usable hook surface (its own docs); the watcher reads `session-index.db`, which already carries lineage. |

For every chat app the **reliable** creation signal is `context_bootstrap`, not
`session_open`: in the 2026-11-28 production log `session_open` was called once
against 131 bootstraps. So bootstrap registers the session when the caller can
write sessions, and says so when it cannot (a read-only client is told it
recorded nothing, rather than being silently counted as covered).

## CLI harnesses

| Harness | Registered at creation | Transcript | Creation route | Tested by | Notes |
| --- | --- | --- | --- | --- | --- |
| Claude Code (`claude`) | yes | yes | `hook` (SessionStart) + `watch` | `tests/test_integration_hooks.py`, `tests/e2e/test_history_sync.py` | Installer writes `~/.claude/settings.json`; watcher reads `~/.claude/projects`. Maps to provider `claude`, harness `claude-code`. |
| Codex CLI (`codex`) | yes | yes | `hook` + `watch` | same | Installer writes `$CODEX_HOME/hooks.json`; the harness must approve the handler once (per-handler `trusted_hash`). Maps to provider `codex`, harness `codex-cli`. |
| Cursor (`cursor`) | yes | yes | `hook` (sessionStart) + `watch` | `tests/test_integration_hooks.py`, `tests/unit/test_history_watchers.py` | Flat handler shape, `version:1`. No session id inside transcript rows: the id is the path. |
| grok CLI (`grok`) | yes | yes | `hook` + `watch` | same | Claude-shaped hooks under `$GROK_HOME/hooks/`; needs a folder-trust decision. |
| Antigravity (`agy`) | yes | registration only | `hook` (SessionStart) | `tests/test_integration_hooks.py` | Named-hook map, `enabled` flag; **no SessionEnd event** so only start/stop. Transcripts are a SQLite `.db` per conversation; a turn extractor is future work. |
| pi | yes | yes | `watch` (+ extension adapter) | `tests/unit/test_history_watchers.py` | **No command hooks exist.** pi's only lifecycle surface is in-process extensions; the installer writes one that shells out to `subzero hook`. Watcher reads `<slug>/<ts>_<id>.jsonl`. |
| omp | yes | yes | `watch` (+ extension adapter) | same | No command hooks; extension adapter + watcher. omp nests subagents in a dir named after the parent, and a `parentSession` header covers forks - the best lineage of the CLI group (69 of 155 real sessions carry it). |
| OpenCode | yes | registration only | `watch` (+ plugin) | `tests/unit/test_history_watchers.py` | JS plugin (`session.created`); watcher reads `opencode.db` (`session.parent_id`). Transcripts are a separate `message` table - registration only for now. |
| firstmate | yes | n/a | `hook` (it drives other harnesses' hooks) | `tests/e2e/test_session_registration.py` (link) | firstmate is a distro, not a harness: it registers by driving Claude/Codex/Cursor/grok hooks. Its agent session links to the conversation via `agent_sessions.conversation_id`. |

A harness hook posts to `/api/v1/agents/start` (existing) which now also creates
the conversation row, and/or to `/api/v1/sessions/register` (new). Both use the
machine's device token; both are idempotent on the harness's own session id, so a
resume revives the row instead of duplicating it.

## Mobile

| Surface | Registered at creation | Transcript | Route | Notes |
| --- | --- | --- | --- | --- |
| ChatGPT/Claude/Gemini/Grok iOS/Android | no | on export | `import` (`subzero import <provider> <export.zip>`) | A native mobile app cannot run a hook or a watcher, and the connector cannot see a session until the user sends a prompt that reaches a tool. The best available route is the periodic export import (guide 09) plus whatever the web connector captures if the same account is open in a browser. **This is a platform limit, not a gap in Subzero.** |
| Subzero phone (via tailnet) | partial | on tool call | `bootstrap` | If the phone connects through the connector, its first `context_bootstrap` registers like any chat app. |

## What is honestly not covered

- **Mobile at creation.** Documented above; no route exists.
- **agy and OpenCode transcripts.** Registration works; turn extraction does not,
  because both store turns in SQLite tables the readers do not yet parse. The row
  exists, `message_count` is reported, and a turn pass is future work.
- **A harness that is neither hooked nor watched on a machine that runs neither.**
  Coverage is per machine: `subzero hooks install` and the maintenance watcher have
  to be present. The coverage counts in `/status` and `maintenance_runs` make the
  gap visible per app rather than assumed away.

## How to reproduce the counts

```bash
subzero history list                 # what this machine's histories hold, no network
subzero history scan --dry-run       # what a pass would register
curl -s .../status | jq .coverage    # per-app counts in the database
```

The numbers in the harness rows above came from running the readers against the
real session stores on `mbp` on 2026-11-29 (claude 25, codex 43, grok 94, pi 74,
omp 155, cursor 20, opencode 83, muse 12), not from a guess.
