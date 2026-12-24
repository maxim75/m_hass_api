# m-hass-api

A Python package for interacting with Home Assistant API, featuring both REST API client and real-time WebSocket state monitoring, complete with sample code, unit tests, and deployment documentation.

## Project Structure

```
m-hass-api/
├── README.md
├── pyproject.toml
├── uv.lock
├── .gitignore
├── .dockerignore
├── Dockerfile
├── docker-compose.yml        # MCP server over HTTP
├── m_hass_api/
│   ├── hass_api_client.py     # REST client
│   ├── hass_state_monitor.py  # Real-time WebSocket monitor
│   ├── hass_websocket.py      # One-off WebSocket requests
│   ├── run.py                 # m-hass-api command
│   ├── mcp_server.py          # m-hass-api-mcp command
│   ├── mcp_tools.py           # The MCP server's two tools
│   ├── mcp_data.py            # Home Assistant data to table rows
│   └── mcp_query.py           # SQL in a locked DuckDB
└── tests/
```

## Installation

### From Source (Development)

This project uses [uv](https://docs.astral.sh/uv/getting-started/installation/) to manage environments and packages.

```bash
# Clone the repository
git clone <repository-url>
cd m-hass-api

# Create .venv and install the package with its development tools
uv sync --extra mcp
```

### From PyPI (Production)

```bash
uv pip install m-hass-api

# With the MCP server for AI agents
uv pip install "m-hass-api[mcp]"
```

## Usage

### HassApiClient - REST API Client

#### Basic Example

```python
from m_hass_api import HassApiClient

# Create a client instance
client = HassApiClient(
    base_url="http://homeassistant.local:8123",
    api_key="your_long_lived_access_token",
    tz="America/New_York"
)

# Get all states as DataFrame
states_df = client.get_states()
print(states_df)

# Get specific entity state
temp = client.get_state_as_numeric("sensor.temperature")
print(f"Temperature: {temp}°C")

# Get entity attribute
next_rising = client.get_state_attribute_as_datetime("sun.sun", "next_rising")
print(f"Sun rises at: {next_rising}")

# Get state history
history_df = client.get_state_history(
    ["sensor.temperature"],
    start_time=datetime.now(tz=timezone.utc) - timedelta(hours=24)
)
print(history_df)
```

### HassStateMonitor - Real-Time WebSocket Monitor

#### Overview

`HassStateMonitor` provides real-time monitoring of Home Assistant entity state changes using WebSocket connections. It features automatic reconnection, type-safe state conversion, timezone support, thread-safe operation, and robust error handling.

#### Features

- **Real-time monitoring** - Instant notifications when entity states change
- **Automatic reconnection** - Automatically reconnects on connection loss
- **Thread-safe operation** - Safe for concurrent access with proper locking
- **Type conversion** - Automatic conversion to numeric, datetime, boolean, or integer
- **Timezone support** - Datetime fields automatically converted to your timezone
- **Graceful shutdown** - Clean shutdown with configurable timeout
- **Error isolation** - User callback errors don't crash the monitor
- **Comprehensive logging** - Full logging for debugging and monitoring

#### Basic Usage

```python
from m_hass_api.hass_state_monitor import HassStateMonitor
from zoneinfo import ZoneInfo
import logging

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

# Define callback for state changes
def on_state_change(event):
    print(f"\n=== State Change ====")
    print(f"Entity: {event.entity_id}")
    print(f"Type: {event.data_type}")
    print(f"Old: {event.old_state} -> New: {event.new_state}")
    print(f"Last Updated: {event.last_updated}")
    
    # Type-specific handling
    if event.data_type == 'numeric':
        if event.old_state is not None and event.new_state is not None:
            change = event.new_state - event.old_state
            print(f"Change: {change:+.2f}")
    elif event.data_type == 'datetime':
        if event.new_state:
            print(f"New value: {event.new_state.strftime('%Y-%m-%d %H:%M:%S')}")

# Create monitor
monitor = HassStateMonitor(
    hostname="ws://homeassistant.local:8123/api/websocket",
    api_key="your_long_lived_access_token",
    entities={
        "sensor.temperature": "numeric",
        "sensor.humidity": "numeric",
        "binary_sensor.door": "bool",
        "sensor.last_motion": "datetime",
        "input_text.message": "str",
        "sensor.counter": "int"
    },
    callback=on_state_change,
    tz="Australia/Sydney"
)

# Start monitoring (non-blocking)
monitor.start()

# Monitor runs in background...
# ... do other work ...

# Stop monitoring with graceful shutdown
monitor.stop(timeout=5.0)
```

#### Advanced Usage

##### Conditional Callbacks

```python
def smart_thermostat_callback(event):
    # Only process temperature changes
    if event.entity_id != "sensor.thermostat":
        return
    
    # Significant temperature change
    if event.new_state is not None and event.old_state is not None:
        change = event.new_state - event.old_state
        
        if abs(change) > 2.0:
            print(f"⚠️  Large temperature change: {change:+.1f}°C")
            # Trigger automation...
        else:
            print(f"📊 Temperature change: {change:+.1f}°C")

monitor = HassStateMonitor(
    "ws://homeassistant.local:8123/api/websocket",
    "your_token",
    {"sensor.thermostat": "numeric"},
    smart_thermostat_callback
)
```

##### Tracking Multiple Entities

```python
# Monitor multiple sensors and aggregate data
entity_states = {}

def multi_entity_callback(event):
    entity_id = event.entity_id
    new_state = event.new_state
    
    # Update tracked state
    entity_states[entity_id] = new_state
    
    # Check conditions across entities
    if entity_states.get("sensor.temperature", 0) > 25:
        if entity_states.get("binary_sensor.ac_on", False) is False:
            print("🌡️  Temperature high, turning on AC")
            # Trigger AC automation...
```

##### Error Handling in Callbacks

```python
def robust_callback(event):
    try:
        # Your callback logic here
        process_event(event)
    except ValueError as e:
        print(f"Invalid value in event: {e}")
    except Exception as e:
        print(f"Unexpected error: {e}")
        # Note: This won't crash the monitor!
        # Errors are caught and logged automatically

monitor = HassStateMonitor(..., callback=robust_callback)
```

#### API Reference

##### HassStateMonitor

```python
class HassStateMonitor:
    def __init__(
        self,
        hostname: str,
        api_key: str,
        entities: Dict[str, str],
        callback: Callable[[StateChangeEvent], None],
        tz: Union[ZoneInfo, str, None] = None
    )
```

**Parameters:**
- `hostname` (str): WebSocket server URL (e.g., "ws://localhost:8123/api/websocket")
- `api_key` (str): Home Assistant long-lived access token
- `entities` (Dict[str, str]): Dictionary mapping entity IDs to data types
- `callback` (Callable): Function called on state changes
- `tz` (Union[ZoneInfo, str, None]): Timezone for datetime conversion

**Methods:**
- `start()` - Start monitoring (non-blocking)
- `stop(timeout: float = 5.0)` - Stop monitoring with graceful shutdown

##### StateChangeEvent

```python
@dataclass
class StateChangeEvent:
    entity_id: str
    subscription_id: int
    data_type: str
    new_state: Any
    old_state: Any
    new_state_raw: str
    old_state_raw: str
    new_attributes: Dict[str, Any]
    old_attributes: Dict[str, Any]
    last_changed: Optional[datetime]
    last_updated: Optional[datetime]
    for_duration: Optional[str] = None
```

#### Data Types

| Type | Aliases | Conversion | Example |
|------|----------|-------------|---------|
| Numeric | "numeric" | `float(value)` | 23.5 |
| String | "str", "string" | `str(value)` | "hello" |
| Boolean | "bool", "boolean" | on/true/1 → True, off/false/0 → False | True |
| Integer | "int", "integer" | `int(float(value))` | 42 |
| Datetime | "datetime" | ISO 8601 to datetime with timezone | 2024-02-14 10:30:00+11:00 |

#### Configuration Examples

##### Different Timezones

```python
from zoneinfo import ZoneInfo

# Using string timezone
monitor = HassStateMonitor(..., tz="UTC")

# Using ZoneInfo object
monitor = HassStateMonitor(..., tz=ZoneInfo("America/Los_Angeles"))

# No timezone conversion (keep original)
monitor = HassStateMonitor(..., tz=None)
```

##### WebSocket URLs

```python
# Standard WebSocket (ws://)
monitor = HassStateMonitor(
    hostname="ws://192.168.1.100:8123/api/websocket",
    ...
)

# Secure WebSocket (wss://) - ensure hostname includes wss://
monitor = HassStateMonitor(
    hostname="wss://homeassistant.example.com/api/websocket",
    ...
)

# Hostname only (auto-appends /api/websocket)
monitor = HassStateMonitor(
    hostname="homeassistant.local:8123",
    ...
)
```

#### Best Practices

1. **Always configure logging** to see connection status and errors:
   ```python
   logging.basicConfig(level=logging.INFO)
   ```

2. **Use graceful shutdown** to ensure clean thread termination:
   ```python
   try:
       monitor.start()
       # ... monitoring ...
   finally:
       monitor.stop(timeout=5.0)
   ```

3. **Handle exceptions in callbacks** even though they're isolated:
   ```python
   def callback(event):
       try:
           process(event)
       except Exception as e:
           logger.error(f"Callback error: {e}")
   ```

4. **Use appropriate data types** for reliable conversions:
   ```python
   entities = {
       "sensor.temperature": "numeric",    # Numbers
       "sensor.last_seen": "datetime",     # Timestamps
       "binary_sensor.door": "bool",       # on/off states
       "sensor.count": "int",              # Whole numbers
       "sensor.text": "str"                # Text values
   }
   ```

5. **Validate API key** before starting monitor:
   ```python
   if not api_key or len(api_key) < 10:
       raise ValueError("Invalid API key")
   ```

### Running the Sample Script

```bash
# Set your Home Assistant details (or put them in a .env file)
export HA_HOSTNAME=http://homeassistant.local:8123
export HA_TOKEN=your-long-lived-access-token

# Show sun.sun and watch it for a minute
uv run m-hass-api  # or: uv run python -m m_hass_api

# Choose entities, their types, the timezone and how long to watch
uv run m-hass-api sun.sun sensor.temperature=numeric --tz Europe/London --duration 120
```

## MCP Server for AI Agents

`m-hass-api-mcp` is an [MCP](https://modelcontextprotocol.io) server that lets an AI agent read your Home Assistant: current values, history and attributes. It can answer questions such as:

- "What was the maximum outdoor temperature yesterday, and when?"
- "How many litres of water were used on Monday?"

It is read-only. The agent gets two tools:

| Tool | What it does |
|---|---|
| `find_entities` | Finds entities by name, alias, ID, unit or device class, with their current value |
| `query_entities` | Loads the history of up to 10 entities and runs one SQL `SELECT` on it, in a temporary [DuckDB](https://duckdb.org) database without file or network access |

> **Everything is readable by default**, including locks and people's locations. Anyone who can talk to an agent connected to this server can ask about it. Keep the agent private, or limit the server with `HA_MCP_ENTITIES`. Some phone apps also create ordinary sensors that hold an address.

### Settings

Set these in the environment or in a `.env` file in the current directory:

| Setting | Meaning |
|---|---|
| `HA_HOSTNAME` | Address, e.g. `http://homeassistant.local:8123` |
| `HA_TOKEN` | Home Assistant long-lived access token |
| `HA_MCP_TOKEN` | Token that clients must send. Needed for `--http`; choose a long random one |
| `HA_MCP_ENTITIES` | Optional limit, e.g. `sensor.*,climate.*,person.max`. Not set: all entities |

### Claude Code

Claude Code can start the server itself, over stdio:

```bash
claude mcp add --env HA_HOSTNAME=http://homeassistant.local:8123 --env HA_TOKEN=your-token --transport stdio home-assistant -- uvx --from "m-hass-api[mcp]" m-hass-api-mcp
```

To connect to a server that already runs over HTTP:

```bash
claude mcp add --transport http home-assistant http://your-server:8000/mcp --header "Authorization: Bearer your-mcp-token"
```

### Docker Compose

From a clone of this repository, put `HA_HOSTNAME`, `HA_TOKEN` and `HA_MCP_TOKEN` (and `HA_MCP_ENTITIES`, if you want a limit) in a `.env` file next to `docker-compose.yml`, then build and start the server:

```bash
docker compose up -d --build
```

It serves `http://localhost:8690/mcp`, to this machine only. To accept connections from other machines on your network, change the port mapping in `docker-compose.yml` to `"8690:8690"`.

Use Home Assistant's IP address in `HA_HOSTNAME`, because `homeassistant.local` usually doesn't resolve inside a container.

### ElevenLabs and Other Remote Agents

Run the server over Streamable HTTP on a machine that is always on:

```bash
uvx --from "m-hass-api[mcp]" m-hass-api-mcp --http --port 8000
```

It listens on `127.0.0.1` only; add `--host 0.0.0.0` to accept connections from other machines on your network. ElevenLabs connects from its own cloud, so put a tunnel or a reverse proxy with HTTPS in front. Never open the port to the internet over plain HTTP, because that would reveal the token.

Then add a custom MCP server in ElevenLabs:

- **Server URL:** `https://your-public-address/mcp`
- **Transport:** Streamable HTTP
- **Secret token:** `Bearer your-mcp-token`, including the word `Bearer`, because this is the whole `Authorization` header

### Good to Know

- **Aliases:** give an entity an alias in its Home Assistant settings, such as "Garden", and the agent can find it by that name.
- **How far back:** every change is available for as long as Home Assistant's recorder keeps it, 10 days by default. Before that there are only hourly statistics, for sensors with a `state_class` and without attributes.
- **Limits:** 100 result rows and 10 seconds per query, in a separate process of at most 1 GB (on Windows memory isn't limited); 31 days of full history or 366 days of hourly statistics.
- **Removed attributes:** `access_token` and `entity_picture` are never returned, because they can hold access tokens.

## Testing

### Running All Tests

```bash
# Run all tests
uv run pytest tests/

# Run with coverage
uv run pytest tests/ --cov=m_hass_api --cov-report=html

# Open coverage report (macOS)
open htmlcov/index.html
```

### Running Specific Test Files

```bash
uv run pytest tests/test_hass_api_client.py
```

### Running Specific Tests

```bash
# Run a specific test
uv run pytest tests/test_sample.py::test_sample_client_initialization

# Run tests matching a pattern
uv run pytest tests/ -k "test_get_data"
```

### Viewing Test Output

```bash
# Verbose output
uv run pytest tests/ -v

# Show print statements
uv run pytest tests/ -v -s
```

## Development

### Project Setup

```bash
# Create .venv and install the package with its development tools
uv sync --extra mcp

# Add or update dependencies
uv add <package>          # used by the package
uv add --dev <package>    # development only
uv lock --upgrade         # move the lock file to the latest versions
```

### Code Quality

```bash
# Format code with black
uv run black m_hass_api/ tests/

# Check code style with flake8
uv run flake8 m_hass_api/ tests/

# Type checking with mypy (optional)
uv run mypy m_hass_api/
```

## CI/CD with GitHub Actions

This project uses GitHub Actions for automated testing and deployment to PyPI.

### Automated Workflow

The `.github/workflows/ci.yml` workflow provides:

- **Automated Testing**: Runs tests on multiple OS (Ubuntu, macOS, Windows) and Python versions (3.11-3.15)
- **Code Quality**: Automatic linting (flake8) and type checking (mypy)
- **Automated Building**: Builds Python packages on every push
- **Automated Publishing**: Deploys to TestPyPI and PyPI based on triggers

### Workflow Triggers

| Event | Trigger | Action |
|-------|---------|---------|
| Push to `main` | ✓ | Run tests + build package |
| Push to `develop` | ✓ | Run tests + build + publish to TestPyPI |
| Pull Request | ✓ | Run tests + build |
| GitHub Release | ✓ | Run tests + build + publish to PyPI + create release |

### Quick Start

1. **Set up PyPI account** and enable 2FA
2. **Configure trusted publishing** in PyPI settings
3. **Push to develop** to test:
   ```bash
   git push origin develop
   ```
4. **Create a release** to publish:
   ```bash
   gh release create v0.5.0 --generate-notes
   ```

For detailed setup instructions, see [DEPLOYMENT.md](DEPLOYMENT.md).

## Deployment

### Building the Package

```bash
# Build the package
uv build

# This will create:
# - dist/m_hass_api-0.1.0.tar.gz (source distribution)
# - dist/m_hass_api-0.1.0-py3-none-any.whl (wheel)
```

### Testing the Package Locally

```bash
# Upload to TestPyPI
uvx twine upload --repository testpypi dist/*

# In a fresh environment, install dependencies from PyPI, then the package from TestPyPI
uv pip install -r pyproject.toml
uv pip install --default-index https://test.pypi.org/simple/ --no-deps m-hass-api
```

### Publishing to PyPI

**Prerequisites:**
1. Create an account at https://pypi.org/account/register/
2. Enable 2-Factor Authentication
3. Generate an API token at https://pypi.org/manage/account/token/

```bash
# Upload to PyPI
uvx twine upload dist/*

# Your package will be available at:
# https://pypi.org/project/m-hass-api/
```

### Deployment Checklist

Before deploying, ensure:
- [ ] Update version number in `m_hass_api/__init__.py`
- [ ] Update `README.md` with latest changes
- [ ] All tests pass: `uv run pytest tests/`
- [ ] Code is formatted: `uv run black m_hass_api/ tests/`
- [ ] No linting errors: `uv run flake8 m_hass_api/ tests/`
- [ ] Changelog is updated (if applicable)
- [ ] Documentation is complete

### Version Management

Update the version in `m_hass_api/__init__.py` following semantic versioning:
- **MAJOR**: Incompatible API changes
- **MINOR**: Backwards-compatible functionality additions
- **PATCH**: Backwards-compatible bug fixes

Example: `0.1.0` → `0.1.1` (patch) → `0.2.0` (minor) → `1.0.0` (major)

### GitHub Actions CI/CD (Optional)

You can automate testing and deployment with GitHub Actions. Create `.github/workflows/ci.yml`:

```yaml
name: CI/CD

on: [push, pull_request]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - name: Set up uv and Python
        uses: astral-sh/setup-uv@v10.4.2
        with:
          python-version: '3.11'
      - name: Install dependencies
        run: uv sync --locked --extra mcp
      - name: Run tests
        run: uv run pytest tests/ --cov=m_hass_api

  deploy:
    needs: test
    runs-on: ubuntu-latest
    if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/')
    steps:
      - uses: actions/checkout@v7
      - name: Set up uv and Python
        uses: astral-sh/setup-uv@v10.4.2
        with:
          python-version: '3.11'
      - name: Build package
        run: uv build
      - name: Publish to PyPI
        env:
          TWINE_USERNAME: __token__
          TWINE_PASSWORD: ${{ secrets.PYPI_API_TOKEN }}
        run: uvx twine upload dist/*
```

## Troubleshooting

### Common Issues

**Import Error:**
```bash
# Make sure you've installed the package
uv sync
```

**Tests Failing:**
```bash
# Ensure all dependencies are installed
uv sync
```

**Build Failing:**
```bash
# Clean and rebuild
rm -rf build/ dist/ *.egg-info
uv build
```

## Contributing

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Make your changes
4. Add tests for new functionality
5. Ensure all tests pass (`uv run pytest tests/`)
6. Commit your changes (`git commit -m 'Add amazing feature'`)
7. Push to the branch (`git push origin feature/amazing-feature`)
8. Open a Pull Request

## License

MIT License - feel free to use this template for your own projects.

## Support

For issues, questions, or contributions, please open an issue on GitHub.