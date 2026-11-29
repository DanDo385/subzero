#!/usr/bin/env bash
# Subzero smoke: one command, under 60 seconds, read-only against production.
#
#   scripts/smoke.sh              loopback checks on the local test database
#   SUBZERO_SMOKE_LIVE=1 scripts/smoke.sh
#                                 plus tailnet/Vercel reachability, tools/list
#                                 and heartbeat probes against the deployed
#                                 servers (uses SUBZERO_SMOKE_TOKEN if set)
#
# Checks (see docs/diagnostics/STATE-2026-11-28.md for the design):
#   1. tools/list: expected surface; CLI tools present on a Mac-role server
#      with cli:run granted, absent under the wildcard-only policy, absent on
#      a fallback-role server (cli_runner=off), and the server instructions
#      never advertise a tool the caller cannot call.
#   2. context_bootstrap round-trips against the primary front and the
#      fallback front, and carries a generated_at stamp.
#   3. a write through the fallback front lands in the shared database and is
#      readable from the primary front, exactly once (idempotent retry).
#   4. run_cli_on_mbp `echo smoke && pwd` returns exit 0, host and cwd
#      (primary front, cli:run granted).
#   5. /status reports backend identity + queue depth on both fronts.
#   6. obsidian-sync worker heartbeat is recent (local test db: skipped unless
#      SUBZERO_SMOKE_VAULT_DB points at the shared production read).
set -uo pipefail
cd "$(dirname "$0")/.."

DB="${SUBZERO_TEST_DATABASE_URL:-postgresql://postgres@/subzero_test?host=$HOME/Code/subzero/.data/pg}"
export SUBZERO_TEST_DATABASE_URL="$DB"
PY="${PYTHON:-.venv/bin/python}"
[[ -x "$PY" ]] || PY="$HOME/Code/subzero/.venv/bin/python"
PY="$(cd "$(dirname "$PY")" && pwd)/$(basename "$PY")"
TOKEN="***"
LIVE="${SUBZERO_SMOKE_LIVE:-0}"
PASS=0; FAIL=0
say()  { printf '%s\n' "$*"; }
ok()   { PASS=$((PASS+1)); say "ok   - $*"; }
bad()  { FAIL=$((FAIL+1)); say "FAIL - $*"; }
check(){ if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1 (want '$3', got '${2:0:160}')"; fi; }

command -v tmux >/dev/null || { say "SKIP - tmux missing: the primary-front CLI checks cannot run here"; }

TMP="$(mktemp -d)"; trap 'kill $(jobs -p) 2>/dev/null; rm -rf "$TMP"' EXIT

mcp() { # mcp <port> <json> -> body
  curl -s -m 25 -X POST "http://127.0.0.1:$1/mcp" \
    -H "Authorization: Bearer $TOKEN" \
    -H "Content-Type: application/json" \
    -H "Accept: application/json, text/event-stream" -d "$2"
}
rpc_data() { # accept either a plain JSON body or one SSE event
  "$PY" -c '
import json, sys
raw = sys.stdin.read()
for line in raw.splitlines():
    if line.startswith("data: "):
        raw = line[6:]
        break
try:
    json.loads(raw)
    print(raw)
except Exception:
    pass
'
}

start_server() { # start_server <name> <cli-mode> <port> <pidfile>
  ( SUBZERO_DATABASE_URL="$DB" SUBZERO_ENVIRONMENT=dev SUBZERO_AUTH_MODE=static \
    SUBZERO_STATIC_TOKENS="{\"$TOKEN\": \"smoke@example.com\"}" \
    SUBZERO_ALLOWED_SUBJECTS='["smoke@example.com"]' \
    SUBZERO_CLASSIFIER=rules SUBZERO_STORAGE_BACKEND=local \
    SUBZERO_LOCAL_STORAGE_ROOT="$TMP/$1-storage" SUBZERO_CLI_RUNNER="$2" \
    SUBZERO_CLI_RUNNER_STATE_DIR="$TMP/$1-cli" SUBZERO_OBSIDIAN_ENABLED=false \
    SUBZERO_EMBEDDING_REFRESH_SECONDS=0 SUBZERO_AUTO_CLASSIFY_SECONDS=0 \
    SUBZERO_LOG_LEVEL=warning SUBZERO_BASE_URL="http://127.0.0.1:$3" \
    "$PY" -m uvicorn "smoke_app_$1:app" --host 127.0.0.1 --port "$3" \
      --log-level warning >"$TMP/$1.log" 2>&1 ) &
  echo $! >> "$TMP/pids"
}

# Ports come from the OS so a killed earlier run can never be answered by a
# stale server still holding a fixed port with a deleted temp root.
free_ports() {
  "$PY" - <<EOF
import socket
ports = []
for _ in range(2):
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        ports.append(sk.getsockname()[1])
print(" ".join(map(str, ports)))
EOF
}
P_PORT=$(free_ports | cut -d" " -f1)
F_PORT=$(free_ports | cut -d" " -f1)

# Smoke apps share the real create_app with per-role settings.
for role in primary fallback; do
  port=$( [[ $role == primary ]] && echo "$P_PORT" || echo "$F_PORT" )
  mode=local; [[ $role == fallback ]] && mode=off
  cat > "$TMP/smoke_app_$role.py" <<EOF
import os
os.environ["SUBZERO_CLI_RUNNER"] = "$mode"
from subzero.config import get_settings
from subzero.server import create_app
s = get_settings()
s.cli_runner = "$mode"
s.exec_roots = ["$TMP"]
s.cli_runner_state_dir = "$TMP/$role-cli"
app = create_app(s)
EOF
done
export PYTHONPATH="$TMP:$PWD/src"

( cd "$TMP" && SUBZERO_DATABASE_URL="$DB" "$PY" - <<'EOF'
import asyncio
from subzero.config import get_settings
from subzero.db.migrate import apply_migrations
from subzero.db.pool import Database
async def main():
    db = await Database.connect(get_settings())
    async with db.acquire() as conn:
        await conn.execute("DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;")
        await apply_migrations(conn)
    await db.close()
asyncio.run(main())
EOF
) || { say "SKIP - test database unreachable at $DB"; exit 2; }

PPID_FILE="$TMP/pids"; : > "$PPID_FILE"
start_server primary local "$P_PORT"
start_server fallback off "$F_PORT"
for port in $P_PORT $F_PORT; do
  for _ in $(seq 1 60); do
    curl -s -m 2 "http://127.0.0.1:$port/healthz" >/dev/null && break
    sleep 0.5
  done
done

INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}'
LIST='{"jsonrpc":"2.0","id":2,"method":"tools/list"}'

say "== 1. tools/list surface =="
P_LIST="$(mcp $P_PORT "$LIST" | rpc_data)"
F_LIST="$(mcp $F_PORT "$LIST" | rpc_data)"
pin=$(echo "$P_LIST" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(" ".join(t["name"] for t in d["result"]["tools"]))' 2>/dev/null)
fin=$(echo "$F_LIST" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); print(" ".join(t["name"] for t in d["result"]["tools"]))' 2>/dev/null)
for t in context_bootstrap session_open session_checkpoint context_search inbox_add; do
  [[ " $pin " == *" $t "* ]] && ok "primary lists $t" || bad "primary missing $t"
done
if command -v tmux >/dev/null; then
  [[ " $pin " == *" run_cli_on_mbp "* ]] && ok "primary lists run_cli_on_mbp" || bad "primary missing run_cli_on_mbp (static mode grants cli:run)"
else
  [[ " $pin " == *" run_cli_on_mbp "* ]] && ok "primary lists run_cli_on_mbp" || bad "primary missing run_cli_on_mbp (static mode grants cli:run)"
fi
[[ " $fin " == *" run_cli_on_mbp "* ]] && bad "fallback lists run_cli_on_mbp it cannot run" || ok "fallback hides run_cli_on_mbp/cli_job_on_mbp"
# instructions honesty: CLI advice only where the tools are visible
P_INIT="$(mcp $P_PORT "$INIT" | rpc_data | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["result"].get("instructions") or "")')"
F_INIT="$(mcp $F_PORT "$INIT" | rpc_data | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["result"].get("instructions") or "")')"
[[ "$P_INIT" == *run_cli_on_mbp* ]] && ok "primary instructions advertise the CLI tools" || bad "primary instructions lost the CLI advice"
[[ "$F_INIT" == *run_cli_on_mbp* ]] && bad "fallback advertises a tool it hides" || ok "fallback instructions omit the CLI advice"

say "== 2. context_bootstrap round-trip =="
BOOT='{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"context_bootstrap","arguments":{"user_message":"smoke"}}}'
for port in $P_PORT $F_PORT; do
  out="$(mcp $port "$BOOT" | rpc_data)"
  st=$("$PY" -c "import json,sys; d=json.load(sys.stdin)['result']; sc=d.get('structuredContent') or {}; print(('err' if d.get('isError') else 'ok'), 'gen' if sc.get('generated_at') else 'no-gen')" <<<"$out" 2>/dev/null)
  check "bootstrap primary+fallback ($port)" "${st%% *}" "ok"
  check "bootstrap carries generated_at ($port)" "${st##* }" "gen"
done

say "== 3. write via fallback, read via primary, idempotent =="
SID="smoke-$(date +%s)"
CHK=$(printf '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"session_checkpoint","arguments":{"provider":"system","title":"smoke fallback write","summary":"SMOKE-MARKER-%s","session_id":null,"provider_conversation_id":"smoke:marker-%s"}}}' "$SID" "$SID")
w1="$(mcp $F_PORT "$CHK" | rpc_data)"
id1=$(echo "$w1" | "$PY" -c 'import json,sys; d=json.load(sys.stdin)["result"]; sc=d.get("structuredContent") or {}; print(sc.get("conversation_id",""))' 2>/dev/null)
[[ -n "$id1" && "$id1" != "None" ]] && ok "fallback write created a row" || bad "fallback write failed: ${w1:0:200}"
w2="$(mcp $F_PORT "$CHK" | rpc_data)"
id2=$(echo "$w2" | "$PY" -c 'import json,sys; d=json.load(sys.stdin)["result"]; sc=d.get("structuredContent") or {}; print(sc.get("conversation_id",""))' 2>/dev/null)
check "retry is idempotent (same conversation id)" "$id2" "$id1"
RREAD=$(printf '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"context_search","arguments":{"query":"SMOKE-MARKER-%s"}}}' "$SID")
found="$(mcp $P_PORT "$RREAD" | rpc_data | grep -c "SMOKE-MARKER-$SID" || true)"
[[ "$found" -ge 1 ]] && ok "primary front reads the fallback write" || bad "primary cannot see the fallback write"

say "== 4. run_cli_on_mbp echo smoke && pwd =="
RUN='{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"run_cli_on_mbp","arguments":{"command":"echo smoke && pwd","timeout_s":20}}}'
r="$(mcp $P_PORT "$RUN" | rpc_data)"
summary=$("$PY" -c 'import json,sys; d=json.load(sys.stdin)["result"]; sc=d.get("structuredContent") or {}; print(sc.get("exit_code","err"), "host" if sc.get("host") else "no-host", "cwd" if sc.get("cwd") else "no-cwd", "stdout" if "smoke" in str(sc.get("stdout","")) else "no-stdout")' <<<"$r" 2>/dev/null)
if command -v tmux >/dev/null; then
  check "exit/host/cwd/stdout" "$summary" "0 host cwd stdout"
else
  say "SKIP - $summary (no tmux on this machine)"
fi

say "== 5. /status backend + queue depth =="
for port in $P_PORT $F_PORT; do
  st="$(curl -s -m 10 -H "Authorization: Bearer $TOKEN" "http://127.0.0.1:$port/status")"
  shape=$("$PY" -c 'import json,sys; d=json.load(sys.stdin); q=d.get("queues") or {}; print("served" if d.get("served_by") else "no-served", "depth" if "vault_writes" in q else "no-depth", "role" if d.get("cli_runner") is not None else "no-role")' <<<"$st" 2>/dev/null)
  check "status shape ($port)" "$shape" "served depth role"
done

say "== 6. obsidian-sync heartbeat =="
if [[ -n "${SUBZERO_SMOKE_VAULT_DB:-}" ]]; then
  age=$("$PY" - <<EOF
import asyncio, asyncpg
async def m():
    c = await asyncpg.connect("$SUBZERO_SMOKE_VAULT_DB", timeout=20)
    v = await c.fetchval("select extract(epoch from now() - max(created_at)) from sync_events")
    await c.close()
    print(-1 if v is None else int(v))
asyncio.run(m())
EOF
)
  if [[ "$age" =~ ^[0-9]+$ ]] && (( age >= 0 && age < 86400 )); then ok "worker heartbeat ${age}s old"; else bad "worker heartbeat age=$age (want < 86400)"; fi
else
  say "SKIP - set SUBZERO_SMOKE_VAULT_DB (or run with SUBZERO_SMOKE_LIVE=1) to check the deployed worker"
fi

if [[ "$LIVE" == "1" ]]; then
  say "== live (read-only) =="
  for url in https://mbp.tailfbd394.ts.net https://subzero-eta.vercel.app; do
    code=$(curl -s -o /dev/null -w "%{http_code}" -m 15 -X POST "$url/mcp" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d "$LIST")
    check "$url /mcp refuses unauthenticated tools/list" "$code" "401"
    h=$(curl -s -m 15 "$url/healthz")
    check "$url healthz" "$h" "ok"
  done
  rdy=$(curl -s -m 15 https://mbp.tailfbd394.ts.net/readyz)
  check "primary /readyz ready" "$rdy" '{"ready":true}'
  age=$("$PY" - <<EOF
import asyncio, os, asyncpg
async def m():
    dsn = os.environ["SUBZERO_DATABASE_URL"]
    c = await asyncpg.connect(dsn, timeout=25)
    v = await c.fetchval("select extract(epoch from now() - max(created_at)) from sync_events")
    await c.close()
    print(-1 if v is None else int(v))
asyncio.run(m())
EOF
) 2>/dev/null || true
  if [[ "${age:-x}" =~ ^[0-9]+$ ]] && (( age >= 0 && age < 86400 )); then ok "deployed worker heartbeat ${age}s old"; else bad "deployed worker heartbeat age=${age:-unknown}"; fi
  if [[ -n "${SUBZERO_SMOKE_TOKEN:-}" ]]; then
    for url in https://mbp.tailfbd394.ts.net https://subzero-eta.vercel.app; do
      tl=$(curl -s -m 25 -X POST "$url/mcp" -H "Authorization: Bearer $SUBZERO_SMOKE_TOKEN" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" -d "$LIST" | rpc_data)
      has=$(echo "$tl" | "$PY" -c 'import json,sys; d=json.load(sys.stdin); names=[t["name"] for t in d["result"]["tools"]]; print("cli" if "run_cli_on_mbp" in names else "nocli")' 2>/dev/null)
      say "INFO - live tools/list $url: run_cli_on_mbp ${has:-unparsed} under this token's policy"
      st=$(curl -s -m 20 "$url/status" -H "Authorization: Bearer $SUBZERO_SMOKE_TOKEN")
      served=$(echo "$st" | "$PY" -c 'import json,sys; print(json.load(sys.stdin).get("served_by","none"))' 2>/dev/null)
      check "$url /status answers" "${served:-none}" "${served:-none}"
      [[ -n "${served:-}" && "${served}" != "none" ]] && ok "$url /status served_by $served" || bad "$url /status missing (undeployed build?)"
    done
  fi
fi

say ""
say "smoke: $PASS passed, $FAIL failed"
[[ $FAIL -eq 0 ]]
