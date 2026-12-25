"""One endpoint serves both protocol eras: 2026-07-28 (no handshake, server/discover) and
the initialize handshake of 2025-11-25 and earlier, over the same bearer check."""

import pytest
from starlette.testclient import TestClient

from obsidian_vault_mcp import auth, server

TOKEN = "secret-token"
MODERN = "2026-07-28"


@pytest.fixture
def client(vault_dir, monkeypatch):
    monkeypatch.setattr(auth, "VAULT_MCP_TOKEN", TOKEN)
    with TestClient(server.build_app(), raise_server_exceptions=False, base_url="http://127.0.0.1:8420") as c:
        yield c


def _modern(client, method, params=None, token=TOKEN, name=None, **headers):
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN,
            "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
            "io.modelcontextprotocol/clientCapabilities": {}}
    h = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    if name:
        h["Mcp-Name"] = name
    if token:
        h["Authorization"] = f"Bearer {token}"
    return client.post("/", headers={**h, **headers},
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": {**(params or {}), "_meta": meta}})


def test_discover_answers_a_modern_client(client):
    response = _modern(client, "server/discover")

    assert response.status_code == 200, response.text
    assert MODERN in response.json()["result"]["supportedVersions"]


def test_modern_client_lists_and_calls_tools_without_a_handshake(client):
    listed = _modern(client, "tools/list")
    read = _modern(client, "tools/call", {"name": "vault_read", "arguments": {"path": "test-note.md"}}, name="vault_read")

    assert "vault_read" in [t["name"] for t in listed.json()["result"]["tools"]]
    assert read.status_code == 200 and "test note" in read.text, read.text


@pytest.mark.parametrize("token", [None, "wrong"])
def test_modern_requests_need_the_bearer_token(client, token):
    for method in ("server/discover", "tools/list"):
        assert _modern(client, method, token=token).status_code == 401


def test_modern_request_with_a_foreign_host_is_refused(client):
    assert _modern(client, "server/discover", Host="evil.example").status_code == 421


@pytest.mark.parametrize("version", ["2025-03-26", "2025-06-18", "2025-11-25"])
def test_handshake_clients_keep_working(client, version):
    headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {TOKEN}"}
    init = client.post("/", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
    listed = client.post("/", headers={**headers, "MCP-Protocol-Version": version},
                         json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    assert init.status_code == 200 and init.json()["result"]["protocolVersion"] == version
    assert listed.status_code == 200 and listed.json()["result"]["tools"]


@pytest.mark.parametrize("arguments,reason", [
    ({"query": "x" * 201}, "at most 200 characters"),
    ({"query": "x", "max_results": 0}, "greater than or equal to 1"),
])
def test_a_refused_argument_tells_the_caller_why(client, arguments, reason):
    """SDK 2.x masks unexpected exceptions; an input model's refusal must not be masked."""
    result = _modern(client, "tools/call", {"name": "vault_search", "arguments": arguments}, name="vault_search").json()["result"]

    assert result["isError"] is True
    assert reason in result["content"][0]["text"]


def test_other_unexpected_errors_stay_masked(client, monkeypatch):
    def boom(*_args):
        raise RuntimeError("internal detail")

    monkeypatch.setattr(server, "_vault_search", boom)
    response = _modern(client, "tools/call", {"name": "vault_search", "arguments": {"query": "x"}}, name="vault_search")

    assert response.json()["result"]["isError"] is True
    assert "internal detail" not in response.text
