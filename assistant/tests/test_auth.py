"""Offline checks on the mikey auth gate: HTTP must not serve without it.

No server is started and no port is bound -- what is asserted is that main()
refuses before it builds anything, and that stdio is unaffected. The import-time
half (MCPServer gets mikey's kwargs iff MIKEY_KEYS_FILE names a real file) is
covered by calling _auth_kwargs directly, since the module is already imported
by the time a test runs.
"""

import logging
import textwrap

import pytest

from dqm_assistant import server


@pytest.fixture
def config(tmp_path):
    (tmp_path / "refs.yaml").write_text(textwrap.dedent("""
        - {id: r, version: 2, source_version: "006-001", run_type: cosmics,
           valid_runs: [1, null], runs: [100], status: approved}
    """))
    cfg = tmp_path / "c.yaml"
    cfg.write_text(textwrap.dedent(f"""
        store: {tmp_path}/store
        references: {tmp_path}/refs.yaml
        llm: false
        subsystems:
          CRV: {{sid: 118, source_version: "006-001", dataset_dir: /nonexistent,
                 items: [A], detectors: []}}
    """))
    return str(cfg)


def test_http_refuses_to_serve_without_a_keys_file(config, monkeypatch, capsys):
    """An unauthenticated HTTP port would spend minutes of CPU per call and write
    the shared store for anyone who can reach it."""
    monkeypatch.delenv("MIKEY_KEYS_FILE", raising=False)
    monkeypatch.setattr(server.mcp.settings, "auth", None)
    monkeypatch.setattr(server, "_AUTH_OFF_BECAUSE", "MIKEY_KEYS_FILE is not set")
    with pytest.raises(SystemExit) as e:
        server.main(["--config", config, "--http"])
    assert e.value.code == 1
    err = capsys.readouterr().err
    assert "requires mikey" in err and "MIKEY_KEYS_FILE" in err


def test_the_refusal_happens_before_the_service_is_built(config, monkeypatch):
    """A misconfigured unit should fail in a second, not after loading a model."""
    monkeypatch.setattr(server.mcp.settings, "auth", None)
    monkeypatch.setattr(server, "_AUTH_OFF_BECAUSE", "MIKEY_KEYS_FILE is not set")
    built = []
    monkeypatch.setattr(server, "Service", lambda *a, **kw: built.append(1))
    with pytest.raises(SystemExit):
        server.main(["--config", config, "--http"])
    assert built == []


def test_auth_kwargs_is_empty_without_the_variable(monkeypatch):
    monkeypatch.delenv("MIKEY_KEYS_FILE", raising=False)
    assert server._auth_kwargs() == {}
    assert "not set" in server._AUTH_OFF_BECAUSE


def test_a_missing_keys_file_is_reported_and_not_created(tmp_path, monkeypatch):
    """mikey's KeyStore creates an empty keys file when the path does not exist,
    which for a server means auth on with no valid key: every request 401, and
    nothing saying the path was a typo. So a missing path is refused instead."""
    missing = tmp_path / "typo" / "keys"
    monkeypatch.setenv("MIKEY_KEYS_FILE", str(missing))
    assert server._auth_kwargs() == {}
    assert "does not exist" in server._AUTH_OFF_BECAUSE
    assert not missing.exists() and not missing.parent.exists()


def test_a_real_keys_file_turns_auth_on(tmp_path, monkeypatch):
    pytest.importorskip("mikey")
    keys = tmp_path / "keys"
    keys.write_text("{}")
    monkeypatch.setenv("MIKEY_KEYS_FILE", str(keys))
    kwargs = server._auth_kwargs()
    assert set(kwargs) == {"auth", "token_verifier"}


def test_stdio_needs_no_token(config, monkeypatch):
    """stdio is the test path and has no Authorization header to carry: it must
    keep working with no keys file at all."""
    monkeypatch.delenv("MIKEY_KEYS_FILE", raising=False)
    monkeypatch.setattr(server.mcp.settings, "auth", None)
    ran = []
    monkeypatch.setattr(server.mcp, "run", lambda *a, **kw: ran.append(a))
    server.main(["--config", config])
    assert ran == [("stdio",)]


def test_caller_is_a_dash_when_there_is_no_token():
    """_caller() is for the log, so it must never raise -- under stdio there is
    no auth context at all."""
    assert server._caller() == "-"


def test_main_configures_logging_so_info_is_not_dropped(config, monkeypatch):
    """Nothing in the package called basicConfig, so every LOG.info in it -- the
    store and cache a Service resolved among them -- went nowhere."""
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(server.mcp, "run", lambda *a, **kw: None)
    monkeypatch.delenv("MIKEY_KEYS_FILE", raising=False)
    monkeypatch.setattr(server.mcp.settings, "auth", None)
    server.main(["--config", config])
    assert root.handlers, "main() left logging unconfigured"
    assert logging.getLogger("dqm_assistant.service").isEnabledFor(logging.INFO)
