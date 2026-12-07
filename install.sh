#!/usr/bin/env bash
# Build the Python environment for dqm-assistant from git sources only: no local checkouts of
# anyone's other code are needed.
#
#   ./install.sh --release DEPLOY_ROOT REF [--group GROUP] [--tranad] [--hydra] [--python V]
#   ./install.sh [DEST] [--tranad] [--hydra] [--python VERSION]
#
#   --release  the production install, in the aitools MCP layout (as aitools/mcp/dqm):
#
#                DEPLOY_ROOT/releases/REF/venv/   a venv, and NOTHING else -- no copy of
#                                                 this repository
#                DEPLOY_ROOT/current -> releases/REF
#                DEPLOY_ROOT/registry/mcp-servers.json   entry "dqm-assistant"
#                DEPLOY_ROOT/install-REF.log
#
#              REF is a git ref of THIS repository, normally a release tag, and it is what
#              gets installed: the packages come from `git+<url>@REF`, not from the clone you
#              are running this from. So the version a release reports is the tag it was
#              built from, and the clone only has to be new enough to have this script.
#
#              Everything an operator runs afterwards is in the venv's bin/:
#                current/venv/bin/dqm-assistant                    the server
#                current/venv/bin/start_mcp.sh                     stdio entry point, --check
#                current/venv/bin/dqm-assistant-install-unit.sh    the systemd --user unit
#                current/venv/bin/smoke_test_http.py               is the service up
#
#              e.g. ./install.sh --release "$DEPLOY_ROOT" v1.0.0 --group mu2e --tranad
#              An existing release is never overwritten: use a new REF.
#
#   DEST       (testing) the venv to create or update, from THIS working tree, installed
#              editable (default: .venv in this repository)
#   --group    with --release: chgrp DEPLOY_ROOT to GROUP, group-writable, setgid directories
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
#   DQM_ASSISTANT_REPO with --release, where to install dqm-assistant and tranad-score FROM
#                      (default: this clone's `mu2e` remote, else Mu2e/dqm-assistant). Point
#                      it at a fork to deploy a branch for testing.
#
# The defaults pin the releases dqm-assistant was tested with, except mikey, which tracks
# aitools main as it does for every other MCP that uses it -- pinning it here alone would
# leave this server on an old verifier when a fix lands for all of them.
#
# Needs: git with read access to the repositories, and network access (PyPI, GitHub).
# Writes only the venv (DEST, or the release), plus uv's cache in $UV_CACHE_DIR.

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
  [[ ${#pos[@]} -eq 2 ]] || { echo "--release needs DEPLOY_ROOT REF" >&2; exit 2; }
  target="$(mkdir -p "${pos[0]}" && cd "${pos[0]}" && pwd -P)" ref="${pos[1]}"
  rel="$target/releases/$ref"
  [[ ! -e "$rel" ]] || { echo "release $rel exists; use a new REF" >&2; exit 2; }

  # Where to install dqm-assistant and tranad-score from. The release is built from a git ref,
  # not from this clone, so that its setuptools_scm version is the tag rather than whatever
  # the clone happens to be -- and so that a deploy is reproducible from DEPLOY_ROOT and REF
  # alone. The clone is only the thing that carries this script.
  repo="${DQM_ASSISTANT_REPO:-$(git -C "$here" remote get-url mu2e 2>/dev/null \
        || echo https://github.com/Mu2e/dqm-assistant)}"
  git ls-remote --exit-code "$repo" "refs/tags/$ref" >/dev/null 2>&1 \
    || git ls-remote --exit-code "$repo" "refs/heads/$ref" >/dev/null 2>&1 \
    || { echo "no tag or branch '$ref' in $repo" >&2
         echo "  (a release is installed from a ref of the repository, not from this clone;" >&2
         echo "   set DQM_ASSISTANT_REPO to deploy from a fork)" >&2; exit 2; }

  mkdir -p "$target/releases" "$target/registry"
  exec > >(tee -a "$target/install-$ref.log") 2>&1
  echo "Installing dqm-assistant $ref from $repo to $rel"
  flags=(--python "$python"); (( tranad )) && flags+=(--tranad); (( hydra )) && flags+=(--hydra)
  DQM_ASSISTANT_SPEC="dqm-assistant[llm] @ git+${repo}@${ref}#subdirectory=assistant" \
  TRANAD_SCORE_SPEC="tranad-score @ git+${repo}@${ref}#subdirectory=tranad-score" \
    "$here/install.sh" "$rel/venv" "${flags[@]}"
  "$rel/venv/bin/start_mcp.sh" --check
  ln -sfn "$rel" "$target/current"
  cat > "$target/registry/mcp-servers.json" <<JSON
{
  "mcpServers": {
    "dqm-assistant": {
      "command": "$target/current/venv/bin/start_mcp.sh"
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
  echo "HTTP service (one config, one store shared by every caller -- port 8011):"
  echo "  $target/current/venv/bin/dqm-assistant-install-unit.sh \\"
  echo "      --config <the service's config, OUTSIDE this tree> \\"
  echo "      --mikey-keys-file <keys file>"
  echo "  mikey auth is required to serve HTTP; the script checks both before writing a unit."
  echo "  loginctl enable-linger, once per account, keeps it running after logout."
  echo "  then, to check it came up (handshake, tools, and that no token gets a 401):"
  echo "  $target/current/venv/bin/smoke_test_http.py --token <token>"
  echo
  echo "stdio, if a harness should start its own process instead (per-user config and store):"
  echo "  registry:    $target/registry/mcp-servers.json"
  echo "  hep-genesis: {\"name\": \"dqm-assistant\", \"transport\": \"stdio\", \"command\": \"$target/current/venv/bin/start_mcp.sh\"}"
  echo "  each user needs a config (default /exp/mu2e/data/users/\$USER/dqm-assistant/config.yaml)"
  exit 0
fi

[[ ${#pos[@]} -le 1 ]] || { echo "one DEST only" >&2; exit 2; }
dest="${pos[0]:-$here/.venv}"

# v2.2.0 is v2.1.8 plus the TranAD evaluator (dqm.evaluate.tranad). There is a v2.3.0;
# this stays on the release dqm-assistant's tests were run against.
DQM_SPEC="${DQM_SPEC:-mu2e-dqm[hist,evaluate] @ git+https://github.com/Mu2e/DQM@v2.2.0#subdirectory=python}"
# v1.0.0 is the release that vendored mu2e-histcompare's two submodules into the repository;
# before it, installing this package also cloned two personal repositories, because its
# pyproject built them into the wheel unconditionally. v1.0.1 adds nothing but the switch to
# setuptools_scm -- pinned here because v1.0.0 predates it and so still reports the stale
# hand-written 0.2.0, which would go into this server's provenance fingerprints.
MU2E_HISTCOMPARE_SPEC="${MU2E_HISTCOMPARE_SPEC:-mu2e-histcompare[vision] @ git+https://github.com/Mu2e/mu2e-histcompare@v1.0.1}"
MIKEY_SPEC="${MIKEY_SPEC:-mikey @ git+https://github.com/Mu2e/aitools#subdirectory=mcp/mikey}"
# v1.0.1 for the same reason as mu2e-histcompare: at v1.0.0 the version was still a literal
# in __init__.py, so an install from that tag reports 0.1.0 however it was tagged.
MU2E_TRANAD_SPEC="${MU2E_TRANAD_SPEC:-mu2e-tranad @ git+https://github.com/Mu2e/mu2e-tranad@v1.0.1}"
# Beyond torch and mu2e_tranad's own requirements
TRANAD_DEPS=(pyyaml)

# This repository's own two packages. Editable from this working tree by default, which is what
# a test venv wants: edit a file and the next run has it. --release overrides both with
# `git+<repo>@<ref>` so a production release is built from a tag and reports it as its version
# (an editable install from a release tree could not -- there is no release tree any more).
DQM_ASSISTANT_SPEC="${DQM_ASSISTANT_SPEC:-}"
TRANAD_SCORE_SPEC="${TRANAD_SCORE_SPEC:-}"
if [[ -n "$DQM_ASSISTANT_SPEC" ]]; then
  assistant_req=("$DQM_ASSISTANT_SPEC")
else
  assistant_req=(-e "$here/assistant[llm,test]")
fi
if [[ -n "$TRANAD_SCORE_SPEC" ]]; then
  tranad_score_req=("$TRANAD_SCORE_SPEC")
else
  tranad_score_req=(-e "$here/tranad-score")
fi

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

echo "[2/4] dqm-assistant (${DQM_ASSISTANT_SPEC:-editable, $here/assistant})"
echo "      + mu2e-dqm ($DQM_SPEC) + mu2e-histcompare ($MU2E_HISTCOMPARE_SPEC) + mikey"
"$uv" pip install -q --python "$py" "$DQM_SPEC" "$MU2E_HISTCOMPARE_SPEC" "$MIKEY_SPEC" \
  "${assistant_req[@]}"

if (( tranad )); then
  echo "[3/4] TranAD: tranad-score, mu2e_tranad ($MU2E_TRANAD_SPEC), torch (CPU)"
  "$uv" pip install -q --python "$py" --torch-backend "${UV_TORCH_BACKEND:-cpu}" \
    "$DQM_SPEC" "$MU2E_TRANAD_SPEC" "${tranad_score_req[@]}" torch "${TRANAD_DEPS[@]}"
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
echo "  stdio:  $dest/bin/start_mcp.sh         (--check tests the imports and starts nothing)"
echo "  http:   MIKEY_KEYS_FILE=<keys> $dest/bin/dqm-assistant --config <cfg> --http"
echo "          for a service rather than a test instance, use --release (./install.sh -h)"
