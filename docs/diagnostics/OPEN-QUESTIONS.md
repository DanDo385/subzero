# Open questions for Dan

Each has a suggested answer and the trade-off. None of these block the work that
is already committed; they are the decisions that need an owner.

## O-1. Which architecture is canonical: MBP Postgres, or Supabase?

**The conflict.** Retrieved memory says "MBP Postgres is the sole canonical
writer; Vercel queues writes while the MBP is unreachable and drains when it
returns." What is actually deployed (verified 2026-11-28): both the MBP server and
Vercel point `SUBZERO_DATABASE_URL` at the **same Supabase** pooler
(`deploy/mbp.env.op`, `deploy/production.env.op` both resolve the same `op://` ref);
the local `.data/pg` Postgres is a stale backup (socket-only, last migration ledger
behind). There is no write queue, outbox, or drain anywhere in `src/`.

**Suggested answer:** Supabase is canonical and has been since 2026-11-14; retire
the "MBP Postgres canonical + Vercel queues" wording from project memory. The
two-fronts-over-one-DB design is simpler and already matches the owner decision
that "Vercel is the fallback reader" - it reads the same authoritative store, so
its reads are current, not stale.

**Trade-off:** Supabase is now a single point of failure for writes (the MBP being
asleep no longer matters, but Supabase being down does). If Dan wants true
write-durability across a Supabase outage, that is a *new* feature (a client-side
or server-side outbox), not the MBP-writer model. The browser extension already has
a client-side queue for exactly this; MCP writes do not.

## O-2. Grant `cli:run` to which client, and on which front?

**The situation.** `run_cli_on_mbp`/`cli_job_on_mbp` are hidden for every caller
because the deployed policy is `{"*":["*"]}` and `"*"` excludes the exec scopes by
design. The code fix (honest hiding + honest instructions) is committed; making the
tools actually appear needs a policy change: name `cli:run` for a specific
`client_id` or `app` key in `SUBZERO_CLIENT_SCOPE_POLICY` on the **MBP** env (not
Vercel - the tool refuses there by host gate, and now hides itself).

**Suggested answer:** Grant `cli:run` to one named client on the MBP - the Claude
or Codex connector Dan drives from the iMac - via a `client_id` key, never `"*"`.
Then restart the MBP server and re-add the connector so it refreshes its tool list.
This is a remote-execution grant, so it should be deliberate and narrow.

**Trade-off:** `cli:run` lets that client run one arbitrary shell command per call
on the MBP as Dan's user, inside `SUBZERO_EXEC_ROOTS`, no sudo. Narrowing to one
`client_id` limits blast radius to that connector. Leaving it ungranted means the
tools stay advertised-to-nobody and Dan uses `subzero agent run` / dispatch instead
(a queue, not a synchronous result).

**This is the gate I stopped at:** changing `deploy/mbp.env.op`, the 1Password item,
or restarting the production server are production mutations. I did not touch them.

## O-3. Synthetic-id reconciliation: automatic or reviewed?

**The situation.** 152 conversations carry a `synthetic:` id (day-granular hash of
provider+title), which can merge two unrelated same-day same-title chats and split
one chat across two days. My reconcile step is deliberately conservative: it only
adopts a real id already recorded in the row's metadata, never merges rows, and
surfaces a conflict rather than resolving it. That means most of the 152 are NOT
auto-fixed - they have no recorded real id to adopt.

**Suggested answer:** Keep reconcile conservative. Backfilling the 152 needs a
human-in-the-loop pass (the `subzero reconcile` idea already sketched in
docs/ddia-audit.md as deliberately-not-done), not an unattended merge. The new
`registered_by` + `auto:` attach path stops *new* synthetic ids from forming for
any caller with a verified identity.

**Trade-off:** Conservative reconcile leaves historical synthetic ids in place, so
coverage counts will show them indefinitely. An aggressive merge risks corrupting
real history. Given this is personal canonical memory, the safe default is right.

## O-4. Do agy and OpenCode need turn capture, or is registration enough?

**The situation.** Both register at creation (hook for agy, watcher for OpenCode)
but the watchers extract no turns: agy's transcript is a per-conversation SQLite
`.db`, OpenCode's is a `message` table - neither is parsed yet. The row exists with
`message_count` reported, but `messages` is empty.

**Suggested answer:** Registration is enough for coverage counting; add a turn pass
only if Dan actually searches these transcripts. Both are SQLite with stable-ish
schemas, so a follow-up reader is a bounded task.

**Trade-off:** Without turn capture, `context_search` will not surface agy/OpenCode
content, only that the session existed. If those harnesses matter for memory, the
turn pass is worth it; if they are transient, registration alone is fine.

## O-5. Mobile: accept the gap, or build an export-import cadence?

**The situation.** Native mobile apps (ChatGPT/Claude/Gemini/Grok on iOS/Android)
cannot be captured at creation: no hook, no watcher, and the connector cannot see a
session until the user sends a prompt that reaches a tool. The only routes are the
periodic export import (`subzero import <provider>`) or whatever a browser session
on the same account captures.

**Suggested answer:** Accept the gap and document it (done, in the coverage matrix).
If Dan wants mobile history, schedule a weekly `subzero import` from the phone's
export - but that is a manual export step per provider, not automatic.

**Trade-off:** A weekly import keeps mobile history roughly current at the cost of a
manual export each time. There is no way to make it creation-time on mobile.

## O-6. Should `generated_at` (and the session block) count against token_budget?

**The situation.** I made `generated_at` and the bootstrap `session` block ship *on
top of* `token_budget`, like the standing context does, because they are metadata
about the response, not retrieval results. The eval's smallest-budget case (200)
passed only after the verbose session refusal stopped being echoed.

**Suggested answer:** Keep them off the budget (current behaviour). They are small
and fixed-size, and charging retrieval results for a timestamp would evict a real
item.

**Trade-off:** A client that treats `token_budget` as a hard wire ceiling will
receive ~30-60 tokens more than it asked for. If any of Dan's connectors has a hard
ceiling, the stamp/session should move inside the budget instead.
