"""Tests for turning Home Assistant data into table rows."""

import json
from datetime import datetime, timezone

import pytest

from m_hass_api.mcp_data import (
    COLUMNS,
    clean_attributes,
    entity_rows,
    history_rows,
    hourly_rows,
    is_allowed,
    match_entities,
    meter_use,
    to_number,
)


def as_dicts(table, rows):
    names = [name for name, _ in COLUMNS[table]]
    return [dict(zip(names, row, strict=True)) for row in rows]


def state(entity_id, value="1", **attributes):
    return {
        "entity_id": entity_id,
        "state": value,
        "attributes": attributes,
        "last_updated": "2026-12-23T01:00:00+00:00",
    }


def change(entity_id, value, time, **attributes):
    return {
        "entity_id": entity_id,
        "state": value,
        "last_updated": time,
        "attributes": attributes,
    }


@pytest.mark.parametrize(
    "text, number",
    [
        ("21.5", 21.5),
        ("-3", -3.0),
        ("unavailable", None),
        ("", None),
        (None, None),
        ("nan", None),
        ("inf", None),
    ],
)
def test_to_number(text, number):
    assert to_number(text) == number


@pytest.mark.parametrize(
    "values, state_class, expected",
    [
        ([10, 12, 15], "total_increasing", [None, 2, 3]),
        ([1000, 5, 8], "total_increasing", [None, 5, 3]),  # reset
        ([100, 99, 101], "total_increasing", [None, -1, 2]),  # small drop, no reset
        ([10, None, 12], "total_increasing", [None, None, 2]),  # unavailable
        ([10, 4], "total", [None, -6]),
        ([20.5, 21.0], "measurement", [None, None]),
        ([1, 2], None, [None, None]),
        ([], "total", []),
    ],
)
def test_meter_use(values, state_class, expected):
    assert meter_use(values, state_class) == expected


def test_clean_attributes():
    text = clean_attributes(
        {"latitude": -33.8, "access_token": "x", "entity_picture": "/a?token=x"}
    )
    assert json.loads(text) == {"latitude": -33.8}
    assert clean_attributes(None) is None


START = datetime(2026, 12, 23, tzinfo=timezone.utc)


def test_history_rows_moves_carried_over_reading_to_start():
    rows = history_rows(
        [
            [
                change("sensor.a", "10", "2026-12-22T20:00:00+00:00"),
                change("sensor.a", "12", "2026-12-23T05:00:00+00:00"),
            ]
        ],
        {"sensor.a": "total_increasing"},
        START,
    )
    first, second = as_dicts("history", rows)
    assert first["time"] == START
    assert first["used"] is None
    assert second["time"] == datetime(2026, 12, 23, 5, tzinfo=timezone.utc)
    assert second["used"] == 2


def test_history_rows_sorted_per_entity():
    rows = as_dicts(
        "history",
        history_rows(
            [
                [
                    change("sensor.a", "12", "2026-12-23T02:00:00+00:00"),
                    change("sensor.a", "10", "2026-12-23T01:00:00+00:00"),
                ],
                [change("sensor.b", "500", "2026-12-23T03:00:00+00:00")],
            ],
            {"sensor.a": "total_increasing", "sensor.b": "total_increasing"},
            START,
        ),
    )
    assert [(r["entity_id"], r["value"], r["used"]) for r in rows] == [
        ("sensor.a", 10, None),
        ("sensor.a", 12, 2),
        ("sensor.b", 500, None),
    ]


def test_history_rows_attributes_and_missing_ones():
    with_position = change(
        "person.max", "not_home", "2026-12-23T01:00:00+00:00", latitude=-33.8
    )
    without = change("person.max", "home", "2026-12-23T02:00:00+00:00")
    del without["attributes"]  # Home Assistant leaves them out on request
    rows = as_dicts("history", history_rows([[with_position, without]], {}, START))
    assert json.loads(rows[0]["attributes"]) == {"latitude": -33.8}
    assert rows[1]["attributes"] is None


def test_hourly_rows():
    rows = as_dicts(
        "hourly",
        hourly_rows(
            {
                "sensor.a": [{"start": 1782000000000, "min": 1, "max": 3, "mean": 2}],
                "sensor.b": [{"start": 1782000000000, "change": 7.5}],
            }
        ),
    )
    time = datetime.fromtimestamp(1782000000, timezone.utc)
    assert rows == [
        dict(entity_id="sensor.a", time=time, min=1, max=3, mean=2, used=None),
        dict(entity_id="sensor.b", time=time, min=None, max=None, mean=None, used=7.5),
    ]


def test_entity_rows():
    row = as_dicts(
        "entities",
        entity_rows(
            [
                state(
                    "sensor.a",
                    "21.5",
                    friendly_name="Outdoor",
                    unit_of_measurement="°C",
                    device_class="temperature",
                    state_class="measurement",
                )
            ],
            {"sensor.a": ["Garden", "Yard"]},
        ),
    )[0]
    assert json.loads(row.pop("attributes"))["unit_of_measurement"] == "°C"
    assert row == {
        "entity_id": "sensor.a",
        "name": "Outdoor",
        "aliases": "Garden, Yard",
        "unit": "°C",
        "device_class": "temperature",
        "state_class": "measurement",
        "state": "21.5",
        "value": 21.5,
        "last_updated": datetime(2026, 12, 23, 1, tzinfo=timezone.utc),
    }


def test_entity_rows_without_optional_fields():
    row = as_dicts("entities", entity_rows([state("sensor.a")], {}))[0]
    assert row["name"] == "sensor.a"
    assert row["aliases"] == ""
    assert row["unit"] is None


def ids(rows):
    return [row[0] for row in rows]


ROWS = entity_rows(
    [
        state("sensor.tx07_t"),
        state("sensor.indoor", friendly_name="Indoor temperature"),
        state("sensor.outdoor_temp", friendly_name="Outdoor temperature"),
        state("sensor.outdoor_light"),
    ],
    {"sensor.tx07_t": ["Garden"]},
)


def test_match_by_alias():
    assert ids(match_entities(ROWS, "garden", 20)) == ["sensor.tx07_t"]


def test_match_needs_all_words():
    assert ids(match_entities(ROWS, "Outdoor  TEMPERATURE", 20)) == [
        "sensor.outdoor_temp"
    ]


def test_match_falls_back_to_most_words():
    assert ids(match_entities(ROWS, "outdoor temperature sunny", 20)) == [
        "sensor.outdoor_temp",
        "sensor.indoor",
        "sensor.outdoor_light",
    ]


def test_match_nothing():
    assert match_entities(ROWS, "zzz", 20) == []


def test_match_empty_search_lists_all_up_to_limit():
    assert ids(match_entities(ROWS, " ", 2)) == ["sensor.tx07_t", "sensor.indoor"]


@pytest.mark.parametrize(
    "entity_id, patterns, allowed",
    [
        ("sensor.outdoor_temp", ["sensor.outdoor_*"], True),
        ("sensor.other", ["sensor.outdoor_*"], False),
        ("sensor.other", ["light.*", "sensor.other"], True),
        ("sensor.outdoor_temp", ["*"], True),
        ("lock.front_door", ["*"], True),
        ("person.max", ["*"], True),
        ("device_tracker.phone", ["*"], True),
    ],
)
def test_is_allowed(entity_id, patterns, allowed):
    assert is_allowed(entity_id, patterns) is allowed


@pytest.mark.parametrize(
    "values, resets, expected",
    [
        ([480, 0, 432], ["mon", "tue", "tue"], [None, 0, 432]),
        ([480, 5], ["mon", "tue"], [None, 5]),
        ([480, None, 5], ["mon", None, "tue"], [None, None, 5]),
        ([10, 4], ["mon", "mon"], [None, -6]),
        ([10, 4], ["mon", None], [None, -6]),  # losing the attribute isn't a reset
    ],
)
def test_meter_use_with_last_reset(values, resets, expected):
    assert meter_use(values, "total", resets) == expected


def test_last_reset_does_not_matter_for_total_increasing():
    """Home Assistant ignores it for this class too."""
    assert meter_use([10, 12], "total_increasing", ["mon", "tue"]) == [None, 2]


def test_match_puts_exact_names_first_and_unavailable_last():
    rows = entity_rows(
        [
            state("sensor.outdoor_temperature_old", "unavailable"),
            state("sensor.outdoor_temperature_2", "20"),
            state("sensor.gw2000c", "21"),
            state("sensor.roof", "22", friendly_name="Outdoor Temperature"),
        ],
        {"sensor.gw2000c": ["Weather", "outdoor  temperature"]},
    )
    assert ids(match_entities(rows, "Outdoor temperature", 20)) == [
        "sensor.gw2000c",
        "sensor.roof",
        "sensor.outdoor_temperature_2",
        "sensor.outdoor_temperature_old",
    ]
