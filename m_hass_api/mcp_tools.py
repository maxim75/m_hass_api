"""The MCP server's tools: find entities and query them with SQL."""

import json
import logging
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from m_hass_api import __version__
from m_hass_api.hass_api_client import APIError, HassApiClient
from m_hass_api.hass_websocket import HassWebSocket, get_aliases, get_statistics
from m_hass_api.mcp_data import (
    COLUMNS,
    entity_rows,
    history_rows,
    hourly_rows,
    is_allowed,
    match_entities,
)
from m_hass_api.mcp_query import QueryError, run_query

logger = logging.getLogger(__name__)

MAX_ENTITIES = 10
MAX_FOUND = 100
MAX_HISTORY_DAYS = 31
MAX_HOURLY_DAYS = 366
AN_HOUR = timedelta(hours=1)

INSTRUCTIONS = """\
Read-only access to a Home Assistant home: current values, history and attributes.
First use find_entities to get the exact entity ID, then query_entities for anything
about the past. Every result has `now`, the home's local date and time: use it to work
out dates like "yesterday" or "Monday"."""

FIND_DESCRIPTION = """\
Find entities by name, alias, entity ID, unit or device class, with their current value.
Use a few words, such as "outdoor temperature". An empty search lists all entities.
Attributes are listed by name; read their values with query_entities."""

QUERY_DESCRIPTION = """\
Run one DuckDB SELECT on Home Assistant data. Returns at most 100 rows, so aggregate.

entities: 1 to 10 exact entity IDs to load history for (from find_entities).
start, end: local dates or date-times; end is exclusive. For all of 23 December use
  2026-12-23 and 2026-12-24. Compare with `now` before working out "yesterday". Leave out
  entities, start and end to query only current values.
attributes: set to true only if the query needs past attributes; it loads more data.

Tables (time columns are TIMESTAMPTZ and dates are local):
entities: current state of every accessible entity
  entity_id, name, aliases, unit, device_class, state_class, state, value (number or NULL),
  last_updated, attributes (JSON)
history: every recorded change, at most 31 days; usually kept for only the last 10 days
  entity_id, time, state, value, used (increase since the previous reading, for meters),
  attributes (JSON, NULL unless attributes=true)
hourly: long-term statistics per hour, at most 366 days per query, kept for years
  entity_id, time (start of the hour), min, max, mean, used (increase, for meters)

For meters always use SUM(used), never MAX(value) - MIN(value), because meters reset.
Prefer history for exact times; with hourly you only know the hour. The current hour is
not in hourly yet. Always read `warnings`.
For averages use AVG(mean) FROM hourly: AVG(value) FROM history is wrong, because it counts
every change equally, however long it lasted.
To count events, compare with the previous state: the first row in history can be the state
that was already in force at start.

Highest value and when:
  SELECT MAX(value), arg_max(time, value) FROM history WHERE entity_id = 'sensor.outdoor_temp'
Water used on a day:
  SELECT SUM(used) FROM history WHERE entity_id = 'sensor.water_total'
    AND CAST(time AS DATE) = '2026-12-21'
Highest value per day, further back:
  SELECT CAST(time AS DATE) AS day, MAX(max) FROM hourly
    WHERE entity_id = 'sensor.outdoor_temp' GROUP BY day ORDER BY day
Average on a day:
  SELECT AVG(mean) FROM hourly WHERE entity_id = 'sensor.outdoor_temp'
    AND CAST(time AS DATE) = '2026-12-23'
How often a door was opened:
  SELECT COUNT(*) FROM (SELECT state, LAG(state) OVER (ORDER BY time) AS before
    FROM history WHERE entity_id = 'binary_sensor.door') WHERE state = 'on' AND before <> 'on'
Current attribute:
  SELECT attributes->>'latitude' FROM entities WHERE entity_id = 'person.max'"""


def current_time(tz: tzinfo) -> datetime:
    """Return the current time in a timezone."""
    return datetime.now(tz)


@contextmanager
def errors_for_agent():
    """Turn expected errors into messages the agent can act on."""
    try:
        yield
    except QueryError as e:
        raise ToolError(str(e)) from e
    except APIError as e:
        logger.error("Home Assistant request failed: %s", e)
        if e.status_code == 401:
            message = "Home Assistant rejected the server's access token (HA_TOKEN)."
        elif e.status_code:
            message = f"Home Assistant answered with error {e.status_code}."
        else:
            message = "The server can't reach Home Assistant, or its reply was invalid."
        raise ToolError(message) from e


def parse_time(text: str, tz: tzinfo) -> datetime:
    """Parse a date or date-time, taken as local unless it has an offset."""
    try:
        value = datetime.fromisoformat(text.strip())
    except ValueError:
        raise ToolError(
            f"{text!r} is not a date. Use 2026-12-23 or 2026-12-23T15:00."
        ) from None
    return value if value.tzinfo else value.replace(tzinfo=tz)


def utc_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mentions(sql: str, word: str) -> bool:
    return re.search(rf"\b{word}\b", sql, re.IGNORECASE) is not None


class EntityService:
    """Answers the tools' questions from one Home Assistant."""

    def __init__(self, base_url: str, api_key: str, patterns: List[str]):
        self.base_url = base_url
        self.api_key = api_key
        self.patterns = patterns
        self._timezone: Optional[ZoneInfo] = None

    def find_entities(self, search: str = "", limit: int = 20) -> Dict[str, Any]:
        """Return matching entities with their current value."""
        with errors_for_agent(), self._client() as client:
            tz = self._get_timezone(client)
            states = self._get_states(client)
            with HassWebSocket(self.base_url, self.api_key) as ws:
                rows = entity_rows(states, self._get_aliases(ws, states))
        found = match_entities(rows, search, len(rows))
        names = [name for name, _ in COLUMNS["entities"]]
        entities = []
        for row in found[: max(1, min(limit, MAX_FOUND))]:
            entity = dict(zip(names, row, strict=True))
            entity["last_updated"] = entity["last_updated"].astimezone(tz).isoformat()
            entity["attributes"] = sorted(json.loads(entity["attributes"] or "{}"))
            entities.append({k: v for k, v in entity.items() if v not in (None, "")})
        return {**self._time_info(tz), "total": len(found), "entities": entities}

    def query_entities(
        self,
        sql: str,
        entities: Optional[List[str]] = None,
        start: Optional[str] = None,
        end: Optional[str] = None,
        attributes: bool = False,
    ) -> Dict[str, Any]:
        """Load what the query needs and run it."""
        entity_ids = list(dict.fromkeys(entities or []))
        for entity_id in entity_ids:
            if not is_allowed(entity_id, self.patterns):
                raise ToolError(
                    f"{entity_id} is not accessible. Use find_entities to see which are."
                )
        if (start is None) != (end is None):
            raise ToolError("Give both start and end, or neither.")
        count = len(entities or [])
        if count > MAX_ENTITIES or (start is not None and count == 0):
            raise ToolError(f"Give 1 to {MAX_ENTITIES} entities.")

        with errors_for_agent(), self._client() as client:
            tz = self._get_timezone(client)
            period = self._parse_period(start, end, tz) if start and end else None
            states = self._get_states(client)
            known = {state["entity_id"]: state for state in states}
            for entity_id in entity_ids:
                if entity_id not in known:
                    raise ToolError(
                        f"{entity_id} doesn't exist. "
                        "Use find_entities to get the exact entity ID."
                    )
            tables: Dict[str, List[Tuple]] = {}
            with HassWebSocket(self.base_url, self.api_key) as ws:
                tables["entities"] = entity_rows(states, self._get_aliases(ws, states))
                if period:
                    tables["hourly"] = hourly_rows(
                        get_statistics(ws, entity_ids, *period)
                    )
            if period and self._fits_history(period):
                tables["history"] = self._get_history(
                    client, entity_ids, known, period, attributes
                )
            result = run_query(sql, tables, str(tz))

        loaded = {
            entity_id: [
                name
                for name in ("history", "hourly")
                if any(row[0] == entity_id for row in tables.get(name, []))
            ]
            for entity_id in (entity_ids if period else [])
        }
        return {
            **self._time_info(tz),
            **result,
            "tables": loaded,
            "warnings": self._warnings(
                sql, entity_ids, known, period, attributes, tables, loaded, tz
            ),
        }

    def _client(self) -> HassApiClient:
        # One per call, since requests sessions aren't safe to share between threads
        return HassApiClient(self.base_url, self.api_key)

    def _get_timezone(self, client: HassApiClient) -> ZoneInfo:
        if self._timezone is None:
            self._timezone = ZoneInfo(client.get_data("/api/config")["time_zone"])
        return self._timezone

    def _get_states(self, client: HassApiClient) -> List[Dict[str, Any]]:
        return [
            state
            for state in client.get_data("/api/states")
            if is_allowed(state["entity_id"], self.patterns)
        ]

    @staticmethod
    def _get_aliases(ws: HassWebSocket, states) -> Dict[str, List[str]]:
        return get_aliases(ws, [state["entity_id"] for state in states])

    @staticmethod
    def _get_history(
        client: HassApiClient,
        entity_ids: List[str],
        known: Dict[str, Dict[str, Any]],
        period: Tuple[datetime, datetime],
        attributes: bool,
    ) -> List[Tuple]:
        start, end = period
        params = {
            "filter_entity_id": ",".join(entity_ids),
            # Without it, Home Assistant returns one day
            "end_time": utc_text(end),
        }
        if attributes:
            # Otherwise changes in attributes only, such as a position, are left out
            params["significant_changes_only"] = "0"
        elif not any(
            # Needed to notice when these meters are reset
            known[entity_id]["attributes"].get("state_class") == "total"
            and known[entity_id]["attributes"].get("last_reset")
            for entity_id in entity_ids
        ):
            params["no_attributes"] = "1"
        history = client.get_data(f"/api/history/period/{utc_text(start)}", **params)
        state_classes = {
            entity_id: known[entity_id]["attributes"].get("state_class")
            for entity_id in entity_ids
        }
        return history_rows(history, state_classes, start, attributes)

    @staticmethod
    def _parse_period(start: str, end: str, tz: ZoneInfo) -> Tuple[datetime, datetime]:
        first, last = parse_time(start, tz), parse_time(end, tz)
        if first >= last:
            raise ToolError("start must be before end. end is exclusive.")
        if first > current_time(tz):
            raise ToolError(f"start is in the future. It is now {current_time(tz)}.")
        if last - first > timedelta(days=MAX_HOURLY_DAYS) + AN_HOUR:
            raise ToolError(f"Ask for at most {MAX_HOURLY_DAYS} days at a time.")
        return first, last

    @staticmethod
    def _fits_history(period: Tuple[datetime, datetime]) -> bool:
        # A month can be an hour longer when the clocks change
        return period[1] - period[0] <= timedelta(days=MAX_HISTORY_DAYS) + AN_HOUR

    @staticmethod
    def _time_info(tz: ZoneInfo) -> Dict[str, str]:
        return {
            "now": current_time(tz).isoformat(timespec="seconds"),
            "timezone": str(tz),
        }

    def _warnings(
        self, sql, entity_ids, known, period, attributes, tables, loaded, tz
    ) -> List[str]:
        """Point out what could make a result look right but be wrong."""
        warnings = []
        uses_past = mentions(sql, "history") or mentions(sql, "hourly")
        if uses_past and not period:
            warnings.append(
                "history and hourly are empty: give entities, start and end to fill them."
            )
        for entity_id in dict.fromkeys(re.findall(r"'([a-z_]+\.[a-z0-9_]+)'", sql)):
            if entity_id not in known:
                warnings.append(
                    f"{entity_id} is in the SQL but doesn't exist or isn't accessible. "
                    "Use find_entities to get the exact entity ID."
                )
            elif uses_past and period and entity_id not in entity_ids:
                warnings.append(
                    f"{entity_id} is in the SQL but not in entities, "
                    "so its past data was not loaded."
                )
        if period and not self._fits_history(period):
            warnings.append(
                f"history is empty because the period is over {MAX_HISTORY_DAYS} days. "
                "Use hourly, or a shorter period."
            )
        if (
            period
            and not attributes
            and mentions(sql, "history")
            and mentions(sql, "attributes")
        ):
            warnings.append("Set attributes=true to load past attributes into history.")
        for entity_id, names in loaded.items():
            if not names:
                warnings.append(f"No recorded data for {entity_id} in this period.")
                continue
            for name, other in (("history", "hourly"), ("hourly", "history")):
                too_long = name == "history" and not self._fits_history(period)
                if name not in names and mentions(sql, name) and not too_long:
                    warnings.append(
                        f"{name} has no data for {entity_id} in this period, "
                        f"but {other} does."
                    )
            if "history" not in names:
                continue
            first = min(row[1] for row in tables["history"] if row[0] == entity_id)
            if first - period[0] > AN_HOUR:
                since = first.astimezone(tz).isoformat(timespec="seconds")
                hint = "; use hourly for the time before" if "hourly" in names else ""
                warnings.append(f"history for {entity_id} only starts at {since}{hint}.")
        return warnings


def build_server(service: EntityService) -> MCPServer:
    """Create the MCP server with its two tools."""
    server = MCPServer(
        "Home Assistant", instructions=INSTRUCTIONS, version=__version__
    )
    read_only = ToolAnnotations(read_only_hint=True)
    server.tool(description=FIND_DESCRIPTION, annotations=read_only)(
        service.find_entities
    )
    server.tool(description=QUERY_DESCRIPTION, annotations=read_only)(
        service.query_entities
    )
    return server
