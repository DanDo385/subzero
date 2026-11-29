# Memory

Durable facts for agents working in this repo. Design lives in `AGENTS.md` and
`docs/architecture.md`. Personal deployment values stay out of this file.

## Chat standing context

`context_bootstrap` sends five dotfiles documents, in order: `subzero/CONTEXT.md`,
`subzero/SOUL.md`, `subzero/AGENTS.md`, `subzero/MEMORY.md`, and `MACHINES.md`.
The block is capped at 8,000 characters. The header, voice, and chat rules stay
whole. A long machines file is the part that is cut. `context_read_guidance`
with document `machines` returns the rest.

Grok and ChatGPT have been observed to call `context_bootstrap` and stop.
Memory and machines have to be in that response, or those apps do not see them.
Claude and Gemini also call `context_read_guidance`.

`source` is `local` when `SUBZERO_DOTFILES_ROOT` names a checkout on that
machine, and `github` when the process reads the published ref. The content id
on the Loaded line is the first 12 hex digits of the file's SHA-256.

Verified on the Mac server on 2026-11-27: one `context_bootstrap` returned all
five, with `MACHINES.md` marked cut. The code is `bc706a4` in this repo. The
chat copies of the header and rules are `372d4bb` in `DanDo385/dotfiles`.

## Test database

One `subzero_test` database serves the whole DB-gated suite, and the `db`
fixture runs `DROP SCHEMA public CASCADE; CREATE SCHEMA public` plus
`apply_migrations` before every test (`tests/conftest.py`). Two pytest processes
pointed at that DSN therefore destroy each other's schema mid-test, and nothing
in the suite guards against it: `[tool.pytest.ini_options]` in `pyproject.toml`
has no `addopts` and `pytest-xdist` is not a dev dependency, so one run is
serial but two runs started by two sessions or two agents share the database.

Recognize the symptom set before debugging any code. A run that overlaps another
one reports a large block of failures that look like three unrelated bugs:
`UndefinedTableError: relation "notes" does not exist` (also `projects`,
`pairing_codes`), `DeadlockDetectedError` naming an `AccessExclusiveLock` and a
`RowShareLock` on relations of one database, and
`Subzero's database schema is behind this server's code (29 migration(s)
pending)` from an e2e journey whose loopback server saw the schema gone. The
migration message is the tell: it counts every migration in `migrations/`, so a
pending count equal to the total (29 of 29 as of `bc36d54`) means the schema was
dropped under the server, not that the code is behind. The other process ran the
`db` fixture between that loopback server's boot and its first tool call.

Observed on the mbp on 2026-11-28: 39 failed / 732 passed, then 114 failed /
616 passed / 45 errors with a second run overlapping the first, and a clean
solo run of the same tree passing 775 with zero failures. Diagnose with
`pgrep -fl pytest` and rerun alone; a single failing test that passes in
isolation confirms the overlap rather than a regression.

The DSN shape for the Docker-free cluster on the mbp is
`postgresql://postgres@/subzero_test?host=/Users/openclaw/Code/subzero/.data/pg`
(`.data/` and `.tools/` are gitignored; `CONTRIBUTING.md` documents the
`pgserver` setup). That cluster serves only tests; the running server uses the
Supabase URL from `deploy/mbp.env.op`, so a local test run cannot corrupt
deployed data.
