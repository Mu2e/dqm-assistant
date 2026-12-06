"""What a caller is told when a tool call cannot be answered.

The MCP SDK hands the caller the message of a ToolError and nothing else: any
other exception arrives as a bare "Error executing tool <name>", with the text
kept server-side. That text is the whole point of the guards in service.py --
which methods are enabled, which subsystems exist, which metric names are known
-- so these tests check it survives the trip, and that the one structural thing
holding it up (every tool carries @_wrap) cannot be lost by adding a tool and
forgetting the decorator.
"""

import asyncio
import inspect
import textwrap

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from dqm_assistant import server
from dqm_assistant.detectors.base import Detector, register
from dqm_assistant.findings import GOOD, Finding, MethodCard
from dqm_assistant.service import Service


@register("err_fake")
class ErrFake(Detector):
    """Judges everything GOOD without reading a file, so a tool call can reach its guards."""

    version = "1"
    card = MethodCard(name="err_fake", compares="fake", granularity="histogram",
                      needs_reference=False)

    def assess(self, ctx):
        return [Finding(run=ctx.run, subsystem=ctx.subsystem, item=i, method="err_fake",
                        method_version=self.version, flag=GOOD) for i in self.items(ctx)]


@pytest.fixture
def svc(tmp_path):
    """A service with one subsystem, CRV, and the global the tools read pointed at it."""
    cfg = tmp_path / "c.yaml"
    cfg.write_text(textwrap.dedent(f"""
        store: {tmp_path}/store
        llm: false
        subsystems:
          CRV: {{sid: 118, source_version: "006-001", dataset_dir: /nonexistent,
                 items: [A], detectors: [{{type: err_fake}}]}}
    """))
    s = Service(str(cfg), use_llm=False, reader=False)
    before, server._svc = server._svc, s
    yield s
    server._svc = before


# Every tool, with arguments that are valid apart from the subsystem. The point is
# coverage: a tool that reaches its subsystem lookup only on some path would show up
# here as a silently empty answer rather than an error.
BAD_SUBSYSTEM = {
    "assess_run": dict(run=200, subsystem="NOPE"),
    "get_findings": dict(run=200, subsystem="NOPE"),
    "compare": dict(run=200, item="A", subsystem="NOPE"),
    "history": dict(item="A", run_min=1, run_max=999, subsystem="NOPE"),
    "list_flagged": dict(subsystem="NOPE"),
    "list_methods": dict(subsystem="NOPE"),
    "get_reference": dict(run=200, subsystem="NOPE"),
    "plot_histogram": dict(run=200, item="A", subsystem="NOPE"),
    "plot_run": dict(run=200, subsystem="NOPE"),
    "plot_metric": dict(metric="g/n", run_min=1, run_max=999, subsystem="NOPE"),
    "list_histograms": dict(subsystem="NOPE"),
}


@pytest.mark.parametrize("name", sorted(BAD_SUBSYSTEM))
def test_a_wrong_subsystem_names_the_ones_that_exist(svc, name):
    """Not "'NOPE'" (what the bare dict lookup used to raise), and never an empty list."""
    with pytest.raises(ToolError) as e:
        getattr(server, name)(**BAD_SUBSYSTEM[name])
    msg = str(e.value)
    assert "no such subsystem 'NOPE'" in msg and "CRV" in msg, msg
    assert msg.startswith("bad_request:"), msg


def test_a_wrong_method_says_which_are_enabled(svc):
    with pytest.raises(ToolError, match="method 'nope' not enabled for CRV"):
        server.compare(200, "A", method="nope")


def test_a_tool_error_passes_through_unchanged(svc, monkeypatch):
    """ToolError is already the caller's message; _wrap must not re-label it."""
    monkeypatch.setattr(svc, "list_methods",
                        lambda *a, **k: (_ for _ in ()).throw(ToolError("said exactly this")))
    with pytest.raises(ToolError) as e:
        server.list_methods()
    assert str(e.value) == "said exactly this"


def test_an_unexpected_failure_is_labelled_and_logged(svc, monkeypatch, caplog):
    """A bug, not a bad argument: the caller gets the type and text, the log gets the traceback."""
    monkeypatch.setattr(svc, "list_methods",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk on fire")))
    with caplog.at_level("ERROR"):
        with pytest.raises(ToolError) as e:
            server.list_methods()
    assert str(e.value) == "tool_failed: RuntimeError: disk on fire"
    assert any(r.exc_info and "disk on fire" in r.getMessage() + str(r.exc_info[1])
               for r in caplog.records), "the traceback was not logged"


def test_the_success_path_is_untouched(svc):
    assert server.list_methods("CRV")[0]["name"] == "err_fake"
    assert server.assess_run(200, "CRV")["verdict"] == "GOOD"


def test_every_tool_is_wrapped():
    """The guard against adding a twelfth tool and forgetting @_wrap.

    Without it the new tool's errors go back to "Error executing tool <name>" and
    nothing fails -- which is exactly how the nine tools this commit fixes got that
    way, three of them having been wrapped by hand.
    """
    tools = server.mcp._tool_manager.list_tools()
    unwrapped = [t.name for t in tools if getattr(t.fn, "__wrapped__", None) is None]
    assert not unwrapped, f"tools registered without @_wrap: {unwrapped}"
    assert len(tools) >= 11


def test_wrapping_does_not_change_the_advertised_schema():
    """functools.wraps keeps the docstring and the signature, which are the schema."""
    for t in server.mcp._tool_manager.list_tools():
        original = t.fn.__wrapped__
        assert t.fn.__doc__ == original.__doc__
        assert inspect.signature(t.fn) == inspect.signature(original)
    listed = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert listed["compare"].description.startswith("Run one method")
    assert "subsystem" in listed["compare"].input_schema["properties"]
