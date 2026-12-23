"""Tests for running SQL on Home Assistant data in a locked database."""

import json
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("duckdb")

from m_hass_api.mcp_data import meter_use  # noqa: E402
from m_hass_api.mcp_query import QueryError, run_query  # noqa: E402

TZ = "Australia/Sydney"
SYDNEY = ZoneInfo(TZ)


@pytest.fixture(scope="module")
def tables():
    """Four days of readings, one a minute, from 20 to 23 December 2026.

    The temperature peaks at 31.4 at 15:42 on the 23rd. The water meter rises by
    0.3 a minute and is reset on Monday the 21st at 11:40.
    """
    start = datetime(2026, 12, 20, tzinfo=SYDNEY)
    peak = datetime(2026, 12, 23, 15, 42, tzinfo=SYDNEY)
    times = [start + timedelta(minutes=i) for i in range(4 * 1440)]
    water, reading = [], 1000.0
    for i in range(len(times)):
        reading = 0.0 if i == 1440 + 700 else reading + 0.3
        water.append(reading)
    used = meter_use(water, "total_increasing")
    history = [
        ("sensor.outdoor_temp", t, "x", 31.4 if t == peak else 20.0, None, None)
        for t in times
    ]
    history += [
        ("sensor.water_total", t, "x", w, u, None)
        for t, w, u in zip(times, water, used)
    ]
    attributes = json.dumps({"latitude": -33.8, "tracker": "phone"})
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    entity = ("person.max", "Max", "", None, None, None, "home", None, now, attributes)
    return {"entities": [entity], "history": history, "hourly": []}


def test_max_and_when(tables):
    result = run_query(
        "SELECT MAX(value), arg_max(time, value) FROM history "
        "WHERE entity_id = 'sensor.outdoor_temp' "
        "AND CAST(time AS DATE) = '2026-12-23'",
        tables,
        TZ,
    )
    assert result["rows"] == [[31.4, "2026-12-23T15:42:00+11:00"]]
    assert result["truncated"] is False


def test_water_on_monday(tables):
    result = run_query(
        "SELECT SUM(used) AS litres FROM history "
        "WHERE entity_id = 'sensor.water_total' "
        "AND CAST(time AS DATE) = '2026-12-21'",
        tables,
        TZ,
    )
    assert result["columns"] == ["litres"]
    assert result["rows"][0][0] == pytest.approx(1439 * 0.3)


def test_days_are_local(tables):
    result = run_query(
        "SELECT CAST(time AS DATE) AS day, COUNT(*) FROM history "
        "GROUP BY day ORDER BY day",
        tables,
        TZ,
    )
    assert result["rows"] == [[f"2026-12-{day}", 2880] for day in range(20, 24)]


@pytest.mark.parametrize("day, hours", [("2026-10-04", 23), ("2026-04-05", 25)])
def test_clock_change_days(day, hours):
    first = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    hourly = [
        ("sensor.a", first + timedelta(hours=i), None, None, None, 1.0)
        for i in range(-48, 48)
    ]
    result = run_query(
        f"SELECT SUM(used) FROM hourly WHERE CAST(time AS DATE) = '{day}'",
        {"hourly": hourly},
        TZ,
    )
    assert result["rows"] == [[hours]]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM read_csv('secret.csv')",
        "SELECT * FROM 'secret.csv'",
        "SELECT * FROM read_text('secret.csv')",
        "SELECT * FROM glob('*')",
        "SELECT * FROM read_csv('http://127.0.0.1:9/x')",
        "COPY history TO 'out.csv'",
        "ATTACH 'x.db'",
        "INSTALL httpfs",
        "LOAD httpfs",
        "SET enable_external_access=true",
        "SET memory_limit='9GB'",
        "EXPORT DATABASE 'x'",
        "DELETE FROM history",
        "SELECT 1; SELECT 2",
        "",
        "SELEC 1",
        "SELECT nothing FROM history",
    ],
)
def test_refused(sql, tmp_path, monkeypatch):
    (tmp_path / "secret.csv").write_text("a,b\n1,TOPSECRET\n")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(QueryError) as error:
        run_query(sql, {}, TZ)
    assert "TOPSECRET" not in str(error.value)
    assert [path.name for path in tmp_path.iterdir()] == ["secret.csv"]


def test_never_spills_to_disk():
    result = run_query("SELECT current_setting('temp_directory')", {}, TZ)
    assert result["rows"] == [[""]]


def test_settings_stay_locked():
    """Even inside a SELECT, the protections report as on."""
    result = run_query(
        "SELECT current_setting('enable_external_access'), "
        "current_setting('lock_configuration')",
        {},
        TZ,
    )
    assert result["rows"] == [[False, True]]


def test_timeout(tables):
    started = time.monotonic()
    with pytest.raises(QueryError, match="longer than 1 s"):
        run_query(
            "SELECT SUM(a.value * b.value * c.value) "
            "FROM history a, history b, history c",
            tables,
            TZ,
            timeout=1,
        )
    assert time.monotonic() - started < 5


def test_memory_limit(tables):
    with pytest.raises(QueryError, match="memory"):
        run_query("SELECT list(a.value) FROM history a, history b", tables, TZ)


def test_row_limit(tables):
    result = run_query("SELECT * FROM history", tables, TZ)
    assert len(result["rows"]) == 100
    assert result["truncated"] is True


def test_exactly_the_row_limit_is_not_truncated():
    result = run_query("SELECT * FROM range(100)", {}, TZ)
    assert len(result["rows"]) == 100
    assert result["truncated"] is False


def test_json_ready():
    result = run_query(
        "SELECT DATE '2026-12-23', 1.5::DECIMAL(5,1), INTERVAL 90 SECOND, "
        "'nan'::DOUBLE, 'inf'::DOUBLE, TIME '10:00', [1.5, 'nan'::DOUBLE], "
        "{'at': DATE '2026-12-23'}, MAP {DATE '2026-12-23': 1}, 'abc'::BLOB, NULL",
        {},
        TZ,
    )
    json.dumps(result, allow_nan=False)
    row = result["rows"][0]
    assert row[:7] == ["2026-12-23", 1.5, "0:01:30", None, None, "10:00:00", [1.5, None]]
    assert row[7] == {"at": "2026-12-23"}
    assert row[10] is None


def test_attributes(tables):
    result = run_query(
        "SELECT CAST(attributes->>'latitude' AS DOUBLE), attributes->>'missing' "
        "FROM entities WHERE entity_id = 'person.max'",
        tables,
        TZ,
    )
    assert result["rows"] == [[-33.8, None]]


@pytest.mark.parametrize("table", ["entities", "history", "hourly"])
def test_empty_tables(table):
    assert run_query(f"SELECT COUNT(*) FROM {table}", {}, TZ)["rows"] == [[0]]


def test_unavailable_readings_do_not_count():
    at = datetime(2026, 12, 23, tzinfo=timezone.utc)
    history = [
        ("sensor.a", at, "20", 20.0, None, None),
        ("sensor.a", at, "unavailable", None, None, None),
    ]
    result = run_query(
        "SELECT MAX(value), COUNT(value), COUNT(*) FROM history",
        {"history": history},
        TZ,
    )
    assert result["rows"] == [[20.0, 1, 2]]


def test_too_much_data(tables, monkeypatch):
    monkeypatch.setattr("m_hass_api.mcp_query.MEMORY_LIMIT", "500KB")
    with pytest.raises(QueryError, match="fewer entities or days"):
        run_query("SELECT COUNT(*) FROM history", tables, TZ)
