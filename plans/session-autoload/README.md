# Session auto-load: get all five providers into the database

Goal: every session from ChatGPT, Claude, Gemini, Grok and Muse reaches the Supabase
database automatically, without a person clicking Import or keeping a tab open.

The database is not the problem and stays where it is. Every root cause found is
upstream of it: the browser and the models never send the data, or send it without
the fields the server needs to confirm it.

## Status

Branch `session-autoload`, six commits. `ruff check src tests`, `ruff format
--check`, `mypy src`, `pytest` (797 passed) and `cd extension && npm test`
(45 passed) are all clean.

| # | Workstream | State |
| --- | --- | --- |
| 1 | Verify Gemini and Grok DOM capture still works | **blocked, needs a person** |
| 2 | WS-E observability: stop the log clobbering `provider` | done, `7b9334b` |
| 3 | WS-F stop the wasted re-sends | done, `5d41af5` |
| 4 | WS-C honest `updated_at`, presence-based skipping | done, in `f1e494d` |
| 5 | WS-B automatic history for Gemini, Grok and Muse | done, `f1e494d`, gated on #1 |
| 6 | WS-A per-app instructions, Muse connector correction | done, `593c34e` |
| 7 | WS-D Muse main-chat identity, WS-G tests and docs | done, `ef92839` |

Also fixed, unrelated to this work: `test_integration_schema_bounds` was failing
on `main` because commit `64d265c` added the task tools without a minimal call
in `REQUIRED`. Fixed in `fc41d60`.

## What was deliberately not done

**No `provider_updated_at` backfill.** The original plan proposed a migration
writing it from the newest message timestamp. That would put a false value in a
column meaning "the provider's own last update", because extension captures
whose messages carry no timestamp store ingest time instead. The waste is fixed
without it: raising the `sync_state` ceiling lets a full backfill see everything
the server already has, so nothing is resent. No production data was written.

**The automatic walk is off by default.** It reads the page, so if a provider
has redesigned its site it would open tabs and save nothing. It is switched on
in the popup. The manual **Import** button now walks all three providers, which
is the part that works regardless of #1.

## What is blocked and why

**#1 is the gate for #5.** Gemini and Grok have had no new conversations since
2026-11-30 and the extension code has not changed since 2026-11-23. Either no tab of
either has been open since then, or the DOM selectors have rotted. The new history
walk reuses the same extraction code, so if the selectors are dead the walk cannot
work either.

To check: open one Gemini tab and one Grok tab, send a message in each, then look at
the popup's delivery status for that provider. A delivery means the selectors are
alive. Nothing means they have rotted and that becomes a separate fix, first.

## Workstream detail

### 2. WS-E observability

`ContextFilter.filter` set `record.provider` from the ambient context variable
unconditionally, which discarded the `provider` that `ingest.py` passes through
`extra`. Every ingest line therefore read `provider: "-"`, so no per-provider
problem could be diagnosed from the logs. Fixed by only falling back to the context
variable when the record does not already carry one.

### 3. WS-F wasted re-sends

74% of recent ingest calls inserted zero messages. Cause: `sync_state` caps at
`SYNC_STATE_MAX = 2000`, and a full backfill asked for the default, so any
conversation ranked below the cap by `provider_updated_at` looked unknown to the
extension and was refetched and resent.

No data was written and no timestamp was invented. The cap is raised and a full
backfill now asks for an explicit large `recent`, while the two-minute sync keeps
its small `recent`.

### 4. WS-C honest `updated_at`

`gemini.js`, `grok.js` and `muse.js` send no usable `updated_at`, so
`provider_updated_at` stays NULL for those three and `sync_state` can never confirm
them. Fabricating a timestamp would be a lie in a column that means "the provider's
own last update".

So: `provider_updated_at` stays NULL when it is genuinely unknown, and the new
history walk decides what to skip by **presence** in `sync_state` rather than by
comparing timestamps. Presence is enough for a backfill, and the open-tab
auto-capture still picks up changes to the conversation on screen.

### 5. WS-B automatic history for Gemini, Grok and Muse

These three have no `listPage`/`fetchConversation`, and `HISTORY_PROVIDERS` is
hardcoded to `claude` and `chatgpt`, so `content.js` skipped sync entirely and
captured only the open tab. Anything from a closed tab was lost for good.

New: a background-tab DOM walk. The service worker owns the tab management that used
to live only in the popup, because the popup closes when you click away. It always
uses a dedicated inactive tab, never the one you are reading. It enumerates the
sidebar, diffs against what the server already has, navigates to each missing
conversation, captures it, and closes the tab.

Muse needs its own enumeration: `muse.js` `listConversations` returns `[]`, so the
walk reads the chat switcher instead.

An internal-API route (`listPage`/`fetchConversation`, mirroring `chatgpt.js` and
`claude.js`) would be simpler if the endpoints hold, but both modules rejected it on
purpose as too fragile. That is a spike worth doing before relying on this one.

### 6. WS-A per-app instructions

`session_update` has never been called: 0 calls in `mcp_tool_calls` against 2 for
`session_open` and 11 for `session_checkpoint`. That is why 20 `live:` sessions hold
4 messages and 183 `synthetic:` conversations hold none.

`instructions/shared.md` said to paste the same three lines into every app, and those
three lines mention only `context_bootstrap`. That is no longer right:

- ChatGPT Plus allows 5,000 characters of custom instructions, so it can carry the
  full session workflow.
- Claude asks before the first use of each write tool, so a frequent `session_update`
  is workable.
- Gemini asks before **every** write, so a frequent `session_update` means a prompt
  every few turns. Gemini gets checkpoint-and-close only, and its transcript comes
  from the extension.
- Grok is DOM-only in the extension, so it also gets checkpoint-and-close only.
- Muse has no documented connector at all, so it is extension-only.

### 7. WS-D and WS-G

`MAIN_CHAT_ID = 'main'` in `muse.js` puts the whole Muse main chat in one row. That
is correct, because the main chat is one continuous thread, and it is now documented
so the 114-message row does not read as a bug.

## Open decisions

See `decisions.md`.
