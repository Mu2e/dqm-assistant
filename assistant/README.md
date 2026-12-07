# dqm-assistant

A method-agnostic DQM run assessor behind MCP. An orchestrator (HEP Genesis, Claude, ...)
asks "what's going on with run X?"; this service runs whatever detectors are configured,
groups and classifies their findings, and returns one report. Design: [DESIGN.md](DESIGN.md);
histogram access and references: [PLAN_hists_refs.md](PLAN_hists_refs.md).

```
dqm_assistant/
  findings.py      Finding, MethodCard, Group, RunReport  -- the only L1 -> L2 interface
  detectors/       L1 plugins: base.py (contract + registry)
                     _hc.py         mu2e-histcompare Result -> Finding (shared by ks, vision, hydra)
                     ks.py          mu2e_histcompare.ks: KS against the reference (0.05 / 0.01)
                     remote.py      any method emitting dqm-method-scores/1 (command, http or file)
                     tranad.py      remote + TranAD's card; scoring lives in ../tranad-score
                     dqm_alarms.py  anything already in the DQM driver (tranad, limits)
                     vision.py      mu2e_histcompare.vision: vision LLM (needs LITELLM_API_KEY)
                     hydra.py       mu2e_histcompare.hydra: per-histogram CNN, no reference (torch)
  histsource.py    run -> dqm.files -> /pnfs path -> summed run histograms (cached)
  references.py    YAML reference registry; only `approved` entries are used
  context.py       RunContext: run type, period, reference, histogram access
  assessor.py      L2: gather -> group -> classify -> corroborate -> (LLM) -> report
  llm.py           LiteLLM gateway client for the L2 LLM pass (optional)
  store.py         findings + reports per run, JSON
  service.py       config wiring; the bodies of the MCP tools
  server.py        the MCP server (stdio or streamable-http)
skills/mu2e-dqm.md the Genesis skill: how an orchestrator should use these tools
skills/logging-dqm-assessments/  Genesis skill: read and file assessments in agentlog (aitools mcp/agentlog)
references.yaml    the registry (124228 is a *candidate* until a CRV expert approves it)
```

## Run

```bash
../install.sh --tranad                         # once: the venv in ../.venv (see ../README.md)
cp config.example.yaml /exp/mu2e/data/users/$USER/dqm-assistant/config.yaml   # adjust paths
PY=../.venv/bin/python
CFG=/exp/mu2e/data/users/$USER/dqm-assistant/config.yaml

$PY -m pytest -q tests                                             # offline: fake detectors
$PY -m dqm_assistant --config $CFG --no-llm replay 124189 124537 125846
./start-stdio.sh                                                   # stdio, for hep-genesis
MIKEY_KEYS_FILE=/path/to/keys \
  $PY -m dqm_assistant.server --config $CFG --http               # HTTP on 8011; --port to move it
```

A test instance on a host that already runs the service needs `--port` to avoid it: the
default is the one number this server is known by, not a second one reserved for testing.

### Auth: mikey, required for HTTP

Over HTTP the port is reachable by anyone who can route to it, and one call can cost minutes
of CPU, LLM tokens, and a write to the shared store — so a bearer token is required, the same
rule `memory-mcp` and `agentlog-mcp` apply. Auth comes from
[mikey](https://github.com/Mu2e/aitools/tree/main/mcp/mikey), which every Mu2e MCP shares,
and is switched on by pointing `MIKEY_KEYS_FILE` at the keys file of the account serving the
MCP:

```bash
mikey --keys-file /path/to/keys generate <username> --note "dqm-assistant"   # once per caller
MIKEY_KEYS_FILE=/path/to/keys $PY -m dqm_assistant.server --config $CFG --http
```

`--http` without it does not start:

```
FAILED: --http requires mikey bearer-token auth, and MIKEY_KEYS_FILE is not set.
```

Callers then send `Authorization: Bearer <token>`; without one, or with a token that is not in
the keys file, the endpoint answers 401. A client registers it the usual way:

```bash
claude mcp add --transport http --scope user dqm-assistant http://<host>:8011/mcp \
  --header "Authorization: Bearer <token>"
```

**stdio needs no token** and ignores the variable: there is no Authorization header on a pipe,
and the trust boundary is who may run the process. That keeps the test path as simple as it
was.

The key name is written to the log for `assess_run` and `compare` — the two calls that spend
real time or money — so an expensive recomputation can be attributed afterwards. It is not
access control: the store is shared, and every caller sees all of it.

### Which store: one per service (HTTP) or one per user (stdio)

The store (findings and reports) and the cache (summed histograms) live wherever
`store:`/`cache:` in the config point, and relative paths there resolve against the config
file — so **choosing the config path chooses the data**. The two ways of running want
different answers, and it is worth being deliberate about which is which.

| | stdio — testing | HTTP — production |
|---|---|---|
| config | `/exp/mu2e/data/users/$USER/dqm-assistant/config.yaml` (or `$DQM_ASSISTANT_CONFIG`) | one config in the service account's area, passed with `--config` |
| store, cache | beside that config, private to that user | one pair, absolute paths, on the service machine's disk, shared by every caller |
| who it serves | the one person who started it | everyone who can reach the port |
| config choices | that user's own | the service's, for everyone — there is no per-caller override |

**In production the conclusions are collaboration-wide.** Any caller's `assess_run` writes
the shared store, and `refresh=True` replaces a report someone else may just have read. That
is usually what you want — a run assessed once, by whoever asked first, and read by everybody
after — but it is a different thing from the private store a stdio user gets, so the server
logs the store and cache it resolved at startup (stderr, so the stdio log file or the
journal) and you can check which one an instance is actually using.

**Do not point a test stdio instance at the production store.** It is not that anything gets
corrupted — writes are atomic — but two things go wrong. The report fingerprint covers the
config, the methods and the installed packages, so a client configured even slightly
differently sees every production report as stale, recomputes it (minutes, and tokens with a
vision detector), and overwrites it with its own fingerprint; the service then does the same
back. And the per-run lock and the concurrency bound in `Service` are per process, so a
second process duplicates work the service is already doing. A test instance with its own
store — the default — has neither problem.

### How many threads: `max_concurrent_assessments` sets the budget

The MCP SDK runs every sync tool function in a worker thread, so tool calls overlap, and this
is a service host of a few cores rather than a batch node. Two things multiply there, and
`max_concurrent_assessments` (default 2) is the one number that bounds both — the server
derives the rest at startup, logs them, and reports them in `get_server_info` under `limits`
alongside `cores`:

| | bound | on 4 cores, 2 slots |
|---|---|---|
| assessments computing at once | `max_concurrent_assessments` (semaphore in `Service`) | 2 |
| torch intra-op threads | cores ÷ slots | 2 |
| tool calls holding a worker thread | max(2 × cores, slots + 2) | 8 |

The torch line is the one that is easy to miss. **torch gives every calling thread its own
intra-op team** of `torch.get_num_threads()` workers, and that defaults to the core count — so
it is per caller, not shared. Measured on a 4-core host, one torch caller takes the process
from 4 OS threads to 8, two to 12, four to 20; two assessments with the in-process `tranad`
detector then run about 8 compute threads on 4 cores, which timed slower than giving each of
them 2 (0.14 s against 0.10 s for the same work). numpy/OpenBLAS does **not** behave this way —
it shares one pool across callers — so the KS and histogram-summing path needed nothing.

The worker-thread cap matters because `assess_run` was the only tool bounded at all: `compare`,
`history` and the three `plot_*` tools inherit the SDK's default limiter, which is 40. Forty
concurrent histogram reads and matplotlib figures is unbounded memory, and far wider than
helps on a few cores. The cap stays above the assessment slots, so assessments cannot be
starved of threads by cheap calls.

A bigger machine needs only `max_concurrent_assessments` raised; a tranad or vision detector is
not cheap, so raise it only if the cores are there.

### Central install (aitools MCP layout)

Same layout as `aitools/mcp/dqm`: versioned releases, a `current` link, and a registry file
in the `mcpServers` format that `write_joint_registry.sh` and Cline-style clients read.

```bash
../install.sh --release /exp/mu2e/app/users/mu2epro/mcp/deploy/dqm-assistant 0.1.0 --group mu2e
```

The stdio entry point is `current/scripts/start_mcp.sh` (`--check` tests the imports).

#### As an HTTP service (port 8011)

One service, one config, one store — the production shape, registered in
[`aitools/mcp/registry/config/ports.json`](https://github.com/Mu2e/aitools/blob/main/mcp/registry/config/ports.json)
as `dqm-assistant` on **8011**, next to `dqm` (8001) … `agentlog` (8010):

```bash
mikey --keys-file <keys> generate <username> --note dqm-assistant      # per caller
<deploy-root>/current/scripts/dqm-assistant-install-unit.sh \
    --config /abs/path/to/the/service/config.yaml \
    --mikey-keys-file <keys> --port 8011
loginctl enable-linger                                                 # once per account
systemctl --user status dqm-assistant
journalctl --user -u dqm-assistant -f                                  # stderr goes here

# did it really come up?
<deploy-root>/current/venv/bin/python \
    <deploy-root>/current/scripts/smoke_test_http.py http://127.0.0.1:8011 --token <token>
```

`smoke_test_http.py` is the check worth running before telling anyone the service exists:
`systemctl status` only says the process is alive. It does the MCP handshake, confirms all
twelve tools are listed, and prints the `version`, `config`, `store` and `subsystems` from
`get_server_info` — which is how you see that the instance is serving the data you meant it to
and not a store left over from another config. It also sends one request with **no** token and
requires a 401 back: the server refuses to start `--http` without `MIKEY_KEYS_FILE`, but a keys
file that exists and is empty, or a unit whose `Environment=` line was lost in an edit, both
leave an open port, and one call on this one can cost minutes of CPU, LLM tokens and a write to
the shared store. Nothing expensive is called — only `get_server_info`.

The script renders a `systemd --user` unit into the release's own
`share/dqm-assistant.service` and `systemctl --user link`s it, so the unit content lives with
the code it starts and `~/.config` holds only a pointer — the same arrangement as
`aitools/mcp/{dqm,memory,agentlog}`. It is safe to re-run after a redeploy or a changed flag;
that picks up the new `ExecStart` but does not restart a running process.

It refuses rather than render a unit that cannot work, which covers the two mistakes that are
easy to make here: a missing mikey keys file (an empty one would 401 every request), and a
config, store or cache **inside the release tree** (a new release is a fresh copy with
`current` moved onto it, so the data would quietly stop being the data served). `--config` is
required and has no default: it is what decides which store this instance owns.

The unit also carries `UnsetEnvironment=PYTHONPATH`. A Mu2e login shell puts cvmfs
site-packages on `PYTHONPATH`, where an older `typing_extensions` shadows the venv's and
breaks `pydantic_core` — and so `mcp`, and so this server. systemd normally starts clean, but
an `EnvironmentFile` or a user manager started from a set-up shell can reintroduce it.
`aitools` solves the same problem in `sim-epochs/scripts/start_mcp.sh` with
`MCP_PYTHONPATH_MODE=isolated`.

Secrets stay out of the unit: `--env-file` takes anything that should not be in it, and the
LLM gateway key is read from the service account's `~/.litellm_key` without any of this.
`--no-llm` renders a server that cannot spend tokens whatever the config says.
`loginctl enable-linger` is needed once, so the service survives logout.

A release holds the code, never the data. `install.sh --release` rsyncs a fresh
`releases/<version>/` and moves `current`, excluding `var/` and `config.yaml` precisely so
that nothing a user made gets copied into a release — which also means a config or store
placed inside a release tree is orphaned by the next install. Put them outside it: for a
stdio user that is their own `/exp/mu2e/data/users/$USER/dqm-assistant/`, and for the HTTP
service a fixed area of the service account named by absolute `store:`/`cache:` paths.

#### Which port

**8011**, everywhere: it is dqm-assistant's assignment in the registry
(`aitools/mcp/registry/config/ports.json`), what the unit serves on, what
`dqm-assistant-install-unit.sh` defaults to, and the server's own `--port` default. One number
means a client, a unit and an ad-hoc `--http` run cannot disagree about where this server
lives, and nothing has to be kept in step by hand.

So a *test* instance on a host that already runs the service is the case that needs `--port`,
and it should get one well clear of the registry's range rather than another assigned server's.
`get_server_info` reports the config and store an instance resolved, which is how to tell which
one you have reached.

(The default was 8030 until this was made uniform, and 8010 until 2026-11-22 — which is
agentlog's port, so a client configured in that window may be pointed at the wrong server
entirely.)

### In hep-genesis (Mu2e aitools harness)

The harness is `aitools/harness/hep-genesis` (github.com/Mu2e/aitools). Install it per its
README; without node >= 20, `install.sh <dest> --no-ui` gives the CLI and automations. Then
add one entry to `/exp/mu2e/data/users/$USER/hep-genesis-data/servers.json` (or Servers ->
Add server in the web UI):

```json
{"name": "dqm-assistant", "transport": "stdio",
 "command": "/abs/path/dqm-assistant/assistant/start-stdio.sh"}
```

`start-stdio.sh` runs the server with `$MCP_PYTHON` if set, else the venv from `install.sh` (`$DQM_ASSISTANT_VENV`, default
`../.venv`), and reads
`/exp/mu2e/data/users/$USER/dqm-assistant/config.yaml` (or `$DQM_ASSISTANT_CONFIG`). The skill
(`skills/mu2e-dqm.md`, frontmatter dropped) is sent as the server's MCP instructions, so no
harness-side context file is needed. Replay recent runs first (`... replay <runs>`), or every
group comes out `new` for lack of history.

```bash
. /exp/mu2e/app/users/$USER/hep-genesis/current/env.sh
hep-genesis-agent --quick --project dqm-assistant --only-servers dqm-assistant,dqm,runs \
    --tool-timeout 600 --no-report "What is going on with run 125846?"
```

Always pass `--project`: without it a quick chat writes to `~/hep-genesis` (home quota),
whatever `HEP_PROJECTS_DIR` says.

For the browser UI (tmux, ssh tunnel, token), see [../WEB_UI.md](../WEB_UI.md).

### With agentlog (keeping the conclusions)

[agentlog](https://github.com/Mu2e/aitools/tree/main/mcp/agentlog) is the Mu2e logbook of
agent investigations. dqm-assistant works out what is wrong with a run; agentlog keeps what
was concluded, so the next person or agent can read it, and a human can correct it. Reports
there are **permanent and public**: nothing can edit or delete one, and a correction is a new
report linked to the old one. dqm-assistant itself never writes to agentlog: the agent does,
following the skill `skills/logging-dqm-assessments/SKILL.md`.

Two steps, both once:

1. **Connect the agentlog server.** It is a Mu2e server in the registry (port 8010 on
   mu2eaigpvm01, in `aitools/mcp/registry/config/ports.json`), and it needs your mikey token,
   which hep-genesis already uses for the other registry servers. Turn it on in the web UI
   under *Servers*, or add it to `registry_enabled` in
   `/exp/mu2e/data/users/$USER/hep-genesis-data/servers.json`:
   ```json
   "registry_enabled": { ..., "agentlog": true }
   ```
   Your reports are filed under the name of your mikey key; that name is the author, it is
   not a tool argument.

2. **Give hep-genesis the skill.** hep-genesis reads skills from its workspace,
   `$HEP_WORKSPACE_DIR/skills/*.md` (`/exp/mu2e/data/users/$USER/hep-genesis-data/workspace/skills`
   after `env.sh`), one Markdown file per skill, and the agent loads one with `load_skill`
   when its description matches the question. Link the skill there, so a `git pull` here
   updates it:
   ```bash
   ln -s /abs/path/dqm-assistant/assistant/skills/logging-dqm-assessments/SKILL.md \
         /exp/mu2e/data/users/$USER/hep-genesis-data/workspace/skills/logging-dqm-assessments.md
   ```
   (`aitools/harness/shared/link-skills.py` and its `skills.conf` are for the Claude Code and
   goose harnesses, not hep-genesis.)

3. **Make sure the model uses it.** In testing, gpt-oss did not load the skill on its own.
   `skills/logging-dqm-assessments/genesis-context.md` is a short section for hep-genesis's
   context file (`HEP_CONTEXT_FILE`), which goes into every chat's system prompt. Its heading
   is tagged `[agentlog]`, so it is only included when agentlog is connected. It tells the model to
   load the skill, to check agentlog before `assess_run`, and never to file without a yes. It
   also says agentlog is the one place the model may write, since Mu2e's context says
   the agent is read-only. Append it to Mu2e's context and point hep-genesis at the result:
   ```bash
   D=/exp/mu2e/data/users/$USER/hep-genesis-data
   cat /exp/mu2e/app/users/$USER/hep-genesis/current/site/context.md \
       /abs/path/dqm-assistant/assistant/skills/logging-dqm-assessments/genesis-context.md > $D/context.md
   echo "HEP_CONTEXT_FILE=$D/context.md" >> $D/.env      # once; the .env wins over env.sh
   ```
   The result is a copy: after updating hep-genesis/aitools, or editing the section, rerun the
   `cat` (not the `echo`).

Then add `agentlog` to the servers of a chat:

```bash
hep-genesis-agent --quick --project dqm-assistant --only-servers dqm-assistant,dqm,runs,agentlog \
    --tool-timeout 600 --no-report "What is going on with run 125846? Has anyone looked at it?"
```

The agent checks agentlog for earlier reports on the run, runs `assess_run`, and in a chat
**asks before filing** a report. Started by an automation (for example aitools'
`dqm-alarm` template, with `agentlog` added to its `action.servers`), it files without asking.
Read what was filed with `agentlog.list_reports(run=...)` or `get_report(id)`.

## Adding a method

```python
@register("my_method")
class MyDetector(Detector):
    card = MethodCard(name="my_method", compares="...", granularity="histogram",
                      needs_reference=True, false_alarms=("...",))
    def assess(self, ctx): return [Finding(...), ...]
```

then `- {type: my_method}` under the subsystem's `detectors:`. Nothing else changes.

A method that runs **outside** this env (its own dependencies, a service, a batch job) needs no
Python here at all. Have it emit [dqm-method-scores/1](../method-scores/SCHEMA.md) and
configure the generic `remote` detector with a card and one transport:

```yaml
- type: remote
  method: my_method
  card: {compares: "...", granularity: metric, needs_reference: false, false_alarms: ["..."]}
  command: [/path/env/bin/python, -m, my_method, --sid, "{sid}", "{run}"]   # or url: / path:
```

## Status (2026-11-18)

Skeleton. 12 offline tests pass. Real-data smoke test: KS + DQM alarms on 006-001 runs
124189, 124537, 125846 against 124228 (approved in a scratch registry for the test only):
the run -> files -> /pnfs -> summed histogram path works (about 1 minute for 3 runs, cached
after). KS fails PEr, logchi2, crvDigisPerChannel and h1_peakAdc for all three (p = 0 at these
statistics), so every run is BAD/persistent; no DQM alarms exist for sid 118. That is the
expected KS behaviour, and it shows the gap below.

Known gaps:
- Corroboration needs two methods on the *same* item. TranAD and limits judge metrics, KS
  judges histograms, so they never confirm or contradict each other. The vision detector (or
  HYDRA) on the same histograms is what turns "KS alone" into method_artefact (see the
  KS + HYDRA test below).
- KS gives no locus, so a dead block cannot be grouped by channel range. A per-half-block
  rate detector (as used to check the vision verdicts) would supply one.
- Run type is a config default until the runs MCP (token needed) is wired in.

### KS + HYDRA test (2026-11-25)

The histogram detectors now come from mu2e-histcompare; KS uses its thresholds for two
independent runs (0.05 / 0.01). HYDRA variant C (mu2e-hydra run `real-006-001-C`, models now in `/exp/mu2e/data/users/sophie/dqm-assistant/models/hydra-006-001-C`:
PEr, logchi2, crvDigisPerChannel, h1_peakAdc; no model for errorBits or activeFebCount, so
those are UNSURE), against reference 124228:

| run | KS (6 histograms) | HYDRA (4 with a model) | verdict |
|---|---|---|---|
| 125846 (dead channel blocks) | 4 BAD (p = 0) | logchi2, crvDigisPerChannel BAD | BAD: those two are `new`, confirmed by both; PEr, h1_peakAdc are KS-only `method_artefact` |
| 124203 (clean) | 4 BAD (p = 0) | all GOOD | GOOD: every KS flag is a `method_artefact` |

At these statistics the threshold change makes no difference (p = 0 either way); what
changes the verdict is a second method on the same histograms.

### KS + TranAD test (2026-11-18)

TranAD was retrained on 006-001 (sid 118; 9 metrics with full coverage, exported with
dqm.reader to the pipeline's CSV format because the pipeline's MCP fetch fails for this
source). Replay of 122834, 124189, 124193, 124537, 125846:

| run | KS (6 histograms) | TranAD |
|---|---|---|
| 122834 | not checked (outside reference validity) | outlier in 27/28 subruns; drift 15/28 |
| 124189 | 4 BAD | drift 15/92 |
| 124193 | 5 BAD | outlier in its one subrun |
| 124537 | 4 BAD | GOOD |
| 125846 | 4 BAD | GOOD (misses the dead channel blocks) |

Headless Claude, asked about 122834 and 125846, read both reports and pulled TranAD's
findings to report that KS and TranAD disagree on 125846. The rules do not see that
disagreement: KS judges histograms, TranAD judges metrics, so no item is shared.
