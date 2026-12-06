"""TranAD "score this run" service over mu2e_tranad. See score.py."""

from tranad_score.score import Scorer, score_run  # noqa: F401

# Resolved from the installed distribution's metadata, itself derived from the
# nearest git tag by setuptools_scm at build time (see ../pyproject.toml). There
# is no version literal to keep in step with the tags: releasing is `git tag`.
try:
    from importlib.metadata import version as _dist_version

    __version__ = _dist_version("tranad-score")
except Exception:  # not pip-installed -- e.g. imported from a checkout via PYTHONPATH
    __version__ = "unknown (not installed as a package)"
