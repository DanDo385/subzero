#!/usr/bin/env bash
# Run `subzero maintain` on a schedule on a Mac (launchd "LaunchAgent"): one pass
# every INTERVAL seconds, which drains the harness histories, reconciles ids and
# counts coverage. Unlike the always-on workers this is StartInterval, not
# KeepAlive: a pass that finishes (or exits on a quiet period) is the normal case.
#
# Settings come from, in order:
#   deploy/admin.env.op   op:// references (database for the run-log writes)
#   .env.local            plain settings written by `subzero init`
# The device token for registrations comes from ~/.config/subzero/client.json
# (`subzero connect`). Linux: deploy/maintenance.{service,timer} + the systemd
# block in docs/guides/18-maintenance.md.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
[[ -f deploy/local.env ]] && source deploy/local.env

LABEL="${MAINTENANCE_LABEL:-com.subzero.maintenance}"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOGS="$HOME/Library/Logs/subzero"
INTERVAL="${MAINTENANCE_INTERVAL:-900}"

if [[ -f deploy/admin.env.op ]]; then
  command -v op >/dev/null || { echo "deploy/admin.env.op needs the 1Password CLI (op)." >&2; exit 1; }
  COMMAND="exec op run --env-file=deploy/admin.env.op -- .venv/bin/subzero maintain"
elif [[ -f .env.local || -f .env ]]; then
  COMMAND="exec .venv/bin/subzero maintain"
else
  echo "No settings found. Run: uv run subzero init, or add deploy/admin.env.op." >&2
  exit 1
fi

[[ -f "$HOME/.config/subzero/client.json" ]] || {
  echo "Not connected. Run: subzero connect <server> --code <pairing code>." >&2
  exit 1
}

mkdir -p "$LOGS"
uv sync --quiet

python3 - "$REPO/deploy/maintenance.plist" "$PLIST" "$LABEL" "$REPO" "$LOGS" "$COMMAND" "$INTERVAL" <<'PY'
import sys
from xml.sax.saxutils import escape
template, target, label, repo, logs, command, interval = sys.argv[1:]
text = open(template).read()
for key, value in {
    "__LABEL__": label, "__REPO__": repo, "__LOGS__": logs,
    "__COMMAND__": command, "__INTERVAL__": interval,
}.items():
    text = text.replace(key, escape(value))
open(target, "w").write(text)
PY

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "Installed $LABEL (every ${INTERVAL}s)."
echo "One pass now: launchctl kickstart gui/$(id -u)/$LABEL"
echo "Watch it:     tail -f $LOGS/maintenance.out.log"
echo "Stop it:      launchctl bootout gui/$(id -u)/$LABEL"
