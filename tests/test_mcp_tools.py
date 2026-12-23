"""Tests for the MCP tools against a fake Home Assistant."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("mcp")

import mcp  # noqa: E402

from m_hass_api import mcp_tools  # noqa: E402
from m_hass_api.hass_api_client import APIError, HassApiClient  # noqa: E402
from m_hass_api.mcp_query import run_locked  # noqa: E402
from m_hass_api.mcp_tools import EntityService, build_server  # noqa: E402

pytestmark = pytest.mark.anyio

SYDNEY = ZoneInfo("Australia/Sydney")
NOW = datetime(2026, 12, 24, 10, 0, tzinfo=SYDNEY)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def state(entity_id, value, **attributes):
    return {
        "entity_id": entity_id,
        "state": value,
        "attributes": attributes,
        "last_updated": "2026-12-23T22:00:00+00:00",
    }


def change(value, time, **attributes):
    return {"state": value, "last_updated": time, "attributes": attributes}


class FakeHomeAssistant:
    """Answers like Home Assistant and records the requests."""

    def __init__(self):
        self.requests = []
        self.error = None
        self.states = [
            state(
                "sensor.outdoor_temp",
                "24.1",
                friendly_name="Outdoor temperature",
                unit_of_measurement="°C",
                state_class="measurement",
            ),
            state(
                "sensor.water_total",
                "1020",
                friendly_name="Water",
                state_class="total_increasing",
            ),
            state("person.max", "not_home", latitude=-33.8, entity_picture="/x?t=1"),
        ]
        self.history = {
            "sensor.outdoor_temp": [
                change("20", "2026-12-22T13:00:00+00:00"),
                change("31.4", "2026-12-23T04:42:00+00:00"),  # 15:42 in Sydney
                change("18", "2026-12-23T12:00:00+00:00"),
            ],
            "sensor.water_total": [
                change("600", "2026-12-20T13:00:00+00:00"),  # Monday 00:00
                change("1000", "2026-12-21T01:00:00+00:00"),
                change("12", "2026-12-21T05:00:00+00:00"),  # reset
            ],
            "person.max": [
                change("not_home", "2026-12-22T13:00:00+00:00", latitude=-33.8),
                change("not_home", "2026-12-23T01:00:00+00:00", latitude=-34.5),
            ],
        }
        self.statistics = {}
        self.aliases = {"sensor.outdoor_temp": ["Garden"]}

    def get_data(self, endpoint="", **params):
        self.requests.append((endpoint, params))
        if self.error:
            raise self.error
        if endpoint == "/api/config":
            return {"time_zone": "Australia/Sydney"}
        if endpoint == "/api/states":
            return self.states
        assert endpoint.startswith("/api/history/period/")
        return [
            [{"entity_id": e, **c} for c in self.history[e]]
            for e in params["filter_entity_id"].split(",")
            if self.history.get(e)
        ]

    def fetched(self, prefix):
        return [params for path, params in self.requests if path.startswith(prefix)]


@pytest.fixture
def ha(monkeypatch):
    fake = FakeHomeAssistant()

    class FakeWebSocket:
        def __init__(self, base_url, api_key):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(
        HassApiClient, "get_data", lambda self, path="", **p: fake.get_data(path, **p)
    )
    monkeypatch.setattr(mcp_tools, "HassWebSocket", FakeWebSocket)
    monkeypatch.setattr(mcp_tools, "get_aliases", lambda ws, ids: fake.aliases)

    def get_statistics(ws, ids, start, end):
        fake.requests.append(("statistics", {"ids": ids, "start": start, "end": end}))
        return {e: fake.statistics[e] for e in ids if e in fake.statistics}

    monkeypatch.setattr(mcp_tools, "get_statistics", get_statistics)
    monkeypatch.setattr(mcp_tools, "current_time", lambda tz: NOW.astimezone(tz))
    # Same query code, without starting a process per test
    monkeypatch.setattr(mcp_tools, "run_query", run_locked)
    return fake


@pytest.fixture
def call(ha):
    """Call a tool through a real MCP client."""

    async def call_tool(tool, patterns=("*",), **arguments):
        service = EntityService("http://ha:8123", "secret-token", list(patterns))
        async with mcp.Client(build_server(service)) as client:
            result = await client.call_tool(tool, arguments)
        text = result.content[0].text
        assert "secret-token" not in text
        return text if result.is_error else json.loads(text)

    return call_tool


async def query(call, sql, entities, start="2026-12-23", end="2026-12-24", **more):
    return await call(
        "query_entities", sql=sql, entities=entities, start=start, end=end, **more
    )


async def test_lists_two_read_only_tools(ha):
    server = build_server(EntityService("http://ha", "t", ["*"]))
    async with mcp.Client(server) as client:
        tools = (await client.list_tools()).tools
    assert {tool.name for tool in tools} == {"find_entities", "query_entities"}
    assert all(tool.annotations.read_only_hint for tool in tools)


async def test_maximum_and_when(call):
    result = await query(
        call,
        "SELECT MAX(value), arg_max(time, value) FROM history "
        "WHERE entity_id = 'sensor.outdoor_temp'",
        ["sensor.outdoor_temp"],
    )
    assert result["rows"] == [[31.4, "2026-12-23T15:42:00+11:00"]]
    assert result["timezone"] == "Australia/Sydney"
    assert result["now"] == "2026-12-24T10:00:00+11:00"
    assert result["tables"] == {"sensor.outdoor_temp": ["history"]}
    assert result["warnings"] == []


async def test_litres_on_monday(call):
    result = await query(
        call,
        "SELECT SUM(used) FROM history WHERE entity_id = 'sensor.water_total'",
        ["sensor.water_total"],
        "2026-12-21",
        "2026-12-22",
    )
    assert result["rows"] == [[412]]


async def test_history_request(call, ha):
    await query(call, "SELECT 1", ["sensor.outdoor_temp", "sensor.water_total"])
    path = [path for path, _ in ha.requests if "history" in path][0]
    assert path == "/api/history/period/2026-12-22T13:00:00Z"
    assert ha.fetched("/api/history") == [
        {
            "filter_entity_id": "sensor.outdoor_temp,sensor.water_total",
            "end_time": "2026-12-23T13:00:00Z",
            "no_attributes": "1",
        }
    ]


async def test_find_by_alias_with_current_value(call):
    result = await call("find_entities", search="garden")
    assert result["now"] == "2026-12-24T10:00:00+11:00"
    assert result["total"] == 1
    entity = result["entities"][0]
    assert entity["entity_id"] == "sensor.outdoor_temp"
    assert entity["value"] == 24.1
    assert entity["unit"] == "°C"
    assert entity["last_updated"] == "2026-12-24T09:00:00+11:00"


async def test_find_lists_attribute_names_only(call):
    result = await call("find_entities", search="person")
    entity = result["entities"][0]
    assert entity["attributes"] == ["latitude"]
    assert "-33.8" not in json.dumps(result)


async def test_find_says_when_there_are_more(call):
    result = await call("find_entities", search="", limit=1)
    assert len(result["entities"]) == 1
    assert result["total"] == 3


async def test_find_hides_disallowed(call):
    result = await call("find_entities", patterns=["sensor.*"], search="")
    assert [e["entity_id"] for e in result["entities"]] == [
        "sensor.outdoor_temp",
        "sensor.water_total",
    ]


async def test_current_attributes(call, ha):
    result = await call(
        "query_entities",
        sql="SELECT CAST(attributes->>'latitude' AS DOUBLE) FROM entities "
        "WHERE entity_id = 'person.max'",
        entities=["person.max"],
    )
    assert result["rows"] == [[-33.8]]
    assert ha.fetched("/api/history") == ha.fetched("statistics") == []


async def test_current_values_need_no_entity_list(call):
    result = await call(
        "query_entities",
        sql="SELECT entity_id FROM entities WHERE state = 'not_home'",
    )
    assert result["rows"] == [["person.max"]]


async def test_disallowed_entities_are_not_in_the_table(call):
    result = await call(
        "query_entities", patterns=["sensor.*"], sql="SELECT COUNT(*) FROM entities"
    )
    assert result["rows"] == [[2]]


async def test_past_attributes(call, ha):
    result = await query(
        call,
        "SELECT CAST(attributes->>'latitude' AS DOUBLE) FROM history ORDER BY time",
        ["person.max"],
        attributes=True,
    )
    assert result["rows"] == [[-33.8], [-34.5]]
    params = ha.fetched("/api/history")[0]
    assert params["significant_changes_only"] == "0"
    assert "no_attributes" not in params


async def test_sql_uses_history_attributes_without_flag_warns(call):
    result = await query(
        call, "SELECT attributes->>'latitude' FROM history", ["person.max"]
    )
    assert any("attributes" in warning for warning in result["warnings"])


async def test_disallowed_entity(call, ha):
    error = await query(
        call, "SELECT 1", ["sensor.water_total"], patterns=["sensor.outdoor_*"]
    )
    assert "sensor.water_total" in error and "find_entities" in error
    assert ha.requests == []


async def test_unknown_entity(call, ha):
    error = await query(call, "SELECT 1", ["sensor.nope"])
    assert "sensor.nope" in error and "find_entities" in error
    assert ha.fetched("/api/history") == []


async def test_unlisted_entity_in_sql_warns(call):
    result = await query(
        call,
        "SELECT COUNT(*) FROM history WHERE entity_id = 'sensor.water_total'",
        ["sensor.outdoor_temp"],
    )
    assert any("sensor.water_total" in warning for warning in result["warnings"])


async def test_history_without_dates_warns(call):
    result = await call(
        "query_entities",
        sql="SELECT COUNT(*) FROM history",
        entities=["sensor.outdoor_temp"],
    )
    assert any("start and end" in warning for warning in result["warnings"])


async def test_no_data_warns(call, ha):
    ha.history = {}
    result = await query(
        call, "SELECT COUNT(*) FROM history", ["sensor.outdoor_temp"]
    )
    assert result["tables"] == {"sensor.outdoor_temp": []}
    assert any("sensor.outdoor_temp" in warning for warning in result["warnings"])


async def test_end_in_future(call):
    result = await query(
        call,
        "SELECT COUNT(*) FROM history",
        ["sensor.outdoor_temp"],
        "2026-12-24",
        "2026-12-25",
    )
    assert result["rows"] == [[3]]


def hours(first, count):
    return [
        {"start": (first + timedelta(hours=i)).timestamp() * 1000, "mean": 1, "max": 2}
        for i in range(count)
    ]


async def test_long_range_uses_hourly(call, ha):
    ha.statistics = {
        "sensor.outdoor_temp": hours(datetime(2026, 10, 25, tzinfo=timezone.utc), 5)
    }
    result = await query(
        call,
        "SELECT MAX(max) FROM hourly",
        ["sensor.outdoor_temp"],
        "2026-10-25",
        "2026-12-24",
    )
    assert result["rows"] == [[2]]
    assert result["tables"] == {"sensor.outdoor_temp": ["hourly"]}
    assert ha.fetched("/api/history") == []
    assert any("31 days" in warning for warning in result["warnings"])


async def test_warns_when_history_starts_late(call, ha):
    """Part of the period was already deleted, so MAX(value) would mislead."""
    ha.statistics = {
        "sensor.outdoor_temp": hours(datetime(2026, 12, 10, tzinfo=timezone.utc), 400)
    }
    result = await query(
        call,
        "SELECT MAX(value) FROM history",
        ["sensor.outdoor_temp"],
        "2026-12-10",
        "2026-12-24",
    )
    assert any(
        "2026-12-23" in warning and "hourly" in warning
        for warning in result["warnings"]
    )


@pytest.mark.parametrize(
    "arguments, message",
    [
        (dict(entities=[]), "1 to 10"),
        (dict(entities=["sensor.outdoor_temp"] * 11), "1 to 10"),
        (dict(start="yesterday"), "2026-12-23"),
        (dict(end=None), "both"),
        (dict(start="2026-12-24", end="2026-12-23"), "before"),
        (dict(start="2025-12-01", end="2026-12-24"), "366 days"),
        (dict(start="2027-01-01", end="2027-01-02"), "future"),
        (dict(sql="DELETE FROM history"), "SELECT"),
    ],
)
async def test_bad_input(call, arguments, message):
    good = dict(
        sql="SELECT 1",
        entities=["sensor.outdoor_temp"],
        start="2026-12-23",
        end="2026-12-24",
    )
    error = await call("query_entities", **{**good, **arguments})
    assert isinstance(error, str)
    assert message in error


@pytest.mark.parametrize(
    "error, message",
    [
        (APIError("connection to http://ha failed"), "reach"),
        (APIError("401", 401), "HA_TOKEN"),
        (APIError("500", 500), "500"),
    ],
)
async def test_home_assistant_errors(call, ha, error, message):
    ha.error = error
    assert message in await call("find_entities", search="x")


async def test_warns_when_history_starts_late_without_hourly(call):
    result = await query(
        call,
        "SELECT COUNT(*) FROM history",
        ["person.max"],
        "2026-12-10",
        "2026-12-24",
    )
    assert result["tables"] == {"person.max": ["history"]}
    assert any(
        "only starts at 2026-12-23T00:00" in warning for warning in result["warnings"]
    )


@pytest.mark.parametrize("dates", [("2026-12-23", "2026-12-24"), (None, None)])
@pytest.mark.parametrize("entity_id", ["sensor.outdor_temp", "lock.front_door"])
async def test_misspelled_or_hidden_entity_in_sql_warns(call, ha, dates, entity_id):
    ha.states.append(state("lock.front_door", "locked"))
    result = await query(
        call,
        f"SELECT COUNT(*) FROM entities WHERE entity_id = '{entity_id}'",
        ["sensor.outdoor_temp"],
        *dates,
        patterns=["sensor.*"],
    )
    assert result["rows"] == [[0]]
    assert result["warnings"] == [
        f"{entity_id} is in the SQL but doesn't exist or isn't accessible. "
        "Use find_entities to get the exact entity ID."
    ]


async def test_numbers_in_sql_are_not_entities(call):
    result = await query(call, "SELECT '31.4', 'a.b c'", ["sensor.outdoor_temp"])
    assert result["warnings"] == []


async def test_empty_history_points_to_hourly(call, ha):
    ha.history = {}
    ha.statistics = {
        "sensor.outdoor_temp": hours(datetime(2026, 12, 6, 13, tzinfo=timezone.utc), 24)
    }
    arguments = (["sensor.outdoor_temp"], "2026-12-07", "2026-12-08")
    result = await query(call, "SELECT MAX(value) FROM history", *arguments)
    assert result["warnings"] == [
        "history has no data for sensor.outdoor_temp in this period, but hourly does."
    ]
    result = await query(call, "SELECT MAX(max) FROM hourly", *arguments)
    assert result["warnings"] == []


async def test_empty_hourly_points_to_history(call):
    result = await query(call, "SELECT COUNT(*) FROM hourly", ["person.max"])
    assert result["warnings"] == [
        "hourly has no data for person.max in this period, but history does."
    ]


async def test_total_meter_with_last_reset(call, ha):
    monday, tuesday = "2026-12-20T13:00:00+00:00", "2026-12-21T13:00:00+00:00"
    ha.states.append(
        state("sensor.cost", "432", state_class="total", last_reset=tuesday)
    )
    ha.history["sensor.cost"] = [
        change("480", "2026-12-21T12:00:00+00:00", last_reset=monday),
        change("0", tuesday, last_reset=tuesday),
        change("432", "2026-12-22T12:00:00+00:00", last_reset=tuesday),
    ]
    result = await query(
        call,
        "SELECT SUM(used), COUNT(attributes) FROM history",
        ["sensor.cost"],
        "2026-12-21",
        "2026-12-23",
    )
    assert result["rows"] == [[432, 0]]  # and attributes stay NULL, not asked for
    assert "no_attributes" not in ha.fetched("/api/history")[0]


async def test_history_attributes_are_null_unless_requested(call, ha):
    """Home Assistant answers with {} when it is asked to leave them out."""
    ha.history["person.max"] = [change("home", "2026-12-23T01:00:00+00:00")]
    result = await query(call, "SELECT attributes FROM history", ["person.max"])
    assert result["rows"] == [[None]]


async def test_description_explains_counts_and_averages(ha):
    server = build_server(EntityService("http://ha", "t", ["*"]))
    async with mcp.Client(server) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    description = tools["query_entities"].description
    assert "LAG(state)" in description
    assert "AVG(mean)" in description
