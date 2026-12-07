#!/usr/bin/env bash
# Start dqm-assistant as a stdio MCP server, the aitools MCP registry entry point.
#
#   start_mcp.sh [CONFIG]    CONFIG defaults to $DQM_ASSISTANT_CONFIG, then
#                            /exp/mu2e/data/users/$USER/dqm-assistant/config.yaml
#   start_mcp.sh --check     check that the server imports; starts nothing, needs no config
#
# This runs from either of the two places it is installed, and finds its interpreter
# accordingly:
#
#   <release>/venv/bin/start_mcp.sh   a production release, which is a venv and NOTHING else
#                                     (install.sh --release). python is this script's own
#                                     sibling, so there is nothing to configure.
#   <clone>/scripts/start_mcp.sh      a clone, for testing. Falls back to $MCP_PYTHON, then
#                                     the venv install.sh built at the repository root.
#
# $MCP_PYTHON always wins, which is how the registry pins an interpreter.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

find_python() {
  if [[ -n "${MCP_PYTHON:-}" ]]; then
    [[ -x "$MCP_PYTHON" ]] || { echo "dqm-assistant: MCP_PYTHON=$MCP_PYTHON is not executable" >&2; return 2; }
    echo "$MCP_PYTHON"; return 0
  fi
  # A release: this script sits in the venv's bin/ beside the interpreter that owns it.
  [[ -x "$here/python" ]] && { echo "$here/python"; return 0; }
  # A clone: install.sh's venv at the repository root, .venv by default.
  local root; root="$(cd "$here/.." && pwd -P)"
  local v
  for v in "${DQM_ASSISTANT_VENV:-}" "$root/.venv" "$root/venv"; do
    [[ -n "$v" && -x "$v/bin/python" ]] && { echo "$v/bin/python"; return 0; }
  done
  echo "dqm-assistant: no Python found (set MCP_PYTHON, or run install.sh)" >&2
  return 2
}

py="$(find_python)"

if [[ "${1:-}" == "--check" ]]; then
  TF_CPP_MIN_LOG_LEVEL=3 "$py" - <<'PY'
import importlib
for m in ("mcp", "dqm_assistant.server", "dqm.reader", "mu2e_histcompare.ks"):
    importlib.import_module(m)
print("OK: imported mcp + dqm_assistant.server + dqm.reader + mu2e_histcompare")
PY
  exit 0
fi

config="${1:-${DQM_ASSISTANT_CONFIG:-/exp/mu2e/data/users/$USER/dqm-assistant/config.yaml}}"
[[ -r "$config" ]] || { echo "dqm-assistant: no config at $config" >&2; exit 2; }

# On stdio, stdout carries the MCP messages and nothing else, so the server's own log goes to
# a file -- by default beside the config, which is per-user for a stdio instance.
log="${DQM_ASSISTANT_LOG:-$(dirname "$config")/server.log}"
export TF_CPP_MIN_LOG_LEVEL=3
exec "$py" -m dqm_assistant.server --config "$config" 2>>"$log"
