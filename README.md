# dqm-assistant

An agentic interface to Mu2e data quality monitoring (DQM). You ask a question in plain
language ("what's going on with run 125846?") and an LLM agent answers it. The agent runs in
the Mu2e hep-genesis harness and uses this repository's MCP server, which runs the configured
anomaly methods (KS, TranAD, DQM alarms, ...), groups and classifies what they find, and
returns one report.

| Directory | What it is |
|---|---|
| [`assistant/`](assistant/README.md) | The **MCP server** (`dqm_assistant` package) that exposes the DQM assessment tools. It is the interpretation layer. |
| [`tranad-score/`](tranad-score/README.md) | A standalone "score this run" service for the TranAD anomaly model. The assistant uses it as a detector. |
| [`method-scores/`](method-scores/SCHEMA.md) | The output contract (`dqm-method-scores/1`) for any method that runs outside the assistant. |
| `scripts/` | The stdio entry point, the script that renders and installs the systemd unit, and the HTTP smoke test. They ship inside the venv, so a release runs them from `current/venv/bin/`. |
| `systemd/` | `dqm-assistant.service.example`, the unit as a reference template. |

## Install the HTTP service (production)

One service, one config, one store that every caller shares, under `systemd --user`. A release
is built **from a git tag**, so the version it reports is the release it is, and a redeploy is
reproducible from the deploy root and the tag alone.

Set the deploy root once; everything below follows from it.

```bash
DEPLOY_ROOT=<your production root>            # e.g. .../mcp/dqm-assistant, on the service account
TAG=v1.0.0                                    # the release to install

mkdir -p "$DEPLOY_ROOT"
cd "$DEPLOY_ROOT"
git clone https://github.com/Mu2e/dqm-assistant.git     # only to get install.sh
dqm-assistant/install.sh -h                             # what the flags mean
dqm-assistant/install.sh --release "$DEPLOY_ROOT" "$TAG" --group mu2e --tranad
```

That leaves:

```
$DEPLOY_ROOT/releases/$TAG/venv/     a venv, and nothing else
$DEPLOY_ROOT/current -> releases/$TAG
$DEPLOY_ROOT/registry/mcp-servers.json
$DEPLOY_ROOT/install-$TAG.log
```

The clone is only a bootstrap: the packages come from `git+...@$TAG`, not from it, so it can be
old, moved or deleted afterwards. Everything an operator runs is in the venv's `bin/`:
`dqm-assistant`, `start_mcp.sh`, `dqm-assistant-install-unit.sh`, `smoke_test_http.py`.

**The service needs a config, and it must live outside `$DEPLOY_ROOT/releases`.** It decides
which store and cache this instance owns, and a new release moves `current`, so anything under
a release tree would quietly stop being the data served. Start from
[assistant/config.example.yaml](assistant/config.example.yaml) and give `store:`/`cache:`
absolute paths.

```bash
CONFIG=<the service's config>                 # outside $DEPLOY_ROOT/releases
KEYS=<the service account's mikey keys file>

# a bearer token per caller -- HTTP does not serve without auth
mikey --keys-file "$KEYS" generate <username> --note dqm-assistant

# render the systemd --user unit, link it, enable and start it
"$DEPLOY_ROOT"/current/venv/bin/dqm-assistant-install-unit.sh \
    --config "$CONFIG" --mikey-keys-file "$KEYS"
loginctl enable-linger                        # once per account: survive logout

# did it come up? handshake, all 12 tools, and no token must get a 401
"$DEPLOY_ROOT"/current/venv/bin/python \
    "$DEPLOY_ROOT"/current/venv/bin/smoke_test_http.py --token <token>
```

Then the usual `systemctl --user status|restart|stop dqm-assistant`, and
`journalctl --user -u dqm-assistant -f` for the log — the server writes to stderr, so that is
where the store it resolved and each assessment's progress appear.

`dqm-assistant-install-unit.sh` writes the unit into the release's own
`venv/share/dqm-assistant/` and registers it with `systemctl --user link`, so the unit lives
beside the code it starts and `~/.config` holds only a pointer. Re-running it after a redeploy
or a changed flag picks up the new `ExecStart`, but does not restart a running process. It
refuses to write a unit that cannot work: a missing keys file, or a config, store or cache
inside a release tree. `systemd/dqm-assistant.service.example` is the same unit as a reference
template, for reading or for installing by hand.

**Upgrading** is the same command with a new tag; `current` moves when the new release has
built and passed its import check, so a failed install leaves the running service alone.
Restart it to pick the new release up:

```bash
dqm-assistant/install.sh --release "$DEPLOY_ROOT" v1.1.0 --group mu2e --tranad
systemctl --user restart dqm-assistant
```

Port **8011** is this server's assignment in aitools'
[`registry/config/ports.json`](https://github.com/Mu2e/aitools/blob/main/mcp/registry/config/ports.json),
and is the default on every side — the server, the unit script and the smoke test — so it only
needs naming (`--port`) for a test instance sharing a host with the service. The rest of the
detail — what the config decides, why one store is shared, where secrets go, the thread budget,
and the `PYTHONPATH` trap the unit guards against — is in
[assistant/README.md](assistant/README.md#central-install-aitools-mcp-layout).

## Install for testing

A clone and a venv, installed **editable**, so an edit is live on the next run. No systemd, no
deploy root, and a store private to you.

```bash
git clone https://github.com/Mu2e/dqm-assistant.git && cd dqm-assistant
./install.sh --tranad --hydra                 # venv in .venv
.venv/bin/python -m pytest -q assistant/tests
cp assistant/config.example.yaml /exp/mu2e/data/users/$USER/dqm-assistant/config.yaml  # adjust
.venv/bin/start_mcp.sh --check                # imports only, starts nothing
```

Then run it over stdio (`.venv/bin/start_mcp.sh`) or, for an HTTP instance of your own,
`MIKEY_KEYS_FILE=<keys> .venv/bin/dqm-assistant --config <cfg> --http --port <not 8011>`.
Running the tests needs none of it: they use fake detectors.

The two flags are independent and may be given together, in either order. Every method's
*code* installs either way — `mu2e-histcompare` carries ks, vision and hydra in one wheel — so
what a flag adds is the heavy dependency a method needs:

| | adds | tranad | hydra | ks, vision, alarms |
|---|---|---|---|---|
| `./install.sh` | — | | | ✓ |
| `./install.sh --hydra` | torch | | ✓ | ✓ |
| `./install.sh --tranad` | torch, `mu2e_tranad`, `tranad-score` | ✓ | ✓ | ✓ |
| `./install.sh --tranad --hydra` | the same as `--tranad` | ✓ | ✓ | ✓ |

So `--tranad` already gives a working hydra: `--hydra`'s whole contribution is torch, which
`--tranad` installs anyway. Pass both to say what you are relying on; pass `--hydra` alone for
the histogram CNN without TranAD's packages. Each detector still has to be turned on in the
config, and hydra needs its model directory.

## What gets installed

`install.sh` (uv, Python 3.12) builds one venv from git sources; no local checkout of anyone
else's code is needed.

| Package | From | Why |
|---|---|---|
| this repo's `assistant/` and `tranad-score/` | the tag, with `--release`; editable from the clone otherwise | the server and the TranAD scorer |
| `mu2e-dqm[hist,evaluate]` | [Mu2e/DQM](https://github.com/Mu2e/DQM) @ v2.2.0: v2.1.8 plus the TranAD evaluator | DQM database reader, histogram reading, evaluator API, `dqm.evaluate.tranad` |
| `mu2e-histcompare[vision]` | [Mu2e/mu2e-histcompare](https://github.com/Mu2e/mu2e-histcompare) @ v1.0.0 | the histogram methods: KS, vision LLM, HYDRA |
| `mikey` | [Mu2e/aitools](https://github.com/Mu2e/aitools/tree/main/mcp/mikey), `main` | the bearer-token check the Mu2e MCP servers share; required to serve `--http` (`MIKEY_KEYS_FILE`), unused by stdio |
| `mu2e_tranad` | [Mu2e/mu2e-tranad](https://github.com/Mu2e/mu2e-tranad) @ v1.0.0 | TranAD evaluation (`--tranad`) |
| `mcp`, `torch` (CPU), ... | PyPI | |

Each git source can be overridden with an environment variable (`DQM_SPEC`,
`MU2E_HISTCOMPARE_SPEC`, `MIKEY_SPEC`, `MU2E_TRANAD_SPEC`, and with `--release`
`DQM_ASSISTANT_REPO`), set to another ref or to a path to a local clone — which is how you
deploy a branch for testing. The defaults pin the releases dqm-assistant was tested with,
except mikey, which tracks `aitools` main as it does for every other MCP that uses it; pinning
it here alone would leave this server on an old verifier when a fix lands for all of them. The
TranAD model itself is a copy of ANL's anldq implementation kept inside mu2e_tranad, so the
private ANL repository is not needed. See the header of `install.sh`.

**Versions.** Every package above takes its version from its repository's nearest git tag
(`setuptools_scm`), so what `pip list` reports is the release that was installed and releasing
is `git tag`. A test install off a branch says so: `1.0.1.dev6+g<sha>` is six commits past
v1.0.0. `get_server_info` reports this repository's version, and the assistant's share of it is
part of the provenance fingerprint — a new release makes stored assessments stale and
`assess_run` recomputes them.

Also needed:
- **A harness**: hep-genesis from [Mu2e/aitools](https://github.com/Mu2e/aitools)
  (`harness/hep-genesis`). Using it from a browser: [WEB_UI.md](WEB_UI.md). The command
  line and the `servers.json` entry: [assistant/README.md](assistant/README.md#in-hep-genesis-mu2e-aitools-harness).
  Keeping conclusions in agentlog: [assistant/README.md](assistant/README.md#with-agentlog-keeping-the-conclusions).
- **Data** outside the repo: the config, a trained TranAD model (a mu2e_tranad bundle),
  the histogram cache and the store. For the service, a fixed area of its account; for a test
  instance, `/exp/mu2e/data/users/$USER/dqm-assistant/` by default.
- **Access** to the Mu2e DQM database (Query Engine) and, for KS, the DQM histogram files
  on /pnfs.


## Layers

```
 User: "what's going on with run 125846?"
        │
 ┌──────▼──────────────────────────────┐
 │ HARNESS / ORCHESTRATOR              │  hep-genesis (aitools harness); Claude Code also tested
 │  - runs the LLM conversation loop   │
 │  - starts and connects MCP servers  │
 │  - loads skill files (instructions) │
 └──────┬──────────────────────────────┘
        │ MCP protocol (JSON over stdio)
 ┌──────▼──────────────────────────────┐
 │ dqm-assistant  (MCP server)         │  interpretation layer
 │  - groups findings, finds onset,    │
 │    classifies (expected/persistent/ │
 │    new/reference or method artefact)│
 │  - corroborates across methods      │
 │  - remembers past runs (store)      │
 └──────┬──────────────────────────────┘
        │ Python calls (detector plugins)
 ┌──────▼──────────────────────────────┐
 │ Detectors: ks, vision, hydra        │  "is this run anomalous, by method X?"
 │ (mu2e-histcompare), tranad          │
 │ (tranad-score), dqm_alarms (limits, │
 │ tranad)                             │
 │ remote (any dqm-method-scores/1)    │
 └──────┬──────────────────────────────┘
        │
   Mu2e DQM database + histogram files on /pnfs
```

## Terms

**MCP (Model Context Protocol).** A standard way to expose tools to an LLM. An MCP server is an
ordinary program. It lists its tools with their arguments and descriptions, and answers each call
with JSON. It does no LLM reasoning itself. dqm-assistant is a Python MCP server. The harness
starts it as a subprocess and talks to it over stdin/stdout, so the server must never print
anything else to stdout.

**Harness.** The program that runs the agent. It sends the question to the LLM. When the LLM asks
for a tool call (for example `assess_run(125846)`), the harness forwards the call to the right MCP
server and feeds the result back. It repeats this until the LLM gives a final answer. The harness
also decides which MCP servers and instructions the LLM has.
- **HEP Genesis** is the harness, installed through Mu2e's aitools (`aitools/harness/hep-genesis`, which pins Mu2e/hep-genesis-agent). See assistant/README.md for the setup. It is domain-neutral, so Mu2e-specific code does not go
  into its core. Mu2e plugs in only through its own MCP server and a skill file.
- **Headless Claude Code** was used for testing, with `--mcp-config` pointing at dqm-assistant and
  `--append-system-prompt` loading the skill.

**Orchestrator.** In practice the same thing as the harness. The word stresses that it can
coordinate several MCP servers at once, for example dqm-assistant together with a runs database.

**Skill file** (`assistant/skills/mu2e-dqm.md`). Instructions for the LLM on how to use the
tools well. For example: call `assess_run` first, then report the verdict and the issue groups.
It is written for the LLM, not executed as code. The server sends its body as its MCP instructions at initialize, so every harness gets it without extra setup.

**Detector / method.** Something that judges a run and returns `Finding`s, each with a
`MethodCard` describing the method and its known false-alarm modes. Detectors are plugins, so the
assistant is method-agnostic.

## dqm-assistant tools

| Tool | Purpose |
|---|---|
| `assess_run(run)` | Full assessment of a run: verdict plus grouped, classified issues. The usual first call. |
| `get_findings(run, method=)` | The raw findings for a run, optionally limited to one method. |
| `compare(run, item, method=)` | Compares one item (for example a histogram) with its reference. |
| `history(item, run_min, run_max)` | How an item behaved over a range of runs. Used for onset and persistence. |
| `list_flagged(since_run=, cls=)` | Runs flagged so far, optionally by class. |
| `list_methods()` | The detectors configured for a subsystem. |
| `get_reference(run)` | The reference run used for a given run. |
| `plot_histogram(run, item)` | Picture of one histogram with the reference overlaid. |
| `plot_run(run)` | One picture of everything flagged in a run's report. |
| `plot_metric(metric, run_min, run_max)` | Timeline of one DQM metric over a run range. |
| `list_histograms(contains=)` | Histogram paths, to turn a shifter's words into an `item`. |
| `get_server_info()` | Which instance this is: version, transport, auth, and the config, store and references it runs on. |

## Why it is split this way

- **Detectors** answer a narrow question with a score. They know nothing about other runs or other
  methods. tranad-score is kept separate so the scoring service and its torch dependency can live
  elsewhere, for example behind `mu2e_tranad`.
- **dqm-assistant** holds the domain logic that should not depend on an LLM: memory across runs,
  onset detection, run-type context, false-alarm modes, and cross-method corroboration. Its output
  is deterministic and covered by tests.
- **The LLM and harness** handle the conversation: they turn questions into tool calls, chain
  follow-ups (`history`, `compare`, ...) and write the explanation.

Because the interface is MCP, the same server works with Genesis, Claude Code, or any other
MCP-capable client.

dqm-assistant can optionally call an LLM itself to write report text (`assistant/dqm_assistant/llm.py`).
Run it with `--no-llm` to leave all reasoning to the harness's LLM. The Claude Code test did this.

## Further reading

- `assistant/README.md`: package layout, running the server, writing a detector, hep-genesis setup.
- `assistant/DESIGN.md`: the full L1/L2/L3 design.
- `assistant/PLAN_hists_refs.md`: plan for histogram sources and references.
- `method-scores/SCHEMA.md`: the method output contract.
- `tranad-score/README.md`: the TranAD scoring CLI.

## Methods behind dqm-assistant

The agent talks only to dqm-assistant. No method is exposed to the agent directly, because
raw scores skip the layer that knows each method's false alarms, the onset and the
corroboration. What every method shares is the `Finding` + `MethodCard` interface, not a
transport:

| How a method's result arrives | Used for | Why |
|---|---|---|
| in-process detector | KS, vision, HYDRA (from mu2e-histcompare) | the histogram methods; vision needs the LLM gateway, HYDRA torch and its models |
| DQM database (`dqm_alarms`) | limits, tranad | already computed by the DQM driver |
| `remote` detector reading [dqm-method-scores/1](method-scores/SCHEMA.md) by command, HTTP or file | TranAD (tranad-score) | own env (torch), model files, possibly a GPU |

A method that emits the schema needs only a config entry and a card, with no new code in
dqm-assistant. The long-term route is for methods to write their results to the DQM
database, so dqm-assistant reads them all the same way.
