"""Turn Home Assistant data into rows for the MCP server's tables."""

import json
import math
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from typing import Any, Dict, List, Optional, Tuple

# Table name -> (column, DuckDB type). Rows below follow this order.
COLUMNS: Dict[str, List[Tuple[str, str]]] = {
    "entities": [
        ("entity_id", "VARCHAR"),
        ("name", "VARCHAR"),
        ("aliases", "VARCHAR"),
        ("unit", "VARCHAR"),
        ("device_class", "VARCHAR"),
        ("state_class", "VARCHAR"),
        ("state", "VARCHAR"),
        ("value", "DOUBLE"),
        ("last_updated", "TIMESTAMPTZ"),
        ("attributes", "JSON"),
    ],
    "history": [
        ("entity_id", "VARCHAR"),
        ("time", "TIMESTAMPTZ"),
        ("state", "VARCHAR"),
        ("value", "DOUBLE"),
        ("used", "DOUBLE"),
        ("attributes", "JSON"),
    ],
    "hourly": [
        ("entity_id", "VARCHAR"),
        ("time", "TIMESTAMPTZ"),
        ("min", "DOUBLE"),
        ("max", "DOUBLE"),
        ("mean", "DOUBLE"),
        ("used", "DOUBLE"),
    ],
}

# These can hold working access tokens, for example for cameras
SECRET_ATTRIBUTES = {"access_token", "entity_picture"}


def to_number(state: Optional[str]) -> Optional[float]:
    """Return a state as a finite number, or None if it isn't one."""
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def meter_use(
    values: List[Optional[float]],
    state_class: Optional[str],
    last_resets: Optional[List[Optional[str]]] = None,
) -> List[Optional[float]]:
    """Return the increase since the previous reading for meters.

    After a reset the new value counts as use. As in Home Assistant's own statistics,
    a total_increasing meter was reset if it dropped by more than 10%, and a total
    meter if its last_reset attribute changed.
    """
    used: List[Optional[float]] = []
    previous = None
    previous_reset = None
    for value, last_reset in zip(
        values, last_resets or [None] * len(values), strict=True
    ):
        if value is None or previous is None or state_class not in (
            "total",
            "total_increasing",
        ):
            used.append(None)
        elif state_class == "total_increasing" and value < 0.9 * previous:
            used.append(value)
        elif (
            state_class == "total"
            and last_reset is not None
            and last_reset != previous_reset
        ):
            used.append(value)
        else:
            used.append(value - previous)
        if value is not None:
            previous = value
            previous_reset = last_reset or previous_reset
    return used


def clean_attributes(attributes: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return attributes as JSON text, without the ones that can hold tokens."""
    if attributes is None:
        return None
    return json.dumps(
        {k: v for k, v in attributes.items() if k not in SECRET_ATTRIBUTES}
    )


def entity_rows(
    states: List[Dict[str, Any]], aliases: Dict[str, List[str]]
) -> List[Tuple]:
    """Build rows for the entities table."""
    rows = []
    for state in states:
        entity_id = state["entity_id"]
        attributes = state.get("attributes") or {}
        rows.append(
            (
                entity_id,
                attributes.get("friendly_name") or entity_id,
                ", ".join(aliases.get(entity_id, [])),
                attributes.get("unit_of_measurement"),
                attributes.get("device_class"),
                attributes.get("state_class"),
                state["state"],
                to_number(state["state"]),
                datetime.fromisoformat(state["last_updated"]),
                clean_attributes(attributes),
            )
        )
    return rows


def history_rows(
    history: List[List[Dict[str, Any]]],
    state_classes: Dict[str, Optional[str]],
    start: datetime,
    keep_attributes: bool = True,
) -> List[Tuple]:
    """Build rows for the history table.

    The first reading can be one from before start that was still in force, so it
    is moved to start.
    """
    rows = []
    for changes in history:
        if not changes:
            continue
        entity_id = changes[0]["entity_id"]
        timed = sorted(
            (
                (max(datetime.fromisoformat(c["last_updated"]), start), c)
                for c in changes
            ),
            key=lambda item: item[0],
        )
        values = [to_number(c["state"]) for _, c in timed]
        resets = [(c.get("attributes") or {}).get("last_reset") for _, c in timed]
        used = meter_use(values, state_classes.get(entity_id), resets)
        for (time, c), value, use in zip(timed, values, used, strict=True):
            rows.append(
                (
                    entity_id,
                    time,
                    c["state"],
                    value,
                    use,
                    clean_attributes(c.get("attributes")) if keep_attributes else None,
                )
            )
    return rows


def hourly_rows(statistics: Dict[str, List[Dict[str, Any]]]) -> List[Tuple]:
    """Build rows for the hourly table from long-term statistics."""
    return [
        (
            entity_id,
            datetime.fromtimestamp(hour["start"] / 1000, timezone.utc),
            hour.get("min"),
            hour.get("max"),
            hour.get("mean"),
            hour.get("change"),
        )
        for entity_id, hours in statistics.items()
        for hour in hours
    ]


def match_entities(rows: List[Tuple], search: str, limit: int) -> List[Tuple]:
    """Return entities that match every word, or else the ones matching most words.

    An exact name or alias comes first, and entities without a current state last.
    """
    words = search.lower().split()
    if not words:
        return rows[:limit]
    scored = []
    for row in rows:
        entity_id, name, aliases, unit, device_class = row[:5]
        fields = (
            entity_id.replace("_", " ").replace(".", " "),
            entity_id,
            name,
            aliases,
            unit,
            device_class,
        )
        text = "\n".join(str(field) for field in fields if field).lower()
        score = sum(word in text for word in words)
        if score:
            names = [name, *(aliases or "").split(",")]
            exact = any(name.lower().split() == words for name in names)
            alive = row[6] not in ("unavailable", "unknown")
            scored.append(((score, exact, alive), row))
    if any(rank[0] == len(words) for rank, _ in scored):
        scored = [item for item in scored if item[0][0] == len(words)]
    # Stable, also in reverse: keeps the order within a rank
    scored.sort(key=lambda item: item[0], reverse=True)
    return [row for _, row in scored[:limit]]


def is_allowed(entity_id: str, patterns: List[str]) -> bool:
    """Tell whether an entity ID matches any of the patterns."""
    return any(fnmatchcase(entity_id, pattern) for pattern in patterns)
