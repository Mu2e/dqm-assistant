"""dqm-assistant as an MCP server: what an orchestrator (Genesis, Claude, ...) sees.

    python -m dqm_assistant.server --config config.yaml           # stdio (Genesis local)
    python -m dqm_assistant.server --config config.yaml --http    # port 8011, this server's
                                                                  # registry assignment
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import logging
import os
import sys

import anyio.to_thread
from pathlib import Path
from typing import Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

from dqm_assistant.service import Service

LOG = logging.getLogger("dqm_assistant.server")

INSTRUCTIONS = """Data-quality assessment of Mu2e runs. Start with assess_run: it returns a stored
report (verdict GOOD / BAD / NEEDS-EXPERT, issue groups with class and evidence, what was not
checked). Drill into get_findings or history only when asked or when confidence is low.
Class meanings: new, persistent, reference_artefact (suspect the reference, not the run),
method_artefact (one method in a known false-alarm mode), expected (explained by run type).
This service suggests; it never sets a good-run flag."""

SKILL = Path(__file__).resolve().parents[1] / "skills" / "mu2e-dqm.md"


def _instructions() -> str:
    """The skill file's body (frontmatter dropped), so every MCP client gets the same guidance
    at initialize -- hep-genesis passes server instructions to the model. Falls back to the
    short text above if the file is missing."""
    try:
        text = SKILL.read_text()
    except OSError:
        return INSTRUCTIONS
    if text.startswith("---"):
        text = text.split("---", 2)[2]
    return text.strip() or INSTRUCTIONS


_AUTH_OFF_BECAUSE: Optional[str] = None


def _auth_kwargs() -> dict:
    """mikey bearer-token auth, the way every HTTP MCP in aitools turns it on.

    `build_auth_kwargs()` reads MIKEY_KEYS_FILE and returns {} when it is unset,
    so auth is off unless the environment asks for it -- and it has to be an
    environment variable rather than a flag, because MCPServer is built here at
    import time, before argparse runs. main() refuses to serve HTTP without it
    and says which of the reasons below applied.

    Stdio is unaffected either way: there is no Authorization header on a pipe,
    and the trust boundary is simply who may run the process.

    The path is checked here rather than handed straight to mikey because
    KeyStore CREATES an empty keys file when the path does not exist (so that
    `mikey add` can bootstrap one). For a server that would mean starting with
    auth enabled and not one valid key -- every request 401, and nothing saying
    the path was a typo.
    """
    global _AUTH_OFF_BECAUSE
    path = os.environ.get("MIKEY_KEYS_FILE")
    if not path:
        _AUTH_OFF_BECAUSE = "MIKEY_KEYS_FILE is not set"
        return {}
    if not Path(path).is_file():
        _AUTH_OFF_BECAUSE = (f"MIKEY_KEYS_FILE={path} does not exist (not created here on "
                             "purpose: an empty keys file would 401 every request)")
        return {}
    try:
        from mikey import build_auth_kwargs
    except ImportError as e:
        _AUTH_OFF_BECAUSE = f"the mikey package is not installed ({e})"
        return {}
    return build_auth_kwargs()


# --- The thread budget ------------------------------------------------------------------
# This runs on a service host of a few cores, not a batch node, and two things multiply there
# while only one of them was bounded.
#
# max_concurrent_assessments (Service) bounds how many assess_run calls COMPUTE at once, but
# each of those is itself parallel, and torch gives every CALLING thread its own intra-op team
# of torch.get_num_threads() workers -- which defaults to the core count. Measured on a 4-core
# host: one torch caller takes the process from 4 OS threads to 8, two callers to 12, four to
# 20. So two concurrent assessments with the in-process tranad detector run ~8 compute threads
# on 4 cores, and that measured slower than giving each of them 2 (0.14 s against 0.10 s for
# the same work). numpy/OpenBLAS does NOT behave this way -- it shares one pool across callers
# (four callers, 8 threads total) -- so this is specific to torch.
_THREAD_LIMIT: Optional[int] = None          # set by main(), read by _lifespan() in the loop


def _bound_torch_threads(max_concurrent: int) -> int:
    """Divide the cores between the assessment slots instead of promising all of them to each.
    Returns the per-slot share (also when there is no torch, for the log line)."""
    cores = len(os.sched_getaffinity(0))
    per_slot = max(1, cores // max(1, max_concurrent))
    try:
        import torch
    except ImportError:
        return per_slot              # no --tranad/--hydra in this venv: nothing to bound
    torch.set_num_threads(per_slot)
    LOG.info("torch intra-op threads: %d (%d cores / %d assessment slot(s))",
             per_slot, cores, max_concurrent)
    # Inter-op threads are left alone on purpose: set_num_interop_threads raises once the pool
    # exists, and inter-op parallelism is not where the per-caller teams come from.
    return per_slot


def _torch_threads() -> Optional[int]:
    """What torch is actually set to, or None when this venv has no torch. Read from torch
    rather than recomputed, so get_server_info reports the real value."""
    torch = sys.modules.get("torch")
    return torch.get_num_threads() if torch is not None else None


def _thread_limit(max_concurrent: int) -> int:
    """How many tool calls may occupy a worker thread at once.

    Room for calls waiting on I/O -- histogram reads from /pnfs, the LLM gateway -- without
    letting the cheap tools run 40 wide, and never tighter than the assessment slots plus
    headroom, or an assessment could fail to get a thread at all.
    """
    return max(2 * len(os.sched_getaffinity(0)), max_concurrent + 2)


@contextlib.asynccontextmanager
async def _lifespan(_server):
    """Bound the SDK's worker-thread pool, which is the only limit on every tool but assess_run.

    mcp runs each sync tool function through anyio.to_thread.run_sync without passing a limiter
    (utilities/func_metadata.py), so they all share anyio's default one: 40 threads. assess_run
    is bounded by max_concurrent_assessments on top of that, but compare, history and the three
    plot_* tools are not -- 40 concurrent histogram reads and matplotlib figures is unbounded
    memory on a service host, and well past the width that buys anything on a few cores.

    It has to happen here: the default limiter is an anyio RunVar, so it does not exist until
    the event loop does, and main() runs before that.
    """
    if _THREAD_LIMIT:
        limiter = anyio.to_thread.current_default_thread_limiter()
        was = limiter.total_tokens
        limiter.total_tokens = _THREAD_LIMIT
        LOG.info("worker-thread limit: %d concurrent tool calls (SDK default was %g)",
                 _THREAD_LIMIT, was)
    yield


mcp = MCPServer("dqm-assistant", instructions=_instructions(), lifespan=_lifespan,
                **_auth_kwargs())
_svc: Optional[Service] = None


def svc() -> Service:
    assert _svc is not None, "server not configured"
    return _svc


def _caller() -> str:
    """The mikey key name behind this call, for the log.

    Not access control: the store is shared and every caller sees all of it.
    It is there so an expensive call -- a refresh, or an on-demand vision
    comparison -- can be attributed afterwards. "-" under stdio, where there is
    no token and the process owner is the answer.
    """
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token
        token = get_access_token()
    except Exception:                        # noqa: BLE001 - no auth context at all
        return "-"
    return getattr(token, "client_id", None) or "-" if token else "-"


def _wrap(fn):
    """Turn an exception into a ToolError carrying a readable message.

    The SDK reports any non-ToolError exception to the caller as a bare
    "Error executing tool <name>" and keeps the text to itself. That text is
    the whole point of the guards underneath -- "method 'vision' not enabled
    for CRV", "no such subsystem 'CRVV'; this instance has CRV", the list of
    known metrics a wrong metric name comes back with, and the message
    assess_run raises when every assessment slot is busy. Each one tells the
    model what to pass or do instead, and each one was arriving as that single
    useless sentence. ToolError is the SDK's channel for an anticipated
    failure and its message does reach the caller; the three plot tools were
    already using it, and dqm-mcp, memory-mcp and agentlog-mcp all do this.

    ValueError is the bad-argument case and is labelled as such. Anything else
    is logged here with its traceback, because the caller gets one line and an
    unanticipated failure in a minutes-long assessment is worth having
    server-side.
    """

    @functools.wraps(fn)
    def inner(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except ToolError:
            raise
        except ValueError as e:
            raise ToolError(f"bad_request: {e}") from e
        except Exception as e:  # noqa: BLE001 -- deliberately broad, see docstring
            LOG.exception("dqm-assistant tool %s failed", fn.__name__)
            raise ToolError(f"tool_failed: {type(e).__name__}: {e}") from e

    return inner


@mcp.tool()
@_wrap
def assess_run(run: int, subsystem: str = "CRV", refresh: bool = False) -> dict:
    """What's going on with this run? Returns the stored run report, computing it if needed
    (minutes if a vision detector is enabled). refresh=True recomputes."""
    # Logged because it is the expensive one, and in production the store it
    # writes is shared: a refresh replaces what other callers are reading.
    LOG.info("%s: assess_run(run=%s, subsystem=%s, refresh=%s)", _caller(), run, subsystem, refresh)
    return svc().assess_run(run, subsystem, refresh)


@mcp.tool()
@_wrap
def get_findings(run: int, subsystem: str = "CRV", method: Optional[str] = None) -> list:
    """The raw per-method findings behind a report (flag, score, reference, locus, evidence)."""
    return svc().get_findings(run, subsystem, method)


@mcp.tool()
@_wrap
def compare(run: int, item: str, subsystem: str = "CRV", method: str = "ks") -> list:
    """Run one method on one histogram/metric of one run, now, against the run's reference.
    Also the only way to run an on-demand method (list_methods: on_demand true), e.g. vision."""
    # An on-demand method is a deliberate, sometimes paid call (vision is one LLM
    # request per histogram), so it gets the same attribution as a refresh.
    LOG.info("%s: compare(run=%s, item=%s, subsystem=%s, method=%s)",
             _caller(), run, item, subsystem, method)
    return svc().compare(run, item, subsystem, method)


@mcp.tool()
@_wrap
def history(item: str, run_min: int, run_max: int, subsystem: str = "CRV",
            method: Optional[str] = None) -> list:
    """Flag and score of one item over a run range, from stored assessments ("since when?").
    Rows with stale: true were made with an older method setup; assess_run(run) refreshes one."""
    return svc().history(item, subsystem, run_min, run_max, method)


@mcp.tool()
@_wrap
def list_flagged(subsystem: str = "CRV", since_run: int = 0, cls: Optional[str] = None) -> list:
    """Runs whose stored report is not GOOD, optionally only groups of one class (e.g. 'new').
    stale: true means the report predates the current methods; assess_run(run) refreshes it."""
    return svc().list_flagged(subsystem, since_run, cls)


@mcp.tool()
@_wrap
def list_methods(subsystem: str = "CRV") -> list:
    """Method cards of the enabled detectors: what each compares and how it is known to fail.
    on_demand true: not part of assess_run; run it with compare(run, item, method=...)."""
    return svc().list_methods(subsystem)


@mcp.tool()
@_wrap
def get_reference(run: int, subsystem: str = "CRV") -> Optional[dict]:
    """The reference this run is judged against, or null if none applies. By default the golden
    file declared in the DQM database (dqm.golden, newest declaration covering the run; origin
    "golden", file in `files`); a run is never judged against itself."""
    return svc().get_reference(run, subsystem)



# ---------------------------------------------------------------- images
# Each returns a caption (text) and a PNG (MCP ImageContent). Genesis shows the PNG as a figure;
# the askmu2e Slack bot gives it to a vision model and can post it with slack__show_image.
# The caption says what is drawn, for a model that cannot see images.

def _image(make):
    """[caption, PNG]. The try/except that used to be here is now _wrap, which every tool
    carries: a wrong name or run still comes back as a readable error (ToolError), so the model
    sees e.g. the list of known metrics instead of "Error executing tool"."""
    caption, png = make()
    return [caption, Image(data=png, format="png")]


@mcp.tool()
@_wrap
def plot_histogram(run: int, item: str, subsystem: str = "CRV", reference: bool = True,
                   logy: bool = False) -> list:
    """Picture of one DQM histogram of a run (all subruns summed), with the golden reference
    overlaid in grey and scaled to the same area so the shapes can be compared. `item` is a
    histogram path such as crvDigiDQM/crvDigisPerChannel -- any histogram in the DQM file, not
    only the assessed ones (list_histograms gives the names). Use it when the user wants to SEE
    a plot; for a verdict use assess_run or compare."""
    from dqm_assistant import images
    return _image(lambda: images.histogram_png(svc(), run, item, subsystem, reference, logy))


@mcp.tool()
@_wrap
def plot_run(run: int, subsystem: str = "CRV", include_artefacts: bool = False) -> list:
    """One picture of everything that matters in a run's report: each flagged histogram (new,
    persistent or reference_artefact groups; method artefacts only with include_artefacts) as a
    panel with the golden reference overlaid. Assesses the run first if needed. At most 6
    panels. The quickest thing to show a shifter for "what is wrong with run N?"."""
    from dqm_assistant import images
    return _image(lambda: images.run_png(svc(), run, subsystem, include_artefacts=include_artefacts))


@mcp.tool()
@_wrap
def plot_metric(metric: str, run_min: int, run_max: int, subsystem: str = "CRV") -> list:
    """Timeline of one DQM metric (dqm.numbers) over a run range, one point per subrun, with the
    limits band if one is declared. `metric` is subgroup/namex as TranAD findings name it, e.g.
    crvCoincidencesClusters/CCR1 or h2_channels/nzero; a wrong name returns the list of known
    ones. For "since when?" and trends."""
    from dqm_assistant import images
    return _image(lambda: images.metric_png(svc(), metric, run_min, run_max, subsystem))


@mcp.tool()
@_wrap
def list_histograms(subsystem: str = "CRV", contains: str = "", run: Optional[int] = None) -> list:
    """Histogram paths in the subsystem's DQM files (a run's first file, default the golden
    file), optionally only those containing `contains` (case-insensitive), e.g. "PEsMPV" or
    "sector". Use it to turn a shifter's words into an item for plot_histogram or compare."""
    s = svc()
    sub = s.sub(subsystem)
    hs = s.hists(sub)
    if run is None:
        ref = s.golden.select(sub.sid, sub.source_version, 999999) if s.golden else None   # the one in force now
        files = ref.files if ref else None
        names = hs.list_items(files) if files else []
        if not names:
            raise ValueError("no golden file to list; pass a run")
    else:
        names = hs.list_items(run)
    c = contains.lower()
    return [n for n in names if c in n.lower()]


# ---------------------------------------------------------------- about this instance

_TRANSPORT: Optional[str] = None            # set by main(); None when imported, as in the tests


def _server_version() -> str:
    """The installed distribution's version, which is what an operator can match against a
    release directory. setuptools_scm derives it from the repository's git tags, and
    dqm_assistant.__version__ now reads the same number -- it is part of the provenance
    fingerprint, so a release invalidates every stored report."""
    try:
        import importlib.metadata
        return importlib.metadata.version("dqm-assistant")
    except Exception:                        # noqa: BLE001 - a raw checkout, never installed
        return "unknown (not installed as a package)"


@mcp.tool()
@_wrap
def get_server_info() -> dict:
    """Which dqm-assistant this is and what it is working on: version, transport, auth, and the
    config, store, references and subsystems of this process. Under HTTP one service owns one
    store that every caller shares, so `store` is the answer to "whose assessments am I
    reading, and where would a refresh land"."""
    from dqm_assistant import __version__ as assistant_version
    from dqm_assistant.provenance import PACKAGES, _package
    s = svc()
    return {
        "name": "dqm-assistant",
        "version": _server_version(),
        # Not read-only: assess_run computes and stores. It suggests a verdict and
        # never sets a good-run flag -- the distinction the instructions open with.
        "read_only": False,
        "transport": _TRANSPORT or "unknown (not started through main)",
        "auth": "mikey" if mcp.settings.auth else f"disabled ({_AUTH_OFF_BECAUSE})",
        "config": s.config_path,
        "store": str(s.store.root),
        "cache": s.cache_dir or "(none: files are read from dataset_dir every time)",
        "references": s.references_path or "dqm.golden (the DQM database)",
        "llm": s.llm is not None,
        "dqm_reader": s.reader is not None,
        # The numbers behind "this took minutes" and "this gave up waiting": see assess_run.
        # cores/torch_threads/worker_threads are the thread budget this process is running
        # under, which is what to look at when assessments are slower than they should be.
        "limits": {"max_concurrent_assessments": s.max_concurrent_assessments,
                   "assess_timeout_seconds": s.assess_timeout_seconds,
                   "history_runs": s.history_runs,
                   "cores": len(os.sched_getaffinity(0)),
                   "torch_threads": _torch_threads(),
                   "worker_threads": _THREAD_LIMIT},
        # Part of the fingerprint: an upgrade here makes stored reports stale. Since the
        # version became the git tag this is the same string as `version` above; it is
        # kept as the field that says which number the fingerprint is built from.
        "assistant_version": assistant_version,
        "packages": {n: v for n in PACKAGES if (v := _package(n))},
        "subsystems": {
            name: {"sid": sub.sid, "source_version": sub.source_version,
                   "items": len(sub.items),
                   "methods": [d.method_id for d in sub.detectors],
                   "on_demand": [d.method_id for d in sub.on_demand]}
            for name, sub in s.subsystems.items()},
    }


def main(argv=None) -> None:
    global _svc, _TRANSPORT, _THREAD_LIMIT
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--http", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    # dqm-assistant's assignment in aitools' registry/config/ports.json, which is also what
    # dqm-assistant-install-unit.sh writes into the unit. One number, so an ad-hoc --http run
    # and the service agree about where this server lives.
    ap.add_argument("--port", type=int, default=8011)
    a = ap.parse_args(argv)

    # Nothing in this package configured logging, so every LOG.info in it -- the
    # store and cache a Service resolved, the assessor's and references' own
    # lines -- was being dropped. On stderr, which start-stdio.sh redirects to
    # the log file and systemd sends to the journal, so stdout stays clean for
    # MCP messages.
    logging.basicConfig(
        level=os.environ.get("DQM_ASSISTANT_LOG_LEVEL", "INFO"),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Over HTTP the port is reachable by anyone who can route to it, and a call
    # can cost minutes of CPU, LLM tokens, and a write to the shared store. So
    # auth is required, not optional -- the same rule memory-mcp and agentlog-mcp
    # apply, for the same reason. Checked before the Service is built so a
    # misconfigured unit fails in a second rather than after loading a model.
    if a.http and not mcp.settings.auth:
        print(f"FAILED: --http requires mikey bearer-token auth, and {_AUTH_OFF_BECAUSE}.\n"
              "  Point MIKEY_KEYS_FILE at the keys file of the account serving this MCP\n"
              "  (see aitools/mcp/mikey). Callers then send 'Authorization: Bearer <token>'.\n"
              "  Serving without it would leave an unauthenticated endpoint that spends\n"
              "  minutes of CPU per call and writes the shared store.", file=sys.stderr)
        sys.exit(1)

    _svc = Service(a.config, use_llm=not a.no_llm)

    # Both derived from max_concurrent_assessments, so editing that one config key keeps the
    # thread budget consistent instead of leaving a second number to remember. _THREAD_LIMIT is
    # applied by _lifespan once the event loop exists.
    _bound_torch_threads(_svc.max_concurrent_assessments)
    _THREAD_LIMIT = _thread_limit(_svc.max_concurrent_assessments)

    _TRANSPORT = "streamable-http" if a.http else "stdio"
    if a.http:
        LOG.info("serving streamable-http on %s:%s, auth=mikey (%s)",
                 a.host, a.port, os.environ.get("MIKEY_KEYS_FILE"))
        mcp.run("streamable-http", host=a.host, port=a.port)
    else:
        LOG.info("serving stdio, auth=n/a (%s)",
                 "token present but unused" if mcp.settings.auth else "no bearer token on a pipe")
        mcp.run("stdio")


if __name__ == "__main__":
    main()
