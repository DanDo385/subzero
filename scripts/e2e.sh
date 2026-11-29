#!/usr/bin/env bash
# Run the end-to-end suite: every test that exercises Subzero through the real
# MCP transport or real HTTP, against a throwaway database. One command, no
# flags to remember.
#
#   scripts/e2e.sh                    run tests/e2e/
#   scripts/e2e.sh test_session_registration.py   run one journey
#   SUBZERO_TEST_DATABASE_URL=... scripts/e2e.sh    point at your own test db
#
# The suite needs a Postgres with pgvector whose name contains "test"; the db
# fixture drops and recreates the public schema per test. Defaults to the local
# pgserver socket the repo already runs (com.subzero.postgres), which CI does not
# use - CI sets SUBZERO_TEST_DATABASE_URL to its pgvector service container.
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-.venv/bin/python}"
[[ -x "$PY" ]] || PY="$HOME/Code/subzero/.venv/bin/python"
PY="$(cd "$(dirname "$PY")" && pwd)/$(basename "$PY")"

: "${SUBZERO_TEST_DATABASE_URL:=postgresql://postgres@/subzero_test?host=$HOME/Code/subzero/.data/pg}"
export SUBZERO_TEST_DATABASE_URL

case "$SUBZERO_TEST_DATABASE_URL" in
  *test*) ;;
  *) echo "refusing: SUBZERO_TEST_DATABASE_URL must name a database containing 'test'" >&2; exit 2 ;;
esac

TARGET="${1:-tests/e2e}"
[[ $# -gt 0 ]] && shift
exec "$PY" -m pytest "$TARGET" -q -p no:randomly "$@"
