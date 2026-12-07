#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat >&2 <<'USAGE'
Usage:
  dqm-assistant-install-unit.sh --config <path> --mikey-keys-file <path>
                                [--port <port>] [--host <bind-address>]
                                [--env-file <path>] [--no-llm] [--no-enable]

Renders a systemd --user unit that serves dqm-assistant over HTTP, into THIS
release's own share/dqm-assistant/dqm-assistant.service, and registers it with
`systemctl --user link` -- which puts a symlink in ~/.config/systemd/user
pointing back here. The unit content stays with the code it starts; ~/.config
only ever holds a pointer. Same arrangement as aitools/mcp/{dqm,memory,agentlog}.

Run it from the release you want to serve:
  <deploy-root>/current/venv/bin/dqm-assistant-install-unit.sh ...

--config is REQUIRED and is the service's own config, not a user's. It decides
which store and cache this instance owns (relative paths in it resolve against
the config file), so it is the one setting that must not be left to a default:
server.py takes --config with no fallback, and start_mcp.sh's
/exp/mu2e/data/users/$USER/... default is for a test instance, not for this.

This script refuses a config, store or cache INSIDE the release tree. Every
release is its own releases/<ref>/ with `current` moved onto it, so data
underneath one is orphaned by the next install -- it does not vanish, it just
stops being the data the service reads, which is worse. Put them in a fixed
area of the account that runs this.

--mikey-keys-file is REQUIRED: the server refuses to serve HTTP without
bearer-token auth, because the port is reachable by anyone who can route to it
and one call can cost minutes of CPU, LLM tokens and a write to the shared
store. Issue tokens with `mikey --keys-file <path> generate <username>`. The
path is not itself a secret (the file's own permissions are), so it goes in the
unit as a plain Environment= line. A path that does not exist is refused rather
than created: mikey's KeyStore would make an empty one, and a server with auth
on and no valid key answers 401 to everything with nothing saying why.

--env-file is for anything that should not be in the unit: an LLM gateway key,
or DQM_QE_* overrides. systemd parses it as plain KEY=VALUE lines -- `export
KEY=VALUE` will NOT work. Better still for the LLM key, leave it in the service
account's ~/.litellm_key, which dqm_assistant reads on its own.

--no-llm renders the server with --no-llm, so no report-text pass and no vision
detector can spend tokens, whatever the config says.

The unit carries UnsetEnvironment=PYTHONPATH on purpose. A Mu2e login shell
puts cvmfs site-packages on PYTHONPATH, and an older typing_extensions there
shadows the venv's and breaks pydantic_core -- which `mcp` depends on, so the
server fails to import. systemd normally starts with a minimal environment, but
an --env-file or a user manager started from a set-up shell can reintroduce it,
and this makes the server immune either way. (aitools solves the same problem
in sim-epochs/scripts/start_mcp.sh, with MCP_PYTHONPATH_MODE=isolated.)

Safe to re-run after changing a flag or after a redeploy: re-linking and
re-enabling picks up the new ExecStart and Environment lines. It does NOT
restart a running process -- `systemctl --user restart dqm-assistant` does.

Requires linger for the account, so the service survives logout:
  loginctl enable-linger

Example:
  <deploy-root>/current/venv/bin/dqm-assistant-install-unit.sh \
      --config /exp/mu2e/data/dqm-assistant/config.yaml \
      --mikey-keys-file /exp/mu2e/app/users/mu2eai/mcp/mikey/keys \
      --port 8011
USAGE
  exit 2
}

port=8011
host=0.0.0.0
config=""
mikey_keys_file=""
env_file=""
no_llm=0
do_enable=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) config="$2"; shift 2 ;;
    --mikey-keys-file) mikey_keys_file="$2"; shift 2 ;;
    --port) port="$2"; shift 2 ;;
    --host) host="$2"; shift 2 ;;
    --env-file) env_file="$2"; shift 2 ;;
    --no-llm) no_llm=1; shift ;;
    --no-enable) do_enable=0; shift ;;
    --help|-h) usage ;;
    *) echo "ERROR: unknown argument: $1" >&2; usage ;;
  esac
done

# Installed into the venv's bin/ (script-files in assistant/pyproject.toml), so the
# interpreter to serve with is this script's own sibling and nothing needs substituting --
# the same trick aitools' *-mcp-install-unit.sh scripts use. Run from a clone instead, where
# the sibling is not a python, fall back to the venv install.sh built at the repository root.
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ -x "$here/python" ]]; then
  py="$here/python"
  root="$(cd "$here/.." && pwd -P)"            # the venv
else
  root="$(cd "$here/.." && pwd -P)"            # the clone
  py="$root/.venv/bin/python"
  [[ -x "$py" ]] || py="$root/venv/bin/python"
fi

[[ -n "$config" ]] || { echo "ERROR: --config is required (the service's own config)" >&2; usage; }
[[ -n "$mikey_keys_file" ]] || { echo "ERROR: --mikey-keys-file is required (HTTP will not serve without auth)" >&2; usage; }
[[ -x "$py" ]] || { echo "ERROR: no interpreter found next to $here or at $root/.venv -- run install.sh --release first" >&2; exit 2; }
[[ -r "$config" ]] || { echo "ERROR: config not readable: $config" >&2; exit 2; }
[[ -f "$mikey_keys_file" ]] || {
  echo "ERROR: mikey keys file does not exist: $mikey_keys_file" >&2
  echo "  Create one and a token with:" >&2
  echo "    mikey --keys-file $mikey_keys_file generate <username> --note dqm-assistant" >&2
  echo "  (not created here: an empty keys file would 401 every request)" >&2
  exit 2
}
if [[ -n "$env_file" && ! -f "$env_file" ]]; then
  echo "ERROR: --env-file not found: $env_file" >&2
  exit 2
fi

config="$(cd "$(dirname "$config")" && pwd -P)/$(basename "$config")"

# --- nothing the service owns may live inside the release tree ---------------
# Read store and cache out of the config with the release's own interpreter,
# which resolves them exactly as Service does (relative to the config file).
read -r store cache < <(env -u PYTHONPATH "$py" - "$config" <<'PY'
import sys, yaml
from pathlib import Path
cfg_path = Path(sys.argv[1])
cfg = yaml.safe_load(cfg_path.read_text()) or {}
base = cfg_path.resolve().parent
def here(p):
    return str(base / Path(p).expanduser()) if p else "-"
print(here(cfg.get("store")), here(cfg.get("cache")))
PY
)

# Compare RESOLVED paths. $root comes from `pwd -P`, so it is always under the real
# releases/<ref>/ even when this script was invoked through `current`, while a path out of the
# config is whatever the config spelled. Written as <deploy-root>/current/var/store -- the most
# natural way to get this wrong, and the worst, since `current` moves with every release -- it
# names a location inside a release tree without looking like one, and an unresolved comparison
# misses it.
#
# Anything under releases/ is inside SOME release tree, not just this one, so look for that
# directory rather than only the current release. The walk is bounded and only accepts a
# directory actually named releases/, so running this from a clone that happens to sit a couple
# of levels below something else cannot condemn a whole unrelated area.
releases_dir=""
d="$root"
for _ in 1 2 3; do
  d="$(dirname "$d")"
  [[ "$d" == "/" ]] && break
  if [[ "$(basename "$d")" == "releases" ]]; then releases_dir="$d"; break; fi
done

for p in "$config:config" "$store:store" "$cache:cache"; do
  path="${p%:*}" what="${p##*:}"
  [[ "$path" == "-" ]] && continue
  real="$(readlink -m "$path")"
  inside=0
  case "$real/" in "$root"/*) inside=1 ;; esac
  [[ -n "$releases_dir" ]] && case "$real/" in "$releases_dir"/*) inside=1 ;; esac
  if (( inside )); then
    echo "ERROR: the $what is inside a release tree:" >&2
    echo "  $path" >&2
    [[ "$real" != "$path" ]] && echo "  which is $real" >&2
    echo "  A new release is a fresh copy with \`current\` moved onto it, so this would be" >&2
    echo "  orphaned by the next install -- still on disk, no longer the data served." >&2
    echo "  Put it in a fixed area of this account instead." >&2
    exit 2
  fi
done

share_dir="$root/share/dqm-assistant"
unit_file="$share_dir/dqm-assistant.service"
mkdir -p "$share_dir"

# The console script if it is there (a release: it is this script's sibling in the venv's
# bin/), else the module, which is what a clone has.
if [[ -x "$here/dqm-assistant" ]]; then
  exec_start="$here/dqm-assistant --config $config --http --host=$host --port=$port"
else
  exec_start="$py -m dqm_assistant.server --config $config --http --host=$host --port=$port"
fi
(( no_llm )) && exec_start="$exec_start --no-llm"

environment_lines="Environment=MIKEY_KEYS_FILE=$mikey_keys_file"
[[ -n "$env_file" ]] && environment_lines="$environment_lines
EnvironmentFile=$env_file"

cat > "$unit_file" <<EOF
[Unit]
Description=dqm-assistant (Mu2e DQM run assessor MCP, HTTP)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
$environment_lines
# A Mu2e login shell puts cvmfs site-packages on PYTHONPATH, where an older
# typing_extensions shadows the venv's and breaks pydantic_core -- and so mcp,
# and so this server. Never inherit it.
UnsetEnvironment=PYTHONPATH
ExecStart=$exec_start
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF

echo "Wrote unit: $unit_file"
echo "  serves:   http://$host:$port/mcp"
echo "  auth:     mikey  (keys file: $mikey_keys_file)"
echo "  config:   $config"
echo "  store:    $store"
echo "  cache:    $cache"
[[ -n "$env_file" ]] && echo "  env-file: $env_file"
(( no_llm )) && echo "  llm:      disabled (--no-llm)"

mkdir -p "$HOME/.config/systemd/user"
systemctl --user link --force "$unit_file"
systemctl --user daemon-reload

if (( do_enable )); then
  systemctl --user enable --now dqm-assistant
  systemctl --user status dqm-assistant --no-pager
else
  echo "Run manually:"
  echo "  systemctl --user enable --now dqm-assistant"
fi
