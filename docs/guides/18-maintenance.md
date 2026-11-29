# 18 - Keep it current without a model

Subzero captures a session in two ways. A chat app captures it when you talk to
it (the connector calls a tool). A coding harness captures it with a hook or a
watcher, neither of which needs a model to cooperate. This guide is about the
second kind, and the background job that keeps it running.

You do not need this to use Subzero. You need it if you want every coding session
on a machine to show up in your memory whether or not the model in it remembered
to save anything.

## What it does

`subzero maintain` runs one pass:

1. **Drains** the harness histories. It reads what each harness already wrote to
   disk (Claude Code's `~/.claude/projects`, Codex's `~/.codex/sessions`, and so
   on) and registers any session Subzero does not have yet, with its transcript.
2. **Reconciles** ids. A session first seen before its real id was known carries a
   placeholder; when the real id turns up, the row adopts it. It never merges two
   rows and never overwrites a real id, and it reports an ambiguous one instead of
   guessing.
3. **Counts coverage** per app into `maintenance_runs`, so you can see the trend.

Each step is best-effort: if one fails, the pass logs it and carries on. A pass
never deletes your data and never runs a migration; the only rows it trims are its
own old run records.

## Try it once

```bash
subzero history list              # what this machine's harnesses have written
subzero maintain --dry-run        # what a pass would register; sends nothing
subzero maintain                  # one real pass
```

`history list` and `--dry-run` need no server. A real pass uses the device token
in `~/.config/subzero/client.json`, so run `subzero connect` first (guide 15).

## Run it on a schedule

The pass is designed to be supervised, not left running. One pass per timer tick;
the supervisor owns the schedule, so a crash is restarted and a quiet exit is just
a clean stop.

**macOS (launchd):**

```bash
deploy/install-maintenance.sh
```

That writes `~/Library/LaunchAgents/com.subzero.maintenance.plist` and starts it,
one pass every 15 minutes (`MAINTENANCE_INTERVAL` to change). Watch it with
`tail -f ~/Library/Logs/subzero/maintenance.out.log`; stop it with
`launchctl bootout gui/$(id -u)/com.subzero.maintenance`.

**Linux (systemd):**

```bash
mkdir -p ~/.config/systemd/user
cp deploy/maintenance.service deploy/maintenance.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now maintenance.timer
```

`OnCalendar=*:0/15` with `Persistent=true`, so a tick missed while the machine
slept runs on the next wake.

## The quiet period

Sometimes you want a watcher that runs for a while and then stops on its own,
rather than every 15 minutes forever - a long task where you want capture running
until things settle. `--loop` does that:

```bash
subzero maintain --loop --interval 900 --quiet-hours 72
```

It passes every 15 minutes and watches how long it has been since the last
meaningful change anywhere (a new session, a conversation touched, a queue item).
Once that exceeds `--quiet-hours`, it writes a final report, records it as a
`final` row in `maintenance_runs`, and exits cleanly. The next `subzero maintain`
(or the launchd timer) brings it back.

A final report looks like this:

```json
{
  "window_days": 7,
  "passes": 41,
  "registered": 187,
  "created": 12,
  "messages_added": 1430,
  "reconciled": 3,
  "first_pass": "2026-11-22T08:00:11+00:00",
  "last_pass": "2026-11-29T06:15:02+00:00",
  "coverage": {
    "claude":   {"sources": {"ingest": 41, "hook": 12}, "total": 53, "live": 2},
    "codex":    {"sources": {"hook": 9}, "total": 9, "live": 1},
    "omp":      {"sources": {"watch": 31}, "total": 31, "live": 0},
    "chatgpt":  {"sources": {"ingest": 88}, "total": 88, "live": 1}
  },
  "queues": {"vault_pending": 0, "reclassification": 0, "dispatch": 0, "review": 4},
  "worker": {"last_event_age_seconds": 412, "last_worker": "magro-mbp"}
}
```

`coverage` is the per-app count the [coverage matrix](../diagnostics/COVERAGE-MATRIX.md)
is read from; `queues` and `worker` are the same numbers `/status` reports.

## Per-harness hooks

The watcher needs nothing installed - it reads files the harness already wrote. A
hook is the other half: it registers the moment a session starts, before the first
turn. Install them with:

```bash
subzero hooks install --target all     # or one: --target codex,grok
```

Guide 15 has the per-harness table (which file, which events, and the trust step
Codex/grok/agy need). pi, omp and OpenCode have no command hooks, so the installer
writes an in-process adapter that shells out to the same `subzero hook`.

## Troubleshooting

| You see | What to do |
| --- | --- |
| `history list` finds nothing | The harness keeps its files somewhere else. Point the reader at them: `SUBZERO_HISTORY_<HARNESS>=<path> subzero history list --harness <harness>`. |
| A pass reports `Could not reach …` | The server is down or the address changed. The watcher records the error and tries again next pass; nothing is lost. Re-run `subzero connect` if the address moved. |
| A session shows with no transcript | agy and OpenCode register without turns by design (their turns are in a SQLite table the reader does not parse yet). The row is there; the transcript is future work. |
| Coverage for an app is zero | That harness is not installed on this machine, or its hooks/watcher were never set up here. Coverage is per machine. |
