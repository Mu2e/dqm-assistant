"""What produced a stored report: assistant version, method packages, config, models, references
(the YAML file's hash, or, with golden references, the source's dqm.golden declarations, added
by Service.fingerprint).

Reports and findings are stored with a fingerprint of this. When it changes (a new method, a
retrained model, an upgraded package, an edited references file), the stored results are
stale: assess_run recomputes them instead of serving them. The assistant's own logic is
covered by dqm_assistant.__version__, which setuptools_scm derives from the repository's
git tags -- so a release invalidates everything, and nothing has to be remembered by hand.
"""

from __future__ import annotations

import hashlib
import json
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, Optional

import dqm_assistant

PACKAGES = ("mu2e-dqm", "mu2e-histcompare", "mu2e-tranad")


def _package(name: str) -> Optional[str]:
    try:
        dist = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        return None
    try:
        commit = json.loads(dist.read_text("direct_url.json") or "{}").get("vcs_info", {}).get("commit_id")
    except Exception:
        commit = None
    return f"{dist.version}@{commit[:12]}" if commit else dist.version


def _mtime(p: Path) -> float:
    """A file's mtime; for a directory, the newest of it and its direct entries (model dirs)."""
    try:
        ts = [p.stat().st_mtime] + ([c.stat().st_mtime for c in p.iterdir()] if p.is_dir() else [])
        return max(ts)
    except OSError:
        return 0.0


def _with_file_stamps(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Detector spec plus the mtime of any absolute path in it (model files, model dirs)."""
    stamps = {k: _mtime(Path(v)) for k, v in spec.items()
              if isinstance(v, str) and v.startswith("/") and Path(v).exists()}
    return {**spec, "_mtimes": stamps} if stamps else spec


def provenance(sub_cfg: Dict[str, Any], references_path: Optional[str], llm: bool) -> Dict[str, Any]:
    """The readable record that goes into each report. Only routine detectors count: on-demand
    ones (vision) are not part of a report."""
    routine = [_with_file_stamps(dict(d)) for d in sub_cfg.get("detectors", []) if not d.get("on_demand")]
    refs = Path(references_path) if references_path else None
    return {
        "dqm_assistant": dqm_assistant.__version__,
        "packages": {n: v for n in PACKAGES if (v := _package(n))},
        "detectors": routine,
        "subsystem": {k: v for k, v in sub_cfg.items() if k != "detectors"},
        "references": ("golden" if refs is None else
                       hashlib.sha256(refs.read_bytes()).hexdigest()[:12] if refs.exists() else None),
        "llm": bool(llm),
    }


def fingerprint(prov: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(prov, sort_keys=True, default=str).encode()).hexdigest()[:16]
