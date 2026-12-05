"""Offline checks for assess_run under the HTTP server's concurrency.

The MCP SDK runs tool functions in worker threads, so these are the situations
the stdio server never saw: two users on the same run, several users on
different runs, and a refresh arriving while a computation is already running.
A slow counting detector stands in for KS/vision -- what is asserted is how
many times the detectors ran, which is what the minutes and the tokens are
spent on.
"""

import textwrap
import threading
import time

import pytest

from dqm_assistant.detectors.base import Detector, register
from dqm_assistant.findings import BAD, Finding, MethodCard
from dqm_assistant.service import Service

SLOW = 0.25          # long enough that threads genuinely overlap, short enough for a test


class Counter:
    """How many times a detector ran, and the most that ran at the same time."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls = 0
        self.running = 0
        self.peak = 0

    def enter(self):
        with self.lock:
            self.calls += 1
            self.running += 1
            self.peak = max(self.peak, self.running)

    def leave(self):
        with self.lock:
            self.running -= 1


COUNTER = Counter()


@register("slow_fake")
class SlowFake(Detector):
    """Flags every item BAD, slowly, and records the overlap."""

    version = "1"
    card = MethodCard(name="slow_fake", compares="fake", granularity="histogram",
                      needs_reference=False)

    def assess(self, ctx):
        COUNTER.enter()
        try:
            time.sleep(SLOW)
            return [Finding(run=ctx.run, subsystem=ctx.subsystem, item=i, method="slow_fake",
                            method_version=self.version, flag=BAD) for i in self.items(ctx)]
        finally:
            COUNTER.leave()


def service(tmp_path, **cfg_extra) -> Service:
    (tmp_path / "refs.yaml").write_text(textwrap.dedent("""
        - {id: r, version: 2, source_version: "006-001", run_type: cosmics,
           valid_runs: [1, null], runs: [100], status: approved}
    """))
    extra = "".join(f"{k}: {v}\n" for k, v in cfg_extra.items())
    cfg = tmp_path / "c.yaml"
    cfg.write_text(textwrap.dedent(f"""
        store: {tmp_path}/store
        references: {tmp_path}/refs.yaml
        llm: false
        {extra}
        subsystems:
          CRV: {{sid: 118, source_version: "006-001", dataset_dir: /nonexistent,
                 items: [A], detectors: [{{type: slow_fake}}]}}
    """))
    return Service(str(cfg), use_llm=False, reader=False)


def call(fn, n):
    """Run fn() in n threads, return their results, re-raising the first error."""
    results, errors = [None] * n, []

    def one(i):
        try:
            results[i] = fn()
        except BaseException as e:            # noqa: BLE001 - reported below
            errors.append(e)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    if errors:
        raise errors[0]
    return results


@pytest.fixture(autouse=True)
def reset_counter():
    global COUNTER
    COUNTER = Counter()
    yield


def test_same_run_is_assessed_once_however_many_ask(tmp_path):
    """Six callers, one run: one computation, and everyone gets the same report."""
    svc = service(tmp_path)
    reports = call(lambda: svc.assess_run(200, "CRV"), 6)
    assert COUNTER.calls == 1, f"the detector ran {COUNTER.calls} times for one run"
    assert all(r["verdict"] == "BAD" for r in reports)
    assert {r["fingerprint"] for r in reports} == {svc.fingerprint("CRV")}


def test_a_refresh_arriving_mid_computation_does_not_recompute(tmp_path):
    """refresh=True means "do not serve me something stale", not "compute again
    even though an identical computation just finished"."""
    svc = service(tmp_path)
    call(lambda: svc.assess_run(201, "CRV", refresh=True), 4)
    assert COUNTER.calls == 1, f"the detector ran {COUNTER.calls} times for one refresh"


def test_a_later_refresh_does_recompute(tmp_path):
    """The point above must not have turned refresh into a no-op."""
    svc = service(tmp_path)
    svc.assess_run(202, "CRV")
    assert COUNTER.calls == 1
    svc.assess_run(202, "CRV", refresh=True)
    assert COUNTER.calls == 2


def test_concurrent_assessments_are_bounded(tmp_path):
    """Different runs do proceed in parallel, but no more than the configured
    number at a time -- a vision or torch detector is not cheap."""
    svc = service(tmp_path, max_concurrent_assessments=2)
    call(lambda: None, 1)                                    # warm the thread pool
    runs = [300, 301, 302, 303, 304, 305]
    threads = [threading.Thread(target=svc.assess_run, args=(r, "CRV")) for r in runs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert COUNTER.calls >= len(runs)                        # each run was assessed
    assert COUNTER.peak <= 2, f"{COUNTER.peak} assessments ran at once, limit was 2"


def test_one_at_a_time_still_works(tmp_path):
    svc = service(tmp_path, max_concurrent_assessments=1)
    call(lambda: svc.assess_run(400, "CRV"), 3)
    assert COUNTER.peak == 1


def test_reads_are_not_blocked_by_a_running_assessment(tmp_path):
    """A current report comes back while every assessment slot is occupied: the
    fast path takes no lock, so a busy server still answers about known runs."""
    svc = service(tmp_path, max_concurrent_assessments=1)
    svc.assess_run(500, "CRV")                               # 500 is now current
    slow = threading.Thread(target=svc.assess_run, args=(501, "CRV"))
    slow.start()
    try:
        time.sleep(SLOW / 5)                                 # 501 is now in the slot
        started = time.monotonic()
        rep = svc.assess_run(500, "CRV")
        waited = time.monotonic() - started
        assert rep["verdict"] == "BAD"
        assert waited < SLOW, f"a cached read waited {waited:.2f}s for the assessment"
    finally:
        slow.join(timeout=60)


def test_timeout_is_reported_rather_than_waited_out(tmp_path):
    """A caller that cannot get in says so, instead of hanging a worker thread."""
    svc = service(tmp_path, max_concurrent_assessments=1)
    svc.assess_timeout_seconds = 0.01
    slow = threading.Thread(target=svc.assess_run, args=(600, "CRV"))
    slow.start()
    try:
        time.sleep(SLOW / 5)
        with pytest.raises(RuntimeError, match="already running|has been running"):
            svc.assess_run(601, "CRV")
    finally:
        slow.join(timeout=60)
