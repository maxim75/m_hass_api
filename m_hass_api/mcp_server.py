"""Command line entry point: an MCP server for Home Assistant entities."""

import argparse
import hmac
import logging
import os
import sys

from dotenv import find_dotenv, load_dotenv


class RequireToken:
    """ASGI middleware that refuses requests without the right bearer token."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                headers = [
                    (b"content-type", b"text/plain"),
                    (b"www-authenticate", b"Bearer"),
                ]
                await send(
                    {"type": "http.response.start", "status": 401, "headers": headers}
                )
                await send({"type": "http.response.body", "body": b"Unauthorized"})
                return
        elif scope["type"] != "lifespan":
            return
        await self.app(scope, receive, send)


def http_app(server, token: str):
    """Return the server as an ASGI app that needs the token."""
    from mcp.server.transport_security import TransportSecuritySettings

    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        # This check would refuse a tunnel's address, and the token already
        # protects every request
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )
    return RequireToken(app, token)


def run_stdio(server) -> None:
    server.run("stdio")


def run_http(server, token: str, host: str, port: int) -> None:
    import uvicorn

    uvicorn.run(http_app(server, token), host=host, port=port)


def parse_args(argv=None):
    """Parse the command line arguments."""
    parser = argparse.ArgumentParser(
        prog="m-hass-api-mcp",
        description="MCP server that lets AI agents read Home Assistant entities, "
        "their history and attributes. Uses stdio unless --http is given. "
        "Reads HA_HOSTNAME, HA_TOKEN, HA_MCP_TOKEN (needed for --http) and "
        "HA_MCP_ENTITIES (optional limit, e.g. 'sensor.*,person.max') from the "
        "environment or a .env file.",
    )
    parser.add_argument(
        "--http", action="store_true", help="serve Streamable HTTP at /mcp"
    )
    parser.add_argument(
        "--host", default="127.0.0.1", help="address for --http (default: 127.0.0.1)"
    )
    parser.add_argument(
        "--port", type=int, default=8000, help="port for --http (default: 8000)"
    )
    return parser.parse_args(argv)


def main(argv=None) -> None:
    """Run the MCP server until it is stopped."""
    args = parse_args(argv)
    try:
        from m_hass_api.mcp_tools import EntityService, build_server
    except ImportError as e:
        sys.exit(
            f"The MCP server needs extra packages ({e}). "
            "Install them with: pip install 'm-hass-api[mcp]'"
        )

    # In stdio mode stdout carries only MCP messages, so logs go to stderr
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    # Look for .env in the current directory, not next to the installed package
    load_dotenv(find_dotenv(usecwd=True))

    required = ["HA_HOSTNAME", "HA_TOKEN"] + (["HA_MCP_TOKEN"] if args.http else [])
    values = {name: os.getenv(name, "").strip() for name in required}
    missing = [name for name, value in values.items() if not value]
    if missing:
        sys.exit(f"Missing required environment variables: {', '.join(missing)}")

    patterns = [p.strip() for p in os.getenv("HA_MCP_ENTITIES", "").split(",")]
    service = EntityService(
        values["HA_HOSTNAME"].rstrip("/"),
        values["HA_TOKEN"],
        [p for p in patterns if p] or ["*"],
    )
    server = build_server(service)
    if args.http:
        run_http(server, values["HA_MCP_TOKEN"], args.host, args.port)
    else:
        run_stdio(server)


if __name__ == "__main__":
    main()
