"""Which reference a run is judged against.

Default: the golden file declared in the DQM database (dqm.golden, the same table the DQM MCP's
get_golden_file and the DQM web display read). The newest declaration covering the run wins
(dqm.bands). Alternative, for tests or before a source has a golden file: a versioned YAML
registry, where only `approved` entries are used.

No match -> no reference, and the report says so; nothing is silently compared against a
stale or unapproved one, and a run is never judged against itself.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import List, Optional

import logging
import re
import time

import yaml

LOG = logging.getLogger("dqm_assistant.references")
_RUN_IN_NAME = re.compile(r"\.(\d{6})_(\d{6})")      # ....<run>_<subrun>-<n>.root


@dataclass
class Reference:
    id: str
    version: int
    source_version: str
    run_type: str                      # "cosmics", "led", ... or "any"
    valid_runs: List[Optional[int]]    # [first, last]; last None = open-ended
    runs: List[int]                    # reference run(s), summed
    status: str = "candidate"          # candidate | approved | retired
    period: Optional[str] = None
    approved_by: Optional[str] = None
    date: Optional[str] = None
    checks: dict = field(default_factory=dict)
    note: str = ""
    files: List[str] = field(default_factory=list)   # golden: the file(s) themselves, not whole runs
    origin: str = "yaml"                              # yaml | golden

    @property
    def key(self) -> str:
        return f"{self.id}@v{self.version}"

    def covers(self, run: int) -> bool:
        lo, hi = self.valid_runs
        return (lo is None or run >= lo) and (hi is None or run <= hi)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"] = self.key
        return d


class Registry:
    def __init__(self, entries: List[Reference]):
        self.entries = entries

    @classmethod
    def load(cls, path: str) -> "Registry":
        raw = yaml.safe_load(open(path)) or []
        return cls([Reference(**e) for e in raw])

    def select(self, source_version: str, run: int, run_type: str = "any",
               period: Optional[str] = None) -> Optional[Reference]:
        ok = [r for r in self.entries
              if r.status == "approved" and r.source_version == source_version and r.covers(run)
              and r.run_type in ("any", run_type)
              and (period is None or r.period in (None, period))
              and run not in r.runs]                    # never judge a run against itself
        return max(ok, key=lambda r: (r.run_type != "any", r.version), default=None)


class GoldenRegistry:
    """References from dqm.golden, one source (sid) per subsystem. Declarations are cached for
    `ttl` seconds, so a newly committed golden file is picked up without a restart."""

    def __init__(self, reader, ttl: float = 600.0):
        self.reader, self.ttl = reader, ttl
        self._rows: dict = {}                         # sid -> (time fetched, DataFrame)

    def rows(self, sid: int):
        hit = self._rows.get(sid)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        if not self.reader:
            raise RuntimeError("no DQM database reader, so no golden references")
        df = self.reader.golden(sid=sid, limit=None)
        self._rows[sid] = (time.time(), df)
        return df

    def declarations(self, sid: int) -> List[dict]:
        """Every declaration for the source (for the fingerprint and for get_reference)."""
        try:
            df = self.rows(sid)
        except Exception as e:
            LOG.warning("golden declarations for sid %s: %s", sid, e)
            return []
        cols = [c for c in ("gid", "filename", "start_run", "start_subrun", "end_run", "end_subrun",
                            "start_time", "end_time") if c in df.columns]
        return [{c: (str(v) if c.endswith("_time") or c == "filename" else _int(v)) for c, v in zip(cols, row)}
                for row in df[cols].itertuples(index=False)]

    def select(self, sid: int, source_version: str, run: int, **_) -> Optional[Reference]:
        from dqm.bands import in_force_one, newest_first
        try:
            df = self.rows(sid)
        except Exception as e:
            LOG.warning("golden lookup for sid %s run %s failed: %s", sid, run, e)
            return None
        row = in_force_one(newest_first(df), run=run, subrun=None, time=None)
        if row is None:
            return None
        get = (lambda k, d=None: row.get(k, d)) if hasattr(row, "get") else (lambda k, d=None: getattr(row, k, d))
        name = str(get("filename"))
        m = _RUN_IN_NAME.search(name)
        ref_run = int(m.group(1)) if m else None
        if ref_run == run:
            return None                                # never judge a run against itself
        start, end = _int(get("start_run")), _int(get("end_run"))
        return Reference(
            id=f"golden-sid{sid}", version=int(get("gid")), source_version=source_version,
            run_type="any", valid_runs=[start, None if end is None or end >= 999999 else end],
            runs=[ref_run] if ref_run else [], status="approved", approved_by="dqm.golden",
            note=str(get("note") or ""), files=[name], origin="golden")


def _int(v) -> Optional[int]:
    """numpy / pandas integers (and NaN) from a DataFrame row -> int or None, for JSON."""
    try:
        return None if v is None or v != v else int(v)
    except (TypeError, ValueError):
        return None
