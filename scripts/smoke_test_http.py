#!/usr/bin/env python3
"""Check a running dqm-assistant HTTP service: auth is on, the MCP handshake works, and the
tools are all there. The thing to run right after `dqm-assistant-install-unit.sh`, to answer
"did it actually come up" with something better than `systemctl status`.

Installed into the release's venv/bin, so it runs directly -- it carries its own
interpreter, which is the one that has `mcp`:

  <deploy-root>/current/venv/bin/smoke_test_http.py --token <token>

The token is a mikey bearer token for this service's keys file, from
`mikey --keys-file <keys> generate <username>`; $DQM_ASSISTANT_TOKEN is used if --token is
not given. No tool that costs anything is called: `assess_run` can run for minutes, spend LLM
tokens and write the shared store, so this calls only `get_server_info`, and prints the config
and store it reports -- which is how you confirm the service is serving the data you meant it
to, not a leftover from another config.

Usage:
  smoke_test_http.py [base-url] [--token T] [--no-auth-check] [--timeout S]
"""

# No `from __future__ import annotations` here, deliberately: installing this file as a script
# makes setuptools replace the shebang with an sh/Python polyglot header (it does that whenever
# the interpreter path is long), which is a string literal, so a __future__ import is no longer
# the first statement in the file and Python refuses to run it. Nothing below needs it.
import argparse
import asyncio
import json
import os
import sys

EXPECTED_TOOLS = {
    "assess_run",
    "get_findings",
    "compare",
    "history",
    "list_flagged",
    "list_methods",
    "get_reference",
    "plot_histogram",
    "plot_run",
    "plot_metric",
    "list_histograms",
    "get_server_info",
}


async def probe(url: str, token: str, timeout: float) -> int:
    """HTTP status of one raw request, with the token if given. Used to check auth before the
    MCP handshake, because a 401 inside the handshake surfaces as an anyio exception group
    that buries the one fact worth reporting."""
    # The client comes from mcp rather than from httpx directly: mcp vendors its HTTP client
    # (httpx2 in mcp 2.3), so importing `httpx` here would be a dependency this venv does not
    # actually have.
    from mcp.client.streamable_http import create_mcp_http_client

    headers = {"Accept": "application/json, text/event-stream",
               "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with create_mcp_http_client(headers=headers) as client:
        r = await client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                              timeout=timeout)
    return r.status_code


async def check_auth(url: str, token: str, timeout: float, skip_401: bool) -> None:
    """The token works, and no token does not. The second half is worth checking separately:
    the server declines to start `--http` without MIKEY_KEYS_FILE, but a keys file that exists
    and is empty, or a unit whose Environment= line was lost in an edit, both leave a port that
    answers to anyone -- and one call on it can cost minutes of CPU, LLM tokens and a write to
    the shared store."""
    if not skip_401:
        status = await probe(url, "", timeout)
        if status != 401:
            raise SystemExit(
                f"FAILED: no token got HTTP {status}, expected 401.\n"
                "  This port is answering unauthenticated callers. Check MIKEY_KEYS_FILE in\n"
                "  the unit (systemctl --user cat dqm-assistant), and that the keys file it\n"
                "  names has at least one key in it.")
        print("OK: unauthenticated request -> 401")

    status = await probe(url, token, timeout)
    if status == 401:
        raise SystemExit(
            "FAILED: the token was rejected (401).\n"
            "  It is not in the keys file this service was started with. Check which one that\n"
            "  is with `systemctl --user cat dqm-assistant`, and issue a token against it:\n"
            "    mikey --keys-file <keys> generate <username> --note dqm-assistant")
    # Not 200: a bare POST carries no MCP session, so the server answers 400. Any status but
    # 401 means the token got past the verifier, which is all this step is asking.
    print(f"OK: token accepted (HTTP {status}, not 401)")


async def check_mcp(url: str, token: str, timeout: float) -> None:
    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    http_client = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with http_client:
        async with streamable_http_client(url, http_client=http_client) as (read, write, *_):
            async with ClientSession(read, write) as session:
                await session.initialize()

                tools = await session.list_tools()
                names = sorted(t.name for t in tools.tools)
                print(f"OK: tools/list -> {len(names)} tools")
                missing = EXPECTED_TOOLS - set(names)
                if missing:
                    raise SystemExit(f"FAILED: missing expected tools: {sorted(missing)}")

                result = await session.call_tool("get_server_info", {})
                text = result.content[0].text if result.content else ""
                info = json.loads(text)
                print("OK: get_server_info ->")
                for k in ("version", "transport", "auth", "config", "store", "cache",
                          "references", "llm"):
                    print(f"      {k:<11} {info.get(k)}")
                for name, sub in (info.get("subsystems") or {}).items():
                    print(f"      subsystem   {name}: {sub.get('items')} items, "
                          f"methods {sub.get('methods')}")

                if info.get("transport") != "streamable-http":
                    raise SystemExit(f"FAILED: transport is {info.get('transport')!r}, "
                                     f"expected 'streamable-http'")
                if info.get("auth") != "mikey":
                    raise SystemExit(f"FAILED: auth is {info.get('auth')!r}, expected 'mikey'")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("base_url", nargs="?", default="http://127.0.0.1:8011",
                    help="where the service listens (default: %(default)s)")
    ap.add_argument("--token", default=os.environ.get("DQM_ASSISTANT_TOKEN", ""),
                    help="mikey bearer token; default $DQM_ASSISTANT_TOKEN")
    ap.add_argument("--no-auth-check", action="store_true",
                    help="skip the unauthenticated-request-is-401 check")
    ap.add_argument("--timeout", type=float, default=30.0)
    a = ap.parse_args()

    if not a.token:
        raise SystemExit("ERROR: no token. Pass --token or set DQM_ASSISTANT_TOKEN.\n"
                         "  Make one with: mikey --keys-file <keys> generate <username>")

    url = a.base_url.rstrip("/") + "/mcp"
    print(f"Checking {url}")
    try:
        asyncio.run(check_auth(url, a.token, a.timeout, a.no_auth_check))
    except Exception as e:                       # noqa: BLE001 - nothing listening, most likely
        if type(e).__name__ not in ("ConnectError", "ConnectTimeout"):
            raise
        raise SystemExit(
            f"FAILED: cannot connect to {url} ({type(e).__name__}).\n"
            "  Nothing is listening there. Check the service and the port it was given:\n"
            "    systemctl --user status dqm-assistant\n"
            "    systemctl --user cat dqm-assistant | grep ExecStart\n"
            "    journalctl --user -u dqm-assistant -n 50") from None
    asyncio.run(check_mcp(url, a.token, a.timeout))
    print("All checks passed.")


if __name__ == "__main__":
    sys.exit(main())
