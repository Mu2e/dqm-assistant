#!/usr/bin/env bash
# aitools-layout entry point: <deploy>/dqm-assistant/current/scripts/start_mcp.sh
#
#   start_mcp.sh [CONFIG]    start the stdio MCP server (see assistant/start-stdio.sh)
#   start_mcp.sh --check     check that the server imports, without a config or starting it
#
# Python comes from $MCP_PYTHON (set in the registry entry), else the same fallbacks as
# assistant/start-stdio.sh.
set -euo pipefail
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"

if [[ "${1:-}" == "--check" ]]; then
  py="${MCP_PYTHON:-}"
  if [[ -z "$py" ]]; then
    for v in "${DQM_ASSISTANT_VENV:-}" "$root/.venv" "$root/venv"; do
      [[ -n "$v" && -x "$v/bin/python" ]] && { py="$v/bin/python"; break; }
    done
  fi
  [[ -n "$py" ]] || { echo "dqm-assistant: no Python (set MCP_PYTHON)" >&2; exit 2; }
  TF_CPP_MIN_LOG_LEVEL=3 "$py" - <<'PY'
import importlib
for m in ("mcp", "dqm_assistant.server", "dqm.reader", "mu2e_histcompare.ks"):
    importlib.import_module(m)
print("OK: imported mcp + dqm_assistant.server + dqm.reader + mu2e_histcompare")
PY
  exit 0
fi

exec "$root/assistant/start-stdio.sh" "$@"
