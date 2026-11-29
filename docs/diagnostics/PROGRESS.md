# Progress log: CLI connectivity, fallback, capture-at-creation (2026-11-28)

Branch `connectivity-fallback`, worktree `~/Code/worktrees/subzero/connectivity-fallback`,
started from local `main` `363206a` (fast-forwarded to `origin/main` `439d282` before
implementation). Production endpoints and Supabase were touched read-only until a phase
gate says otherwise.

## Phase 0 baseline (done)

- Mapped repo, endpoints, DBs, ledgers; see `STATE-2026-11-28.md` for the full record.
- Test baseline on mbp: `tests/unit` 454 passed (41.6 s); `pytest --ignore=tests/unit`
  against local `subzero_test` DB 775 passed (312 s). Never leave worse.
- CI on origin/main is RED on exactly one test:
  `tests/test_integration_schema_bounds.py::test_every_advertised_bound_is_the_enforced_bound`
  (`run_cli_on_mbp` timeout bounds) because the Linux runner fails
  `runs_on_this_host`. Pre-existing; same failure on the previous four runs.
- Owner-decision conflict found (gate material): the "MBP Postgres canonical, Vercel
  queues writes" memory is false as deployed since 2026-11-14. Both servers write to one
  Supabase DB; there is no fallback write queue and none is needed for MBP-down.
  Recorded in STATE doc §2; proceeding under the actual architecture (Supabase canonical)
  since the deployed system matches the newer owner decisions (subzero skill topology)
  and the task's own description of Vercel-as-fallback-reader is satisfied by the shared
  DB. Flagged as open question O-1.

## Phase 1 hop-by-hop evidence (done, fixes next)

- `tools/list` (raw): deployed endpoints 401 without a token (both); with an OAuth token
  the CLI tools are omitted for every client under the deployed policy `{"*":["*"]}`:
  `cli:run` ∈ EXEC_SCOPES, excluded by the wildcard shorthand (`auth/scopes.py:91,94`),
  and FastMCP hides scope-denied tools from `tools/list` entirely
  (`fastmcp/server/server.py:1084`). Direct call of a hidden tool → "Unknown tool",
  not 403. Matches the 2026-11-28 Claude client report (dispatch/agents_status/email/
  inbox_add present, CLI tools absent).
- Device tokens (`szd_*`) are accepted only on `/api/v1/*` REST routes; `~/.config/
  subzero/client.json` token → 401 at `/mcp` on both hosts (verified today).
- Gateway→MBP: no delegation path exists for cli jobs by design (state on Mac FS only,
  no table; `dispatch_jobs.kind` has no `cli`). The correct client-side fix is scope
  policy on the MBP connector + clients pointed at the tailnet address; Vercel must keep
  refusing (host gate), which it does.
- MBP executor: direct `CliHostRunner` smoke passed: `echo smoke && pwd` → done/0, host
  `OpenClaws-MBP`, cwd `/Users/openclaw/Code`; long job → `running` + job id →
  `status(job_id)` → done/0 with stdout. Hops 3-4 healthy.

## Decisions checkpointed

- D-1: Fix scope grant via policy entries that name `cli:run` for loopback/CLI clients by
  app key or client_id; production policy change is a security decision → ask Dan before
  touching `deploy/*.env.op` / Vercel env / 1Password (gate before mutating).
- D-2: CI bounds-test failure gets fixed by making the integration `settings` fixture
  `cli_runner="local"` with the isolated XDG state home that already exists, so the host
  gate is not what CI measures; scope gate keeps its own negative test.
- D-3: `SERVER_INSTRUCTIONS` must stop advertising tools the caller was not granted →
  per-connection instructions via FastMCP `on_initialize` middleware (failing test first).
- D-4: Phase 2 adds a `/status` health view (backend identity + queue depths, counts
  only) and a `generated_at` staleness stamp on `ContextPackage`, since "which backend
  served this" is currently unanswerable and reads carry no as-of time.

## Smoke

- `scripts/smoke.sh`: created (see commit). Runs against a loopback server on the test DB
  for the MCP-surface checks and against live tailnet/Vercel for reachability when
  `SUBZERO_SMOKE_LIVE=1`. Live section is read-only (GETs + tools/list probe with an
  explicit token env var).

## Running log

- 2026-11-28 ~22:30 EST — probes: funnel status on; launchd trio up; Vercel prod = dpl_GWJ
  (439d282), `/healthz` ok, `/readyz` 200; Supabase ledger 29 migrations, pending [];
  local pg socket-only; background_leases held by mbp pid 86079 (auto-classify,
  embedding-refresh); sync_events newest magro-mbp 00:04 UTC.
- 2026-11-28 — CLI runner direct smoke + long-job hand-back: PASS (evidence in STATE §4).
- Production counts for Phase 3 planning: conversations 5860 (chatgpt 4811, grok 587,
  claude 286, gemini 166, codex 6, muse 4); synthetic 152; live 2; agent_sessions 7 (all
  ≤7d); providers table lacks omp/opencode/cursor/pi/agy/firstmate → new-provider
  registration needs inserts (FK, `mcp/errors.py` masks the violation as internal error).

## Outcome by phase (2026-11-29)

**Phase 1 (CLI tools).** Root cause: `cli:run` is excluded from the `"*"` scope
shorthand by design (auth/scopes.py EXEC_SCOPES), and the deployed policy on both
fronts is `{"*":["*"]}`, so FastMCP hides both tools from every client while
SERVER_INSTRUCTIONS still named them. Hops 3-4 (MBP tmux executor, long-job
hand-back) were already healthy - proven by direct runner smoke. Fixed: (a) the
tools carry a second auth check `runs_on_this_host`, so a non-Mac process hides
them too; (b) `HonestInstructionsMiddleware` appends the CLI paragraph only to a
caller that has the scope on a host that can run it (both protocol eras: modern
clients learn instructions from `server/discover`, not `initialize`). Commit f938279.
The remaining step - granting `cli:run` by naming a client in the policy - is a
production security change gated on Dan (open question O-2).

**Phase 2 (fallback).** The premise that the fallback cannot serve current reads
is false as deployed: both fronts are stateless over one Supabase Postgres, so a
Vercel read is authoritative and a Vercel write lands inline. There is no write
queue and none is needed for MBP-down; idempotency (deterministic keys) is the
durability story. What was genuinely missing and is now added: `/status` (which
front answered, which database, per-queue depth, worker heartbeat, loop leases -
counts and identity only, tailnet-only), and a `generated_at` stamp on every
ContextPackage. Commits 88e32db (stamp), 6d5f2ef (/status).

**Phase 3 (capture at creation).** Migration 0027 adds harness/machine/device_id/
mode/parent_conversation_id/source/registered_by to conversations and
agent_sessions.conversation_id (the two planes get one key), and seeds harness
providers. sessions/registration.py is the single rule; three creation-time routes
use it: context_bootstrap (registers when the caller can write sessions; refuses
visibly when it cannot), session_open (gains harness/machine/mode/parent), and
POST /api/v1/sessions/register (hook + watcher, device-token auth). A harness
session-start hook also registers its conversation via /api/v1/agents/start.
`subzero hooks install --target` writes per-harness hooks (codex/grok/cursor/agy)
and in-process adapters (pi/omp/opencode). history.py reads every harness's own
session store (codex/grok turn formats fixed against real data); history_sync.py
registers parents-before-children. The extension registers a conversation when its
URL appears, before capture. Commits e9f8218, ecb4795, 66b870f, d0dfc5d, 0940088,
143cb34, caf94af, 903bc53, acca606.

**Phase 4 (watcher).** `subzero maintain` is one supervised pass (drain history,
reconcile synthetic ids without overwriting, count coverage into migration 0028
maintenance_runs), exits cleanly on a quiet period with a final report. launchd
(StartInterval) + systemd (timer) templates and install script. Commit e303159.

**Verification.** Full suite 830 passed (baseline 775; +55 tests, none broken);
extension `npm test` 32 passed; ruff + ruff format --check + mypy clean;
scripts/smoke.sh 19 passed. Single-command e2e: scripts/e2e.sh.

## Coverage matrix

docs/diagnostics/COVERAGE-MATRIX.md. Honest gaps: native mobile cannot register at
creation (platform limit; export-import is the route); agy and OpenCode register
but do not yet extract turns (SQLite transcript tables the readers do not parse).

## Open questions for Dan

See docs/diagnostics/OPEN-QUESTIONS.md.
