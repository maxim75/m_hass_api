"""Unit tests for the m-hass-api command line entry point."""

import importlib
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from m_hass_api import run
from m_hass_api.hass_api_client import APIError, HassApiClient

TIMESTAMP = "2026-01-01T00:00:00+00:00"
STATES = [
    {"entity_id": "sun.sun", "state": "up", "attributes": {"elevation": 1}},
    {"entity_id": "sensor.temp", "state": "20", "attributes": {}},
]
HISTORY = [
    [
        {
            "entity_id": "sun.sun",
            "state": "up",
            "attributes": {},
            "last_changed": TIMESTAMP,
            "last_updated": TIMESTAMP,
        }
    ]
]


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    """Provide settings and keep any real .env file out of the tests."""
    monkeypatch.setenv("HA_HOSTNAME", "http://ha.test:8123")
    monkeypatch.setenv("HA_TOKEN", "test-token")
    monkeypatch.setattr(run, "load_dotenv", lambda *args: None)


def run_main(argv, history=HISTORY):
    """Run main() with a fake API and return the mocked monitor class."""

    def get_data(self, endpoint="", **params):
        return STATES if endpoint == "/api/states" else history

    with (
        patch.object(HassApiClient, "get_data", get_data),
        patch.object(run, "HassStateMonitor") as monitor,
        patch.object(run, "sleep") as sleep,
    ):
        run.main(argv)
    monitor.return_value.start.assert_called_once_with()
    monitor.return_value.stop.assert_called_once_with()
    return monitor, sleep


def test_module_entry_point_uses_run_main():
    """python -m m_hass_api and the console script share one main function."""
    assert importlib.import_module("m_hass_api.__main__").main is run.main


@pytest.mark.parametrize("missing", ["HA_HOSTNAME", "HA_TOKEN"])
def test_missing_configuration(monkeypatch, missing):
    """A missing setting exits with a message naming it."""
    monkeypatch.delenv(missing)
    with pytest.raises(SystemExit, match=missing):
        run.main([])


def test_defaults():
    """Without arguments the command watches sun.sun for a minute."""
    monitor, sleep = run_main([])
    assert monitor.call_args.args[:3] == (
        "ws://ha.test:8123",
        "test-token",
        {"sun.sun": "str"},
    )
    assert monitor.call_args.kwargs["tz"] is None
    sleep.assert_called_once_with(60)


def test_options():
    """Entities, types, timezone and duration come from the command line."""
    monitor, sleep = run_main(
        ["sun.sun", "sensor.temp=numeric", "--tz", "Europe/Kyiv", "--duration", "5"]
    )
    assert monitor.call_args.args[2] == {"sun.sun": "str", "sensor.temp": "numeric"}
    assert monitor.call_args.kwargs["tz"] == ZoneInfo("Europe/Kyiv")
    sleep.assert_called_once_with(5)


def test_https_uses_secure_websocket(monkeypatch):
    """An https address is monitored over wss."""
    monkeypatch.setenv("HA_HOSTNAME", "https://ha.test/")
    monitor, _ = run_main([])
    assert monitor.call_args.args[0] == "wss://ha.test"


def test_unknown_entity_without_history(capsys):
    """An entity Home Assistant does not know is reported, not a crash."""
    run_main(["sensor.nope", "sun.sun"], history=[])
    out = capsys.readouterr().out
    assert "sensor.nope: not found" in out
    assert "No history in the last hour" in out


def test_shows_latest_history_per_entity(capsys):
    """Each entity gets its newest entries, with full local timestamps."""

    def entries(entity_id, count):
        return [
            {
                "entity_id": entity_id,
                "state": f"{entity_id}-{minute}",
                "attributes": {},
                "last_changed": f"2026-01-01T00:{minute:02}:00+00:00",
                "last_updated": f"2026-01-01T00:{minute:02}:00+00:00",
            }
            for minute in range(count)
        ]

    run_main(
        ["sun.sun", "sensor.temp", "--tz", "Australia/Sydney"],
        history=[entries("sun.sun", 50), entries("sensor.temp", 1)],
    )
    out = capsys.readouterr().out
    assert "2026-01-01 11:49:00 AEDT  sun.sun-49" in out
    assert "2026-01-01 11:45:00 AEDT  sun.sun-45" in out
    assert "sun.sun-44" not in out
    assert "2026-01-01 11:00:00 AEDT  sensor.temp-0" in out


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2026-01-01T00:00:00+00:00", "2026-01-01 11:00:00 AEDT"),
        ("2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        ("above_horizon", "above_horizon"),
        ("20.5", "20.5"),
        (59.37, 59.37),
        (None, None),
    ],
)
def test_localize(value, expected):
    """Only timestamps that carry a timezone are converted."""
    assert run.localize(value, ZoneInfo("Australia/Sydney")) == expected


def test_localize_without_timezone():
    """Without --tz values are shown as received."""
    assert run.localize("2026-01-01T00:00:00+00:00", None) == (
        "2026-01-01T00:00:00+00:00"
    )


@pytest.mark.parametrize(
    "argv", [["sensor.temp=bogus"], ["temp"], ["--tz", "Mars/Base"]]
)
def test_invalid_arguments(argv):
    """Invalid arguments give a usage error."""
    with pytest.raises(SystemExit) as exc_info:
        run.main(argv)
    assert exc_info.value.code == 2


def test_api_error():
    """A failed request exits with a message instead of a traceback."""
    with patch.object(HassApiClient, "get_data", side_effect=APIError("no route")):
        with pytest.raises(SystemExit, match="no route"):
            run.main([])
