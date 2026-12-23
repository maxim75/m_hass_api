"""One-off requests to the Home Assistant WebSocket API."""

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

import websocket

from m_hass_api.hass_api_client import APIError


class HassWebSocket:
    """A logged-in WebSocket connection for request and reply calls.

    Example:
        >>> with HassWebSocket("http://homeassistant.local:8123", token) as ws:
        ...     ws.call("config/area_registry/list")
    """

    def __init__(self, base_url: str, api_key: str, timeout: int = 30):
        # http -> ws, https -> wss
        self.url = base_url.rstrip("/").replace("http", "ws", 1) + "/api/websocket"
        self.api_key = api_key
        self.timeout = timeout
        self.connection: Optional[websocket.WebSocket] = None
        self.last_id = 0

    def __enter__(self) -> "HassWebSocket":
        try:
            self.connection = websocket.create_connection(
                self.url, timeout=self.timeout
            )
        except (OSError, websocket.WebSocketException) as e:
            raise APIError(f"Failed to connect to {self.url}: {e}") from e
        try:
            self._receive()  # auth_required
            self._send({"type": "auth", "access_token": self.api_key})
            if self._receive().get("type") != "auth_ok":
                raise APIError("Home Assistant refused the access token", 401)
        except BaseException:
            self.connection.close()
            raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.connection.close()

    def _send(self, message: Dict[str, Any]) -> None:
        try:
            self.connection.send(json.dumps(message))
        except (OSError, websocket.WebSocketException) as e:
            raise APIError(f"Lost the connection to {self.url}: {e}") from e

    def _receive(self) -> Dict[str, Any]:
        try:
            return json.loads(self.connection.recv())
        except (OSError, ValueError, websocket.WebSocketException) as e:
            raise APIError(f"No valid reply from {self.url}: {e}") from e

    def call(self, type: str, **params: Any) -> Any:
        """Send a command and return its result.

        Raises:
            APIError: If the connection fails or Home Assistant refuses the command.
        """
        self.last_id += 1
        self._send({"id": self.last_id, "type": type, **params})
        while True:
            reply = self._receive()
            if reply.get("id") == self.last_id and reply.get("type") == "result":
                break
        if not reply.get("success"):
            message = (reply.get("error") or {}).get("message", "unknown error")
            raise APIError(f"Home Assistant refused {type}: {message}")
        return reply.get("result")


def get_statistics(
    ws: HassWebSocket, entity_ids: List[str], start: datetime, end: datetime
) -> Dict[str, List[Dict[str, Any]]]:
    """Return hourly long-term statistics per entity."""
    return ws.call(
        "recorder/statistics_during_period",
        period="hour",
        statistic_ids=entity_ids,
        start_time=start.isoformat(),
        end_time=end.isoformat(),
        types=["min", "max", "mean", "change"],
    )


def get_aliases(ws: HassWebSocket, entity_ids: List[str]) -> Dict[str, List[str]]:
    """Return the aliases set in Home Assistant per entity."""
    entries = ws.call("config/entity_registry/get_entries", entity_ids=entity_ids)
    # A null alias stands for the entity's own name
    return {
        entity_id: [a for a in (entry or {}).get("aliases", []) if a]
        for entity_id, entry in entries.items()
    }
