"""Wiring: config -> detectors, histogram source, references, store. Used by the MCP server and CLI."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml

from dqm_assistant import assessor
from dqm_assistant.context import RunContext, period_for
from dqm_assistant.detectors import build
from dqm_assistant.histsource import HistSource
from dqm_assistant.llm import maybe_llm
from dqm_assistant.provenance import fingerprint, provenance
from dqm_assistant.references import GoldenRegistry, Registry
from dqm_assistant.store import Store

LOG = logging.getLogger("dqm_assistant.service")


@dataclass
class Subsystem:
    name: str
    sid: int
    source_version: str
    dataset_dir: str
    items: List[str]
    mean: List[str]
    detectors: List[Any]                 # run by assess_run
    on_demand: List[Any]                 # `on_demand: true`: only through compare()
    periods: Optional[str] = None
    default_run_type: str = "cosmics"


class Service:
    def __init__(self, config_path: str, use_llm: bool = True, reader=None):
        cfg = yaml.safe_load(open(config_path))
        base = Path(config_path).resolve().parent
        # Kept so get_server_info can say which config, and so which store, this
        # process is actually running on -- the thing a caller of the shared HTTP
        # service cannot otherwise find out. Resolved, because a relative path is
        # read against a working directory the caller never sees.
        self.config_path = str(Path(config_path).resolve())
        here = lambda p: str(base / Path(p).expanduser()) if p else p   # relative to the config file
        self.store = Store(here(cfg["store"]))
        self.history_runs = cfg.get("history_runs", 10)
        # Concurrency, which only the HTTP server exercises: the MCP SDK runs tool
        # functions in worker threads, so several assess_run calls can be in flight
        # at once. See assess_run.
        self.max_concurrent_assessments = int(cfg.get("max_concurrent_assessments", 2))
        self.assess_timeout_seconds = float(cfg.get("assess_timeout_seconds", 900))
        self._assess_slots = threading.BoundedSemaphore(self.max_concurrent_assessments)
        self._assess_guard = threading.Lock()                     # guards the two dicts below
        self._assess_locks: Dict[Tuple[str, int], threading.Lock] = {}
        self._assess_completions: Dict[Tuple[str, int], int] = {}
        self.cache_dir = here(cfg.get("cache"))
        self.llm = maybe_llm(use_llm and cfg.get("llm", True))
        self.reader = reader if reader is not None else self._reader()
        # references: "golden" (default) = dqm.golden in the DQM database; else a YAML registry path
        refs = cfg.get("references", "golden")
        if refs == "golden":
            self.golden: Optional[GoldenRegistry] = GoldenRegistry(self.reader)
            self.registry, refs_path = None, None
        else:
            self.golden, refs_path = None, here(refs)
            self.registry = Registry.load(refs_path)
        self.references_path = refs_path            # None when references are dqm.golden
        self.provenance = {name: provenance(s, refs_path, self.llm is not None)
                           for name, s in cfg["subsystems"].items()}
        self._sids = {name: s["sid"] for name, s in cfg["subsystems"].items()}
        self.subsystems: Dict[str, Subsystem] = {}
        for name, s in cfg["subsystems"].items():
            routine, on_demand = [], []
            for spec in s["detectors"]:
                spec = dict(spec)
                (on_demand if spec.pop("on_demand", False) else routine).append(build(spec))
            self.subsystems[name] = Subsystem(
                name=name, sid=s["sid"], source_version=s["source_version"],
                dataset_dir=s["dataset_dir"], items=s["items"], mean=s.get("mean", []),
                detectors=routine, on_demand=on_demand, periods=here(s.get("periods")),
                default_run_type=s.get("default_run_type", "cosmics"))
        self._hists: Dict[str, HistSource] = {}

        # Said out loud because it decides whose data this instance is working on:
        # a stdio test instance has a store of its own, while the HTTP service's is
        # shared by every caller. Logging goes to stderr -- the stdio log file or
        # the journal -- so stdout stays clean for MCP messages.
        LOG.info("config %s: store %s, cache %s, references %s",
                 config_path, self.store.root, self.cache_dir or "(none)",
                 refs_path or "dqm.golden")

    @staticmethod
    def _reader():
        try:
            from dqm.reader import DqmReader
            return DqmReader()
        except Exception:
            return None

    def hists(self, sub: Subsystem) -> HistSource:
        if sub.name not in self._hists:
            self._hists[sub.name] = HistSource(sub.sid, sub.dataset_dir, sub.items, sub.mean,
                                               reader=self.reader, cache_dir=self.cache_dir)
        return self._hists[sub.name]

    def run_type(self, run: int, sub: Subsystem) -> str:
        # TODO: ask the runs MCP (get_run) once we have its token; until then the default
        return sub.default_run_type

    def context(self, run: int, subsystem: str, items: Optional[List[str]] = None) -> RunContext:
        sub = self.sub(subsystem)
        rt, period = self.run_type(run, sub), period_for(run, sub.periods)
        return RunContext(run=run, subsystem=subsystem, sid=sub.sid, source_version=sub.source_version,
                          items=items or sub.items, hists=self.hists(sub), run_type=rt, period=period,
                          reference=self.reference(run, sub, rt, period), reader=self.reader)

    def reference(self, run: int, sub: Subsystem, run_type: str = "any", period=None):
        if self.golden is not None:
            return self.golden.select(sub.sid, sub.source_version, run)
        return self.registry.select(sub.source_version, run, run_type, period)

    def sub(self, subsystem: str) -> Subsystem:
        """The configured subsystem, or a ValueError naming the ones that exist.

        Every tool takes `subsystem` as a free-text string, and the bare dict lookup
        this replaces raised a KeyError whose entire message was the bad name in
        quotes. Once an MCP server has flattened that into one line, it tells the
        caller nothing about what to pass instead."""
        try:
            return self.subsystems[subsystem]
        except KeyError:
            raise ValueError(f"no such subsystem {subsystem!r}; this instance has "
                             f"{', '.join(sorted(self.subsystems)) or '(none)'}") from None

    def fingerprint(self, subsystem: str) -> str:
        """Of the config, methods, packages and references. With golden references the source's
        declarations are part of it, so a newly committed golden file makes old reports stale."""
        self.sub(subsystem)                     # a bad name here too, before three KeyErrors
        prov = self.provenance[subsystem]
        if self.golden is not None:
            prov = {**prov, "golden": self.golden.declarations(self._sids[subsystem])}
        return fingerprint(prov)

    # ---------------------------------------------------------------- the tool bodies
    def is_current(self, subsystem: str, run: int, kind: str = "reports") -> bool:
        """Was the stored result produced by the current config, methods and packages?"""
        fp = self.fingerprint(subsystem)
        if kind == "findings":
            return self.store.findings_fingerprint(subsystem, run) == fp
        rep = self.store.report(subsystem, run)
        return rep is not None and rep.get("fingerprint") == fp

    def _refresh_history(self, run: int, subsystem: str) -> None:
        """Recompute stale findings of the runs used as history, so that new / persistent is
        judged with the same methods as `run`. Findings do not depend on history."""
        sub, fp = self.sub(subsystem), self.fingerprint(subsystem)
        for r, _ in self.store.previous(subsystem, run, self.history_runs):
            if not self.is_current(subsystem, r, "findings"):
                findings, _, _ = assessor.gather(sub.detectors, self.context(r, subsystem))
                self.store.save_findings(subsystem, r, findings, fp)

    def assess_run(self, run: int, subsystem: str, refresh: bool = False) -> dict:
        """The stored report if it is current, else a fresh one (stale reports are never served).

        One assessment of a run at a time, and at most max_concurrent_assessments
        of them at once. Both matter only under the HTTP server, where the MCP SDK
        runs tool functions in worker threads: without them, two users asking
        about the same run both spend the minutes (and, with a vision detector,
        the tokens) to compute the same answer, and a handful of users at once can
        have the machine running a dozen assessments.

        Serving a current report needs neither, so the fast path below takes no
        lock at all -- reads stay concurrent however many assessments are running.

        Not a guard against a second PROCESS: `python -m dqm_assistant replay`
        alongside the server can still duplicate work. It cannot corrupt
        anything (see dqm_assistant.atomic), and a replay is a deliberate,
        coordinated act, so this stops short of a lock file.
        """
        if not refresh and self.is_current(subsystem, run):
            return self.store.report(subsystem, run)

        key = (subsystem, run)
        with self._assess_guard:
            # One lock per run, kept for the life of the process: a few hundred
            # bytes each, and only for runs actually assessed here.
            lock = self._assess_locks.setdefault(key, threading.Lock())
            completions = self._assess_completions.get(key, 0)

        if not lock.acquire(timeout=self.assess_timeout_seconds):
            raise RuntimeError(
                f"an assessment of {subsystem} run {run} has been running for over "
                f"{self.assess_timeout_seconds:g} s, so this call gave up rather than start a "
                "second one. Ask again shortly, or raise assess_timeout_seconds if "
                "assessments here really take that long.")
        try:
            # Whoever held the lock may have just computed what this call was
            # about to. With the same config their report is this call's answer,
            # and that holds for refresh=True too: a recomputation that finished
            # while we waited is as fresh as one started now, minutes cheaper.
            with self._assess_guard:
                finished_while_waiting = self._assess_completions.get(key, 0) != completions
            if (finished_while_waiting or not refresh) and self.is_current(subsystem, run):
                stored = self.store.report(subsystem, run)
                if stored is not None:
                    return stored
            return self._assess_now(run, subsystem, key)
        finally:
            lock.release()

    def _assess_now(self, run: int, subsystem: str, key: Tuple[str, int]) -> dict:
        """Compute, store and return one report. The caller holds the run's lock.

        The semaphore is taken here rather than around the whole of assess_run so
        that a call which only waits for someone else's result never occupies a
        slot. _refresh_history runs inside the slot and deliberately does NOT take
        the per-run locks of the neighbours it recomputes: two assessments of
        nearby runs would then acquire overlapping sets in opposite orders, which
        deadlocks. Recomputing a neighbour twice is wasteful but harmless -- the
        fingerprint is the same, so both write the same content, atomically.
        """
        if not self._assess_slots.acquire(timeout=self.assess_timeout_seconds):
            raise RuntimeError(
                f"{self.max_concurrent_assessments} assessment(s) are already running and none "
                f"finished within {self.assess_timeout_seconds:g} s, so this call gave up. "
                "max_concurrent_assessments bounds how many run at once; raise it only if the "
                "machine can take it (a vision or torch detector is not cheap).")
        try:
            sub, fp = self.sub(subsystem), self.fingerprint(subsystem)
            self._refresh_history(run, subsystem)
            ctx = self.context(run, subsystem)
            history = self.store.previous(subsystem, run, self.history_runs)
            report, findings = assessor.assess(ctx, sub.detectors, history, self.llm)
            self.store.save_findings(subsystem, run, findings, fp)
            d = {**report.to_dict(), "fingerprint": fp,
                 "assessed_with": {k: self.provenance[subsystem][k] for k in ("dqm_assistant", "packages")}}
            self.store.save_report(subsystem, run, d)
            with self._assess_guard:
                self._assess_completions[key] = self._assess_completions.get(key, 0) + 1
            return d
        finally:
            self._assess_slots.release()

    def get_findings(self, run: int, subsystem: str, method: Optional[str] = None) -> List[dict]:
        fs = self.store.findings(subsystem, run) if self.is_current(subsystem, run, "findings") else None
        if fs is None:
            self.assess_run(run, subsystem)
            fs = self.store.findings(subsystem, run) or []
        return [f.to_dict() for f in fs if method in (None, f.method)]

    def compare(self, run: int, item: str, subsystem: str, method: str = "ks") -> List[dict]:
        sub = self.sub(subsystem)
        ctx = self.context(run, subsystem, items=[item])
        dets = [d for d in sub.detectors + sub.on_demand if d.method_id == method]
        if not dets:
            raise ValueError(f"method {method!r} not enabled for {subsystem}")
        return [f.to_dict() for f in dets[0].assess(ctx)]

    def history(self, item: str, subsystem: str, run_min: int, run_max: int,
                method: Optional[str] = None) -> List[dict]:
        self.sub(subsystem)                     # else a typo is an empty list, not an error
        rows = []
        for r in self.store.runs(subsystem):
            if run_min <= r <= run_max:
                for f in self.store.findings(subsystem, r) or []:
                    if f.item == item and method in (None, f.method):
                        rows.append({"run": r, "method": f.method, "flag": f.flag, "score": f.score,
                                     "reference": f.reference,
                                     "stale": not self.is_current(subsystem, r, "findings")})
        return rows

    def list_flagged(self, subsystem: str, since_run: int = 0, cls: Optional[str] = None) -> List[dict]:
        self.sub(subsystem)                     # else a typo is an empty list, not an error
        out = []
        for r in self.store.runs(subsystem, "reports"):
            rep = self.store.report(subsystem, r)
            if r < since_run or rep["verdict"] == "GOOD":
                continue
            gs = [g for g in rep["groups"] if cls in (None, g["cls"])]
            if gs:
                out.append({"run": r, "verdict": rep["verdict"],
                            "stale": rep.get("fingerprint") != self.fingerprint(subsystem),
                            "groups": [{"name": g["name"] or g["key"], "cls": g["cls"]} for g in gs]})
        return out

    def list_methods(self, subsystem: str) -> List[dict]:
        sub = self.sub(subsystem)
        return ([{**d.card.to_dict(), "on_demand": False} for d in sub.detectors]
                + [{**d.card.to_dict(), "on_demand": True} for d in sub.on_demand])

    def get_reference(self, run: int, subsystem: str) -> Optional[dict]:
        ref = self.context(run, subsystem).reference
        return ref.to_dict() if ref else None
