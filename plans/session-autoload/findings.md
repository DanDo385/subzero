# Findings

Every number here was read from production or from the MBP server log on 2026-12-06
and 2026-12-07. Re-running the queries is the way to confirm any of it.

## The database is not losing anything

Last three hours of ingest traffic:

| Measure | Value |
| --- | --- |
| Ingest requests | 271 |
| HTTP 200 | 271 (100%) |
| Latency p50 / p99 / max | 1,418 ms / 2,387 ms / 4,035 ms |
| Extension client timeout | 15,000 ms |
| DB share of latency, p50 | 1,059 ms of 1,418 ms |

Nothing failed and there was roughly 4x headroom against the timeout. The DB share
is about 75% of latency, so a local database would make ingest 3-4x faster, but
nothing is broken by distance.

## Conversations by provider, all time

| Provider | Conversations | Last created | Row last touched |
| --- | --- | --- | --- |
| chatgpt | 4,917 | 2026-12-06 | 2026-12-06 |
| grok | 593 | 2026-11-30 | 2026-11-30 |
| claude | 337 | 2026-12-06 | 2026-12-06 |
| gemini | 174 | 2026-11-30 | 2026-11-30 |
| codex | 23 | 2026-11-29 | 2026-11-29 |
| muse | 5 | 2026-11-29 | 2026-12-06 |

ChatGPT and Claude flow. Gemini and Grok stopped on 2026-11-30. The extension code
last changed on 2026-11-23, so the stop is not a code regression.

## Live MCP sessions hold almost no transcript

`mcp_tool_calls` covers 2026-12-04 01:18 to 2026-12-06 21:02, 77 rows:

| Tool | Calls |
| --- | --- |
| `context_search` | 34 |
| `context_bootstrap` | 17 |
| `session_checkpoint` | 11 |
| `session_open` | 2 |
| `session_recent` | 1 |
| **`session_update`** | **0** |

Conversation rows created by the MCP path:

| Kind | Conversations | Messages | Empty |
| --- | --- | --- | --- |
| `live:` from `session_open` | 20 | 4 | 16 |
| `synthetic:` from `session_checkpoint` with no id | 183 | 0 | 183 |

`session_update` is the only tool that appends raw transcript. It has never been
called. `append_session_messages` itself is sound, so this is an adoption failure,
not a bug in the write path.

## `provider_updated_at` is NULL for most rows

| Provider | Rows | NULL `provider_updated_at` |
| --- | --- | --- |
| chatgpt | 4,917 | 2,683 |
| claude | 337 | 282 |
| grok | 593 | 593 |
| gemini | 174 | 174 |
| codex | 23 | 23 |
| muse | 5 | 5 |

For ChatGPT, 2,461 of the NULLs come from the 2026-10-02 bulk import. For Claude,
10 come from `claude-code:` local-harness rows and 5 from `live:` bridge rows.

Cause for the three DOM providers: `gemini.js` and `grok.js` hardcode
`updated_at: null` in both extraction paths and `muse.js` omits the field, so
`ingest.py`'s `greatest(provider_updated_at, $2)` never leaves NULL.

## Wasted re-sends

Last three hours: 219 ingest calls, 208 distinct conversations, 205 "updated" and
14 "created". 162 of 219 (74%) inserted zero messages.

Cause: `sync_state` caps at `SYNC_STATE_MAX = 2000` and a full backfill took the
default, so anything ranked below the cap by `provider_updated_at` looked unknown
and was refetched and resent.

## Other defects found

- `ContextFilter.filter` in `logging_setup.py` overwrote `record.provider` with the
  ambient context variable, discarding the `provider` passed through `extra` by
  `ingest.py`. Every ingest log line read `provider: "-"`.
- `listConversations` exists in all five provider modules and is called only by
  tests.
- `conversations.py` mints `synthetic:sha256(provider:title:YYYY-MM-DD)` when a
  checkpoint carries no conversation id. That is date-scoped, so the same chat
  fragments into a new empty row each day.
- `connector.md` claimed the Vercel fallback ran older code "until PR #36 lands on
  `main`". PR #36 merged on 2026-11-23 and `main` is at `a1efd86`, so that note is
  stale, as is the same claim in the subzero skill's known-gaps section.
- `instructions/shared.md` lists a Muse instruction field, but there is no
  `instructions/muse.md`, no Muse row in the connector table, and no mention of Muse
  in guide 06. The only Muse reference in the repo is `migrations/0012`, which says
  the browser extension captures Muse.
