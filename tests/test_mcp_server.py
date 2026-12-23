"""Tests for the m-hass-api-mcp command and its two transports."""

import json
import socket
import sys
import threading
import time

import pytest

pytest.importorskip("mcp")

import httpx2  # noqa: E402
import mcp  # noqa: E402
import uvicorn  # noqa: E402
from mcp.client.streamable_http import (  # noqa: E402
    create_mcp_http_client,
    streamable_http_client,
)

from m_hass_api import mcp_server  # noqa: E402
from m_hass_api.mcp_tools import EntityService, build_server  # noqa: E402
from tests.fake_home_assistant import TOKEN, fake_home_assistant  # noqa: E402


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def settings(monkeypatch, tmp_path):
    """Start from no settings, away from any .env file."""
    monkeypatch.chdir(tmp_path)
    for name in ("HA_HOSTNAME", "HA_TOKEN", "HA_MCP_TOKEN", "HA_MCP_ENTITIES"):
        monkeypatch.delenv(name, raising=False)

    def set_them(**values):
        for name, value in values.items():
            monkeypatch.setenv(name, value)

    return set_them


@pytest.fixture
def started(monkeypatch):
    """Record what main would run instead of running it."""
    calls = {}
    monkeypatch.setattr(
        mcp_server, "run_stdio", lambda server: calls.update(transport="stdio")
    )
    monkeypatch.setattr(
        mcp_server,
        "run_http",
        lambda server, token, host, port: calls.update(
            transport="http", token=token, host=host, port=port
        ),
    )
    original = EntityService.__init__

    def record(self, base_url, api_key, patterns):
        calls.update(base_url=base_url, patterns=patterns)
        original(self, base_url, api_key, patterns)

    monkeypatch.setattr(EntityService, "__init__", record)
    return calls


def test_missing_settings(settings):
    with pytest.raises(SystemExit) as error:
        mcp_server.main([])
    assert "HA_HOSTNAME" in str(error.value)
    assert "HA_TOKEN" in str(error.value)


def test_http_needs_token(settings):
    settings(HA_HOSTNAME="http://ha", HA_TOKEN="x", HA_MCP_TOKEN=" ")
    with pytest.raises(SystemExit) as error:
        mcp_server.main(["--http"])
    assert "HA_MCP_TOKEN" in str(error.value)


def test_without_extra(settings, monkeypatch):
    settings(HA_HOSTNAME="http://ha", HA_TOKEN="x")
    monkeypatch.delitem(sys.modules, "m_hass_api.mcp_tools")
    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.setitem(sys.modules, "mcp.server", None)
    with pytest.raises(SystemExit) as error:
        mcp_server.main([])
    assert "m-hass-api[mcp]" in str(error.value)


@pytest.mark.parametrize("arguments", [[], ["--http"]])
@pytest.mark.parametrize("entities", [None, "", " , "])
def test_all_entities_by_default(settings, started, arguments, entities):
    settings(HA_HOSTNAME="http://ha", HA_TOKEN="x", HA_MCP_TOKEN="y")
    if entities is not None:
        settings(HA_MCP_ENTITIES=entities)
    mcp_server.main(arguments)
    assert started["patterns"] == ["*"]


def test_options(settings, started):
    settings(
        HA_HOSTNAME="http://ha/",
        HA_TOKEN="x",
        HA_MCP_TOKEN="y",
        HA_MCP_ENTITIES="sensor.*, person.max",
    )
    mcp_server.main(["--http", "--host", "0.0.0.0", "--port", "9000"])
    assert started == {
        "transport": "http",
        "token": "y",
        "host": "0.0.0.0",
        "port": 9000,
        "base_url": "http://ha",
        "patterns": ["sensor.*", "person.max"],
    }


def test_defaults(settings, started):
    settings(HA_HOSTNAME="http://ha", HA_TOKEN="x", HA_MCP_TOKEN="y")
    mcp_server.main([])
    assert started["transport"] == "stdio"
    mcp_server.main(["--http"])
    assert (started["host"], started["port"]) == ("127.0.0.1", 8000)


@pytest.fixture
def http_url():
    """Serve the real HTTP app on a free port."""
    server = build_server(EntityService("http://127.0.0.1:9", "x", ["*"]))
    app = mcp_server.http_app(server, "right")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    web = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=web.run, kwargs={"sockets": [listener]})
    thread.start()
    deadline = time.monotonic() + 15
    while not web.started and time.monotonic() < deadline:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"
    web.should_exit = True
    thread.join(10)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "right"},
        {"Authorization": "Bearer right2"},
    ],
)
def test_http_refuses_without_the_token(http_url, headers):
    response = httpx2.post(http_url, json={}, headers=headers)
    assert response.status_code == 401
    assert "right" not in response.text


@pytest.mark.anyio
@pytest.mark.parametrize("host", [None, "ha.example.com"])
async def test_http_with_the_token(http_url, host):
    headers = {"Authorization": "Bearer right"}
    if host:
        headers["Host"] = host  # as sent on by a tunnel
    async with create_mcp_http_client(headers=headers) as http_client:
        transport = streamable_http_client(http_url, http_client=http_client)
        async with mcp.Client(transport) as client:
            tools = (await client.list_tools()).tools
    assert len(tools) == 2


@pytest.mark.anyio
async def test_stdio_end_to_end(tmp_path):
    with fake_home_assistant() as url:
        parameters = mcp.StdioServerParameters(
            command=sys.executable,
            args=["-m", "m_hass_api.mcp_server"],
            env={"HA_HOSTNAME": url, "HA_TOKEN": TOKEN},
            cwd=tmp_path,
        )
        async with mcp.Client(parameters) as client:
            found = await client.call_tool("find_entities", {"search": "garden"})
            query = await client.call_tool(
                "query_entities",
                {"sql": "SELECT value FROM entities WHERE aliases = 'Garden'"},
            )
    entities = json.loads(found.content[0].text)["entities"]
    assert [entity["value"] for entity in entities] == [24.1]
    assert json.loads(query.content[0].text)["rows"] == [[24.1]]
