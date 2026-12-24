"""Tests for one-off WebSocket requests, using a fake Home Assistant."""

import json
from datetime import datetime, timezone

import pytest
import websocket

from m_hass_api.hass_api_client import APIError
from m_hass_api.hass_websocket import HassWebSocket, get_aliases, get_statistics

LOGIN = [{"type": "auth_required"}, {"type": "auth_ok"}]


class FakeConnection:
    """Replays messages and records what was sent."""

    def __init__(self, messages):
        self.messages = [json.dumps(message) for message in messages]
        self.sent = []
        self.closed = False

    def recv(self):
        return self.messages.pop(0)

    def send(self, text):
        self.sent.append(json.loads(text))

    def close(self):
        self.closed = True


@pytest.fixture
def connect(monkeypatch):
    """Return a function that makes the next connection replay messages."""

    def prepare(*messages):
        connection = FakeConnection(messages)

        def create_connection(url, **kwargs):
            connection.url = url
            return connection

        monkeypatch.setattr(websocket, "create_connection", create_connection)
        return connection

    return prepare


def result(value, message_id=1):
    return {"id": message_id, "type": "result", "success": True, "result": value}


@pytest.mark.parametrize(
    "base, url",
    [
        ("http://ha:8123/", "ws://ha:8123/api/websocket"),
        ("https://ha.example.com", "wss://ha.example.com/api/websocket"),
    ],
)
def test_url(connect, base, url):
    connection = connect(*LOGIN)
    with HassWebSocket(base, "token"):
        pass
    assert connection.url == url
    assert connection.sent == [{"type": "auth", "access_token": "token"}]
    assert connection.closed


def test_login_refused(connect):
    connection = connect({"type": "auth_required"}, {"type": "auth_invalid"})
    with pytest.raises(APIError) as error:
        with HassWebSocket("http://ha", "secret-token"):
            pass
    assert error.value.status_code == 401
    assert "secret-token" not in str(error.value)
    assert connection.closed


def test_connection_failure(monkeypatch):
    def refuse(url, **kwargs):
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(websocket, "create_connection", refuse)
    with pytest.raises(APIError):
        with HassWebSocket("http://ha", "token"):
            pass


def test_connection_lost_during_call(connect):
    connection = connect(*LOGIN)
    with HassWebSocket("http://ha", "token") as ws:

        def lost():
            raise websocket.WebSocketTimeoutException("timed out")

        connection.recv = lost
        with pytest.raises(APIError):
            ws.call("ping")


def test_call_skips_other_replies(connect):
    connect(*LOGIN, result("other", 99), result("mine"))
    with HassWebSocket("http://ha", "token") as ws:
        assert ws.call("something") == "mine"


def test_call_refused(connect):
    connect(
        *LOGIN,
        {"id": 1, "type": "result", "success": False, "error": {"message": "nope"}},
    )
    with HassWebSocket("http://ha", "token") as ws:
        with pytest.raises(APIError, match="nope"):
            ws.call("something")


def test_statistics_request(connect):
    rows = {"sensor.a": [{"start": 0, "mean": 1.0}]}
    connection = connect(*LOGIN, result(rows))
    with HassWebSocket("http://ha", "token") as ws:
        assert (
            get_statistics(
                ws,
                ["sensor.a"],
                datetime(2026, 12, 21, tzinfo=timezone.utc),
                datetime(2026, 12, 22, tzinfo=timezone.utc),
            )
            == rows
        )
    assert connection.sent[1] == {
        "id": 1,
        "type": "recorder/statistics_during_period",
        "period": "hour",
        "statistic_ids": ["sensor.a"],
        "start_time": "2026-12-21T00:00:00+00:00",
        "end_time": "2026-12-22T00:00:00+00:00",
        "types": ["min", "max", "mean", "change"],
    }


def test_aliases(connect):
    connection = connect(
        *LOGIN, result({"sensor.a": {"aliases": [None, "Garden"]}, "sensor.b": None})
    )
    with HassWebSocket("http://ha", "token") as ws:
        assert get_aliases(ws, ["sensor.a", "sensor.b"]) == {
            "sensor.a": ["Garden"],
            "sensor.b": [],
        }
    assert connection.sent[1] == {
        "id": 1,
        "type": "config/entity_registry/get_entries",
        "entity_ids": ["sensor.a", "sensor.b"],
    }
