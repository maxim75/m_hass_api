"""A tiny Home Assistant on a real port, for end-to-end tests."""

import base64
import hashlib
import json
import struct
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "fake-ha-token"
STATES = [
    {
        "entity_id": "sensor.outdoor_temp",
        "state": "24.1",
        "attributes": {"friendly_name": "Outdoor temperature"},
        "last_updated": "2026-12-23T22:00:00+00:00",
    }
]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/websocket":
            return self.websocket()
        if self.headers["Authorization"] != f"Bearer {TOKEN}":
            return self.send_error(401)
        body = json.dumps(
            {"time_zone": "Australia/Sydney"} if self.path == "/api/config" else STATES
        ).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def websocket(self):
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        self.protocol_version = "HTTP/1.1"
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True

        self.write_frame({"type": "auth_required"})
        self.read_frame()
        self.write_frame({"type": "auth_ok"})
        while request := self.read_frame():
            result = {e: {"aliases": ["Garden"]} for e in request["entity_ids"]}
            self.write_frame(
                {
                    "id": request["id"],
                    "type": "result",
                    "success": True,
                    "result": result,
                }
            )

    def write_frame(self, message):
        data = json.dumps(message).encode()
        self.wfile.write(struct.pack("!BBH", 0x81, 126, len(data)) + data)

    def read_frame(self):
        """Return the next message, or None when the client leaves."""
        head = self.rfile.read(2)
        if len(head) < 2 or head[0] & 0x0F != 1:
            return None
        length = head[1] & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self.rfile.read(2))
        mask = self.rfile.read(4)
        data = self.rfile.read(length)
        return json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(data)))


@contextmanager
def fake_home_assistant():
    """Run it in the background and yield its address."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
