"""Run -> files -> one summed histogram per item (PLAN_hists_refs.md, Q1 Phase 0).

1. run -> file names from dqm.files (the same files the metrics came from),
2. name -> path: dqm.catalog.file_url if its `catalog` extra is installed, else the Mu2e
   rule it implements (sha256 of the name, first two bytes as two directory levels),
3. fallback for sources with no dqm.files rows (004/005): glob the dataset directory,
4. sum subruns (average the `mean` items, e.g. per-channel rate maps), cache per run.
"""

from __future__ import annotations

import hashlib
import logging
import pickle
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

from dqm_assistant import atomic

LOG = logging.getLogger("dqm_assistant.histsource")


def mu2e_path(name: str, dataset_dir: Path) -> Path:
    try:
        from dqm.catalog import available, file_url
        if available():
            return Path(file_url(name))
    except ImportError:
        pass
    h = hashlib.sha256(name.encode()).hexdigest()
    return Path(dataset_dir) / "root" / h[:2] / h[2:4] / name


def _add(a, b):
    """a + b for hist.Hist objects even when one file stored the histogram with weights and
    another without: both go to Weight storage (a Double bin's variance is its count)."""
    try:
        return a + b
    except TypeError:
        return _weighted(a) + _weighted(b)


def _weighted(h):
    import hist as H
    if h.storage_type is H.storage.Weight:
        return h
    w = H.Hist(*h.axes, storage=H.storage.Weight())
    v = h.values(flow=True)
    w.view(flow=True)["value"] = v
    w.view(flow=True)["variance"] = h.variances(flow=True) if h.variances() is not None else v
    return w


class HistSource:
    def __init__(self, sid: int, dataset_dir: str, items: Sequence[str], mean: Iterable[str] = (),
                 reader=None, cache_dir: Optional[str] = None):
        self.sid, self.dataset_dir, self.items = sid, Path(dataset_dir), list(items)
        self.mean, self.reader = frozenset(mean), reader
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._mem: Dict[int, Dict[str, object]] = {}
        self._files: Dict[tuple, Dict[str, object]] = {}
        self._extra: Dict[tuple, object] = {}

    # ---- which files
    def file_names(self, run: int) -> List[str]:
        if self.reader is None:
            return []
        from dqm_assistant.dqmdb import rows_for_ids
        iv = self.reader.intervals(sid=self.sid, run=run, limit=None)
        if iv.empty:
            return []
        files = rows_for_ids(self.reader, "files", "iid", iv.iid)
        return sorted(files[files.sid == self.sid].filename)

    def files_for_run(self, run: int) -> List[Path]:
        names = self.file_names(run)
        if names:
            return [mu2e_path(n, self.dataset_dir) for n in names]
        LOG.info("run %s: no dqm.files rows for sid %s, globbing %s", run, self.sid, self.dataset_dir)
        return sorted(self.dataset_dir.glob(f"root/*/*/*.{run:06d}_*.root"))

    # ---- histograms
    def run_hists(self, run: int) -> Dict[str, object]:
        if run in self._mem:
            return self._mem[run]
        paths = self.files_for_run(run)
        cache = self.cache_dir / f"sid{self.sid}" / f"{run}.pkl" if self.cache_dir else None
        if cache and cache.exists():
            blob = pickle.loads(cache.read_bytes())
            if blob["files"] == [p.name for p in paths] and set(self.items) <= set(blob["hists"]):
                self._mem[run] = blob["hists"]
                return blob["hists"]
        hists = self._sum(paths)
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_bytes(cache, pickle.dumps({"files": [p.name for p in paths],
                                                    "hists": hists}))
        self._mem[run] = hists
        return hists

    def _sum(self, paths: Sequence[Path], items: Optional[Sequence[str]] = None) -> Dict[str, object]:
        import uproot
        total: Dict[str, object] = {}
        n: Dict[str, int] = {}
        for p in paths:
            with uproot.open(p) as f:
                for item in (self.items if items is None else items):
                    if item not in f:
                        continue
                    h = f[item].to_hist()
                    total[item] = h if item not in total else _add(total[item], h)
                    n[item] = n.get(item, 0) + 1
        for item in total:
            if self.is_mean(item):
                total[item] = total[item] * (1.0 / n[item])
        return total

    def is_mean(self, item: str) -> bool:
        """Averaged over subruns rather than summed: per-event, per-channel MPV or rate plots.
        `mean` holds item paths or fnmatch patterns (e.g. "*MPV*")."""
        from fnmatch import fnmatch
        return any(item == m or fnmatch(item, m) for m in self.mean)

    def file_hists(self, names: Sequence[str]) -> Dict[str, object]:
        """Histograms of named files (a golden reference), summed. A name may be a Mu2e file name
        or, for a hand-made reference, already a path or URL."""
        key = tuple(names)
        if key in self._files:
            return self._files[key]
        paths = [n if n.startswith("/") or "://" in n else str(mu2e_path(n, self.dataset_dir))
                 for n in names]
        tag = hashlib.sha256("|".join(names).encode()).hexdigest()[:16]
        cache = self.cache_dir / f"sid{self.sid}" / f"golden-{tag}.pkl" if self.cache_dir else None
        if cache and cache.exists():
            blob = pickle.loads(cache.read_bytes())
            if blob["files"] == list(names) and set(self.items) <= set(blob["hists"]):
                self._files[key] = blob["hists"]
                return blob["hists"]
        hists = self._sum(paths)
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_bytes(cache, pickle.dumps({"files": list(names), "hists": hists}))
        self._files[key] = hists
        return hists

    def file_hist(self, names: Sequence[str], item: str):
        return self.file_hists(names).get(item)

    def any_hist(self, run: int, item: str):
        """Any histogram in the run's files, configured item or not (for plots and on-demand
        comparisons). Unconfigured ones are read on request, one item at a time, and kept in
        memory only."""
        if item in self.items:
            return self.hist(run, item)
        key = (run, item)
        if key not in self._extra:
            self._extra[key] = self._sum(self.files_for_run(run), [item]).get(item)
        return self._extra[key]

    def any_file_hist(self, names: Sequence[str], item: str):
        """Any histogram of named files (a golden reference)."""
        if item in self.items:
            return self.file_hist(names, item)
        key = (tuple(names), item)
        if key not in self._extra:
            paths = [n if n.startswith("/") or "://" in n else str(mu2e_path(n, self.dataset_dir))
                     for n in names]
            self._extra[key] = self._sum(paths, [item]).get(item)
        return self._extra[key]

    def list_items(self, names_or_run) -> List[str]:
        """Every histogram path in one file: a run's first file, or a named file."""
        import uproot
        if isinstance(names_or_run, int):
            paths = self.files_for_run(names_or_run)[:1]
        else:
            paths = [n if n.startswith("/") or "://" in n else str(mu2e_path(n, self.dataset_dir))
                     for n in names_or_run][:1]
        if not paths:
            return []
        with uproot.open(paths[0]) as f:
            return sorted(k.split(";")[0] for k, c in f.classnames().items() if c.startswith("TH"))

    def hist(self, run: int, item: str):
        return self.run_hists(run).get(item)

    def summed(self, runs: Sequence[int], item: str):
        hs = [h for h in (self.hist(r, item) for r in runs) if h is not None]
        if not hs:
            return None
        out = hs[0]
        for h in hs[1:]:
            out = out + h
        return out * (1.0 / len(hs)) if self.is_mean(item) else out
