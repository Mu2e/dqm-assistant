"""dqm-assistant: a method-agnostic DQM run assessor behind MCP. See DESIGN.md."""

# Resolved from the installed distribution's metadata, itself derived from the
# nearest git tag by setuptools_scm at build time (see ../pyproject.toml). There
# is no version literal to keep in step with the tags: releasing is `git tag`.
# This is also the assistant's share of the provenance fingerprint, so a release
# invalidates stored assessments and assess_run recomputes them (provenance.py).
try:
    from importlib.metadata import version as _dist_version

    __version__ = _dist_version("dqm-assistant")
except Exception:  # not pip-installed -- e.g. imported from a checkout via PYTHONPATH
    __version__ = "unknown (not installed as a package)"
