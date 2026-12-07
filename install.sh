#!/usr/bin/env bash
# Build the Python environment for dqm-assistant from git sources only: no local checkouts of
# anyone's other code are needed.
#
#   ./install.sh [DEST] [--tranad] [--hydra] [--python VERSION]
#   ./install.sh --release TARGET_ROOT VERSION [--group GROUP] [--tranad] [--hydra] [--python VERSION]
#
#   DEST       the venv to create or update (default: .venv in this repository)
#   --release  a central install in the aitools MCP layout (as aitools/mcp/dqm):
#                TARGET_ROOT/releases/VERSION/       a copy of this repository, with venv/
#                TARGET_ROOT/current -> releases/VERSION
#                TARGET_ROOT/registry/mcp-servers.json   entry "dqm-assistant"
#                TARGET_ROOT/install-VERSION.log
#              e.g. ./install.sh --release /exp/mu2e/app/users/mu2epro/mcp/deploy/dqm-assistant 0.1.0 --group mu2e
#              An existing release is never overwritten: use a new VERSION.
#   --group    with --release: chgrp TARGET_ROOT to GROUP, group-writable, setgid directories
#   --tranad   also install TranAD: tranad-score, mu2e_tranad and torch (CPU)
#   --hydra    also install torch (CPU), for the hydra histogram detector
#   --python   Python for the venv (default 3.12; uv downloads it if needed)
#
# What goes in, each a pip requirement you can override with a git URL at another ref, or a
# path to a local clone (for example MU2E_TRANAD_SPEC=/path/to/mu2e-tranad):
#
#   DQM_SPEC           DJ's Mu2e/DQM python package (dqm.reader, dqm.hist, dqm.evaluate)
#   MU2E_HISTCOMPARE_SPEC  the histogram methods ks, vision, hydra (with the mu2e-vision and
#                      mu2e-hydra code and the vision plot instructions bundled)
#   MIKEY_SPEC         mikey, the bearer-token verifier the Mu2e MCP servers share; the
#                      server requires it to serve --http (MIKEY_KEYS_FILE)
#   MU2E_TRANAD_SPEC   mu2e_tranad (TranAD training/evaluation; carries its own copy
#                      of the ANL TranAD model, so anldq is not needed)          --tranad
#
# The defaults pin the commits dqm-assistant was tested with, except mikey, which tracks
# aitools main as it does for every other MCP that uses it -- pinning it here alone would
# leave this server on an old verifier when a fix lands for all of them.
#
# Needs: git with read access to the repositories, and network access (PyPI, GitHub).
# Writes only DEST, plus uv's cache in $UV_CACHE_DIR (default /tmp/$USER/uv-cache).

set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

dest="" tranad=0 hydra=0 python=3.12 release=0 group="" pos=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) sed -n '2,/^$/s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"; exit 0 ;;
    --release) release=1; shift ;;
    --group) group="${2:?--group needs a name}"; shift 2 ;;
    --tranad) tranad=1; shift ;;
    --hydra) hydra=1; shift ;;
    --python) python="${2:?--python needs a version}"; shift 2 ;;
    -*) echo "unknown option $1" >&2; exit 2 ;;
    *) pos+=("$1"); shift ;;
  esac
done

if (( release )); then
  [[ ${#pos[@]} -eq 2 ]] || { echo "--release needs TARGET_ROOT VERSION" >&2; exit 2; }
  target="$(mkdir -p "${pos[0]}" && cd "${pos[0]}" && pwd -P)" version="${pos[1]}"
  rel="$target/releases/$version"
  [[ ! -e "$rel" ]] || { echo "release $rel exists; use a new VERSION" >&2; exit 2; }
  mkdir -p "$target/releases" "$target/registry"
  exec > >(tee -a "$target/install-$version.log") 2>&1
  echo "Installing dqm-assistant $version ($(git -C "$here" describe --always --dirty 2>/dev/null || echo no-git)) to $rel"
  rsync -a --exclude=.git --exclude=.venv --exclude=venv --exclude=.uv --exclude=.uv-python \
    --exclude=__pycache__ --exclude=.pytest_cache --exclude='*.egg-info' --exclude=var/ \
    --exclude=config.yaml "$here/" "$rel/"
  flags=(--python "$python"); (( tranad )) && flags+=(--tranad); (( hydra )) && flags+=(--hydra)
  "$rel/install.sh" "$rel/venv" "${flags[@]}"
  MCP_PYTHON="$rel/venv/bin/python" "$rel/scripts/start_mcp.sh" --check
  ln -sfn "$rel" "$target/current"
  cat > "$target/registry/mcp-servers.json" <<JSON
{
  "mcpServers": {
    "dqm-assistant": {
      "command": "$target/current/scripts/start_mcp.sh",
      "env": {
        "MCP_PYTHON": "$target/current/venv/bin/python"
      }
    }
  }
}
JSON
  if [[ -n "$group" ]]; then
    chgrp -R "$group" "$target"
    chmod -R g+rwX "$target"
    find "$target" -type d -exec chmod g+s {} +
  fi
  echo
  echo "Done: $target/current -> $rel"
  echo
  echo "stdio (one process per user, each with their own config and store):"
  echo "  registry:    $target/registry/mcp-servers.json"
  echo "  hep-genesis: {\"name\": \"dqm-assistant\", \"transport\": \"stdio\", \"command\": \"$target/current/scripts/start_mcp.sh\"}"
  echo "  each user needs a config (default /exp/mu2e/data/users/\$USER/dqm-assistant/config.yaml)"
  echo
  echo "HTTP (one service, one config, one store shared by every caller -- port 8011):"
  echo "  $target/current/scripts/dqm-assistant-install-unit.sh \\"
  echo "      --config <the service's config, OUTSIDE this tree> \\"
  echo "      --mikey-keys-file <keys file> --port 8011"
  echo "  mikey auth is required to serve HTTP; the script checks both before writing a unit."
  echo "  then, to check it came up (handshake, tools, and that no token gets a 401):"
  echo "  $rel/venv/bin/python $target/current/scripts/smoke_test_http.py \\"
  echo "      http://127.0.0.1:8011 --token <token>"
  echo "  loginctl enable-linger, once per account, keeps it running after logout."
  exit 0
fi

[[ ${#pos[@]} -le 1 ]] || { echo "one DEST only" >&2; exit 2; }
dest="${pos[0]:-$here/.venv}"

# v2.2.0 is v2.1.8 plus the TranAD evaluator (dqm.evaluate.tranad). There is a v2.3.0;
# this stays on the release dqm-assistant's tests were run against.
DQM_SPEC="${DQM_SPEC:-mu2e-dqm[hist,evaluate] @ git+https://github.com/Mu2e/DQM@v2.2.0#subdirectory=python}"
# v1.0.0 is the release that vendored mu2e-histcompare's two submodules into the repository;
# before it, installing this package also cloned two personal repositories, because its
# pyproject built them into the wheel unconditionally.
MU2E_HISTCOMPARE_SPEC="${MU2E_HISTCOMPARE_SPEC:-mu2e-histcompare[vision] @ git+https://github.com/Mu2e/mu2e-histcompare@v1.0.0}"
MIKEY_SPEC="${MIKEY_SPEC:-mikey @ git+https://github.com/Mu2e/aitools#subdirectory=mcp/mikey}"
MU2E_TRANAD_SPEC="${MU2E_TRANAD_SPEC:-mu2e-tranad @ git+https://github.com/Mu2e/mu2e-tranad@v1.0.0}"
# Beyond torch and mu2e_tranad's own requirements
TRANAD_DEPS=(pyyaml)

export UV_CACHE_DIR="${UV_CACHE_DIR:-/tmp/$USER/uv-cache}"
export UV_LINK_MODE=copy
export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$(dirname "$dest")/.uv-python}"   # not ~/.local

# uv: on PATH, or downloaded next to the venv
uv="$(command -v uv 2>/dev/null || true)"
if [[ -z "$uv" ]]; then
  uv="$(dirname "$dest")/.uv/uv"
  if [[ ! -x "$uv" ]]; then
    echo "Downloading uv into $(dirname "$uv")"
    mkdir -p "$(dirname "$uv")"
    curl -LsSf https://astral.sh/uv/install.sh \
      | env UV_UNMANAGED_INSTALL="$(dirname "$uv")" INSTALLER_NO_MODIFY_PATH=1 sh >/dev/null
  fi
fi

echo "[1/4] venv $dest (Python $python)"
"$uv" venv -q --allow-existing --python "$python" "$dest"
py="$dest/bin/python"

echo "[2/4] dqm-assistant + mu2e-dqm ($DQM_SPEC) + mu2e-histcompare ($MU2E_HISTCOMPARE_SPEC) + mikey"
"$uv" pip install -q --python "$py" "$DQM_SPEC" "$MU2E_HISTCOMPARE_SPEC" "$MIKEY_SPEC" \
  -e "$here/assistant[llm,test]"

if (( tranad )); then
  echo "[3/4] TranAD: tranad-score, mu2e_tranad ($MU2E_TRANAD_SPEC), torch (CPU)"
  "$uv" pip install -q --python "$py" --torch-backend "${UV_TORCH_BACKEND:-cpu}" \
    "$DQM_SPEC" "$MU2E_TRANAD_SPEC" -e "$here/tranad-score" torch "${TRANAD_DEPS[@]}"
  "$py" -c "import mu2e_tranad.training.tranad_model as t; assert t.TRANAD_ANL_AVAILABLE, 'TranAD not importable'" \
    || { echo "ERROR: TranAD does not import; see the message above" >&2; exit 1; }
else
  echo "[3/4] TranAD skipped (--tranad to add it)"
fi

if (( hydra )); then
  echo "[4/4] hydra: torch (CPU)"
  "$uv" pip install -q --python "$py" --torch-backend "${UV_TORCH_BACKEND:-cpu}" \
    "$DQM_SPEC" "$MU2E_HISTCOMPARE_SPEC" torch
  "$py" -c "import mu2e_histcompare.hydra" || { echo "ERROR: hydra does not import" >&2; exit 1; }
else
  echo "[4/4] hydra skipped (--hydra to add it)"
fi

"$py" -c "import dqm_assistant.server, dqm.reader, dqm.hist.compare, dqm.evaluate.points, mu2e_histcompare.ks, mu2e_histcompare.vision, mikey" || { echo "ERROR: dqm-assistant does not import" >&2; exit 1; }
echo
echo "Done: $dest"
echo "  tests:  $py -m pytest -q $here/assistant/tests"
echo "  server: $here/assistant/start-stdio.sh   (uses this venv; DQM_ASSISTANT_VENV to point elsewhere)"
