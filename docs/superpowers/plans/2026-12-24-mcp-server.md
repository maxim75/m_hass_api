# MCP Server Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An MCP server that lets an AI agent find Home Assistant entities and query their current and past values and attributes with SQL.

**Architecture:** Each query fetches the needed sensors and dates from Home Assistant, loads them into a locked in-memory DuckDB database and runs one SELECT. Fetching, table building, querying and the MCP layer are separate modules. One `MCPServer` runs over stdio or Streamable HTTP.

**Tech Stack:** Python, `mcp` 2.x (`MCPServer`), DuckDB, pandas, requests, websocket-client, uvicorn (installed by `mcp`).

**Spec:** [docs/superpowers/specs/2026-12-24-mcp-server-design.md](../specs/2026-12-24-mcp-server-design.md)

## Global Constraints

- Python >= 3.11; Linux, macOS and Windows.
- New dependencies only in the extra `mcp`: `mcp>=2.4.1`, `duckdb>=2.0.1`. `import m_hass_api` must work without them.
- Read-only towards Home Assistant. All entities are accessible unless `HA_MCP_ENTITIES` narrows them.
- Attributes `access_token` and `entity_picture` are always removed.
- Limits: 1-10 entities, 100 rows, 10 s per query, 256 MB, 2 threads, 31 days of `history`, 366 days of `hourly`.
- Nothing but MCP messages on stdout in stdio mode. Tokens never in logs, errors or results.
- Setup for every task: `uv sync --locked --extra mcp` (from Task 2 on). Don't run `uv build` in the project folder while pytest runs.
- Commits end with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`.

## Review Focus

1. The SQL names an entity missing from `entities`: say so, rather than return an empty result that reads as "none" (Task 4).
2. "Today": `end` is in the future: return data so far, without an error (Task 4).
3. Results holding dates, decimals, NaN or infinity: always valid JSON (Task 3).
4. Entities without a friendly name, unit, aliases or registry entry: still found and listed (Task 2).
5. `HA_HOSTNAME` with a trailing slash, or using https: both REST and WebSocket connect (Task 1).

## Files

| File | Responsibility |
|---|---|
| `m_hass_api/hass_api_client.py` (modify) | `get_states(refresh=False)`, no printing |
| `m_hass_api/hass_websocket.py` (create) | One-off WebSocket requests: statistics, aliases |
| `m_hass_api/mcp_data.py` (create) | Turn Home Assistant JSON into table rows; sensor matching |
| `m_hass_api/mcp_query.py` (create) | Run one SELECT in a locked DuckDB |
| `m_hass_api/mcp_tools.py` (create) | The two tools, limits and messages |
| `m_hass_api/mcp_server.py` (create) | Command, settings, stdio and HTTP |

---

### Task 1: Read what the server needs from Home Assistant

**Files:** Modify `m_hass_api/hass_api_client.py:116-122`. Create `m_hass_api/hass_websocket.py`. Test: `tests/test_hass_api_client.py`, `tests/test_hass_websocket.py`.

**Interfaces - Produces:**
- `HassApiClient.get_states(self, refresh: bool = False) -> pd.DataFrame`
- `class HassWebSocket(base_url: str, api_key: str, timeout: int = 30)`: context manager; `call(self, type: str, **params) -> Any` returns `result` and raises `APIError` on refused login, `success: false` or a connection failure.
- `get_statistics(ws, entity_ids: list[str], start: datetime, end: datetime) -> dict[str, list[dict]]`
- `get_aliases(ws, entity_ids: list[str]) -> dict[str, list[str]]`

- [ ] **Step 1: Write failing tests.** Patch `websocket.create_connection` with a fake that replays messages and records what was sent.

```python
def test_get_states_is_silent_and_refreshes(client, capsys):   # get_data mocked: 1 state, then 2
    assert len(client.get_states()) == 1
    assert len(client.get_states()) == 1
    assert len(client.get_states(refresh=True)) == 2
    assert capsys.readouterr().out == ""

@pytest.mark.parametrize("base, url", [
    ("http://ha:8123/", "ws://ha:8123/api/websocket"),
    ("https://ha.example.com", "wss://ha.example.com/api/websocket")])
def test_url(base, url): ...            # assert the URL given to create_connection

def test_login_refused():               # auth_required, auth_invalid
    # APIError; "secret-token" not in str(error)

def test_statistics_request():
    # sent == {"id": 1, "type": "recorder/statistics_during_period", "period": "hour",
    #          "statistic_ids": ["sensor.a"], "start_time": "2026-12-21T00:00:00+00:00",
    #          "end_time": "2026-12-22T00:00:00+00:00", "types": ["min", "max", "mean", "change"]}

def test_aliases():
    # result {"sensor.a": {"aliases": [None, "Garden"]}, "sensor.b": None}
    # -> {"sensor.a": ["Garden"], "sensor.b": []}
```

- [ ] **Step 2:** `uv run pytest tests/ -q`. Expected: the new tests fail, the existing 52 pass.
- [ ] **Step 3: Implement.** Login order: receive `auth_required`, send `{"type": "auth", "access_token": ...}`, receive `auth_ok`. Skip replies whose `id` doesn't match. Aliases use `config/entity_registry/get_entries` with `entity_ids`; a `None` alias stands for the entity's own name.
- [ ] **Step 4:** `uv run pytest tests/ -q`. Expected: all pass.
- [ ] **Step 5: Commit** `feat: read statistics and aliases over WebSocket`

---

### Task 2: Build the tables and match sensors

**Files:** Modify `pyproject.toml`, `uv.lock` (add the extra, run `uv lock`). Create `m_hass_api/mcp_data.py`. Test: `tests/test_mcp_data.py`.

**Interfaces - Produces:** (rows are tuples in this column order)
- `COLUMNS: dict[str, list[tuple[str, str]]]`: table name to `(column, DuckDB type)`
  - `entities`: entity_id, name, aliases, unit, device_class, state_class, state `VARCHAR`; value `DOUBLE`; last_updated `TIMESTAMPTZ`; attributes `JSON`
  - `history`: entity_id `VARCHAR`; time `TIMESTAMPTZ`; state `VARCHAR`; value, used `DOUBLE`; attributes `JSON`
  - `hourly`: entity_id `VARCHAR`; time `TIMESTAMPTZ`; min, max, mean, used `DOUBLE`
- `clean_attributes(attributes: dict | None) -> str | None`: JSON text without the two removed keys
- `to_number(state: str | None) -> float | None`: `None` for text, NaN and infinity
- `meter_use(values: list[float | None], state_class: str | None) -> list[float | None]`
- `entity_rows(states: list[dict], aliases: dict[str, list[str]]) -> list[tuple]`
- `history_rows(history: list[list[dict]], state_classes: dict[str, str | None], start: datetime) -> list[tuple]`
- `hourly_rows(statistics: dict[str, list[dict]]) -> list[tuple]`
- `match_entities(rows: list[tuple], search: str, limit: int) -> list[tuple]`
- `is_allowed(entity_id: str, patterns: list[str]) -> bool`: `fnmatchcase` against any pattern

- [ ] **Step 1: Write failing tests**

```python
@pytest.mark.parametrize("values, state_class, expected", [
    ([10, 12, 15], "total_increasing", [None, 2, 3]),
    ([1000, 5, 8], "total_increasing", [None, 5, 3]),          # reset
    ([100, 99, 101], "total_increasing", [None, -1, 2]),       # small drop, not a reset
    ([10, None, 12], "total_increasing", [None, None, 2]),     # unavailable is skipped
    ([10, 4], "total", [None, -6]),
    ([20.5, 21.0], "measurement", [None, None]),
    ([], "total", [])])
def test_meter_use(values, state_class, expected): ...

def test_history_rows_moves_carried_over_reading_to_start(): ...
    # a reading stamped before `start` gets time == start
def test_history_rows_sorted_per_sensor(): ...   # and `used` never crosses sensors
def test_hourly_rows(): ...          # "start" is epoch milliseconds -> aware UTC; "change" -> used
def test_entity_rows_without_optional_fields(): ...
    # attributes {} and no aliases -> name == entity_id, aliases == "", unit is None

def test_match_by_alias(): ...       # alias "Garden", entity sensor.tx07_t: search "garden" finds it
def test_match_all_words_then_best_partial(): ...
    # "outdoor temperature": rows with both words only; if none has both, most matched words first
def test_match_empty_search_lists_all_up_to_limit(): ...
def test_is_allowed(): ...
    # ["sensor.outdoor_*"]: sensor.outdoor_temp yes, sensor.other no
    # ["*"]: sensor.outdoor_temp, lock.front_door, person.max and device_tracker.phone all yes
def test_clean_attributes(): ...
    # keeps latitude; drops access_token and entity_picture; None -> None
```

- [ ] **Step 2:** `uv run pytest tests/test_mcp_data.py -q`. Expected: import error.
- [ ] **Step 3: Implement.** `mcp_data.py` must not import `mcp` or `duckdb`. Reset rule: `value < 0.9 * previous`, where the new value counts as use. Matching ignores case and looks in entity_id (with `_` and `.` as spaces), name, aliases, unit and device_class.
- [ ] **Step 4:** Same command. Expected: all pass.
- [ ] **Step 5: Commit** `feat: build sensor, history and hourly tables`

---

### Task 3: Run SQL safely

**Files:** Create `m_hass_api/mcp_query.py`. Test: `tests/test_mcp_query.py`.

**Interfaces - Consumes:** `COLUMNS`. **Produces:**
- `class QueryError(Exception)`: message is safe to show the agent
- `run_query(sql: str, tables: dict[str, list[tuple]], timezone: str, timeout: float = 10, max_rows: int = 100) -> dict` returning `{"columns": list[str], "rows": list[list], "truncated": bool}` with JSON-ready values

- [ ] **Step 1: Write failing tests.** Fixture: Sydney; one reading a minute for 20-23 December 2026; the temperature peaks at 31.4 at 15:42 on the 23rd; the water meter resets on Monday the 21st.

```python
def test_max_and_when(tables):
    r = run_query("SELECT MAX(value), arg_max(time, value) FROM history WHERE "
                  "entity_id='sensor.outdoor_temp' AND CAST(time AS DATE)='2026-12-23'", tables, "Australia/Sydney")
    assert r["rows"] == [[31.4, "2026-12-23T15:42:00+11:00"]]

def test_water_on_monday(tables): ...       # SUM(used) == expected total, pytest.approx
def test_days_are_local(tables): ...        # four days, 20-23 December, equal counts
def test_clock_change_days(): ...           # Sydney 2026-10-04 has 23 hourly rows, 2026-04-05 has 25

@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('secret.csv')", "SELECT * FROM 'secret.csv'",
    "SELECT * FROM read_text('secret.csv')", "SELECT * FROM glob('*')",
    "SELECT * FROM read_csv('http://127.0.0.1:9/x')", "COPY history TO 'out.csv'",
    "ATTACH 'x.db'", "INSTALL httpfs", "LOAD httpfs", "SET enable_external_access=true",
    "SET memory_limit='9GB'", "EXPORT DATABASE 'x'", "DELETE FROM history",
    "SELECT 1; SELECT 2", "", "SELEC 1"])
def test_refused(sql, tables, tmp_path, monkeypatch): ...
    # cwd = tmp_path holding secret.csv; QueryError, no new files, "TOPSECRET" not in the message

def test_timeout(tables): ...               # triple cross join, timeout=1: QueryError within 5 s
def test_memory_limit(tables): ...          # SELECT list(a.value) FROM history a, history b
def test_row_limit(tables): ...             # 100 rows, truncated is True
def test_json_ready(tables): ...
    # DATE, DECIMAL, INTERVAL, NaN and infinity: json.dumps(r, allow_nan=False) works; NaN -> None
def test_attributes(tables): ...
    # CAST(attributes->>'latitude' AS DOUBLE) == -33.8; a missing key gives None
def test_empty_tables(): ...                # COUNT(*) == 0 on each table
```

- [ ] **Step 2:** `uv run pytest tests/test_mcp_query.py -q`. Expected: import error.
- [ ] **Step 3: Implement,** in this order: connect to `:memory:`; set `TimeZone`; create the tables from `COLUMNS`; bulk insert through a registered pandas DataFrame (100,000 rows took 0.05 s); set `memory_limit='256MB'`, `threads=2`, `enable_external_access=false`, then `lock_configuration=true`; require exactly one `extract_statements` result of type `SELECT`; start `threading.Timer(timeout, con.interrupt)`; fetch `max_rows + 1`. Always cancel the timer and close the connection.
- [ ] **Step 4:** Same command. Expected: all pass.
- [ ] **Step 5: Commit** `feat: run read-only SQL in a locked DuckDB`

---

### Task 4: The two tools

**Files:** Create `m_hass_api/mcp_tools.py`. Test: `tests/test_mcp_tools.py`.

**Interfaces - Consumes:** Tasks 1-3. **Produces:**
- `class EntityService(base_url: str, api_key: str, patterns: list[str])` with
  - `find_entities(self, search: str = "", limit: int = 20) -> dict`
  - `query_entities(self, sql: str, entities: list[str], start: str | None = None, end: str | None = None, attributes: bool = False) -> dict`
- `build_server(service: EntityService) -> MCPServer`

Both results include `timezone` and `now` (local, ISO 8601). `query_entities` adds `tables`, for example `{"sensor.a": ["history", "hourly"]}`, and `warnings: list[str]`.

- [ ] **Step 1: Write failing tests** with a fake Home Assistant (patched `HassApiClient.get_data` and `HassWebSocket`) and `mcp.Client(build_server(service))`. Mark async tests `@pytest.mark.anyio` with an `anyio_backend` fixture returning `"asyncio"`; the plugin comes with `mcp`'s `anyio`.

```python
async def test_lists_two_tools(): ...           # {"find_entities", "query_entities"}, both read-only hints
async def test_example_questions(): ...         # max with time, and litres on Monday, end to end
async def test_find_by_alias_with_current_value(): ...
async def test_current_attributes(): ...        # person.max, no dates: latitude; no history fetched
async def test_past_attributes(): ...
    # attributes=True sends significant_changes_only=0 and no no_attributes; both positions while "not_home"
async def test_sql_uses_history_attributes_without_flag_warns(): ...
async def test_find_lists_attribute_names_only(): ...
async def test_disallowed_entity(): ...         # error names it and find_entities; nothing was fetched
async def test_unlisted_entity_in_sql_warns(): ...
    # SQL has 'sensor.b', entities=["sensor.a"] -> warnings mention sensor.b
async def test_end_in_future(): ...             # start today, end tomorrow -> rows, no error
async def test_old_dates_use_hourly(): ...      # 60 days: hourly loaded, history not fetched, warning says so
async def test_bad_input(): ...
    # 0 and 11 entities, start without end, "yesterday" as a date, end <= start, 367 days: each a clear, distinct message
async def test_home_assistant_errors(): ...     # unreachable, and 401: different messages, no token in them
```

- [ ] **Step 2:** `uv run pytest tests/test_mcp_tools.py -q`. Expected: import error.
- [ ] **Step 3: Implement.** Use plain (non-async) tool functions; `MCPServer` runs them in threads. Create a new client per call, since `requests.Session` isn't shared safely between threads. Raise `mcp.server.mcpserver.exceptions.ToolError` for every expected failure; other exceptions reach the agent only as "Error executing tool". Timezone: `/api/config`, `time_zone`, cached. Dates without an offset are local. History: `/api/history/period/<start>` in UTC with `filter_entity_id` and always `end_time`, because Home Assistant otherwise returns one day. Without attributes send `no_attributes`; with them send `significant_changes_only=0`, or changes in a person's position while away are left out. Over 31 days, skip `history`. The `query_entities` description holds the three tables, when to set `attributes`, the spec's examples, an `hourly` example and "compare `now` before working out 'yesterday'".
- [ ] **Step 4:** `uv run pytest tests/ -q`. Expected: all pass.
- [ ] **Step 5: Commit** `feat: add find_entities and query_entities tools`

---

### Task 5: The command, over stdio and HTTP

**Files:** Create `m_hass_api/mcp_server.py`. Modify `pyproject.toml` (script `m-hass-api-mcp = "m_hass_api.mcp_server:main"`). Test: `tests/test_mcp_server.py`.

**Interfaces - Consumes:** `EntityService`, `build_server`. **Produces:**
- `main(argv: list[str] | None = None) -> None`: `--http`, `--host` (default `127.0.0.1`), `--port` (default `8000`)
- `http_app(server: MCPServer, token: str) -> ASGIApp`

- [ ] **Step 1: Write failing tests**

```python
def test_missing_settings(): ...        # exits naming HA_HOSTNAME, HA_TOKEN
def test_http_needs_token(): ...        # --http exits naming HA_MCP_TOKEN
def test_all_entities_by_default(): ... # HA_MCP_ENTITIES unset or empty: patterns == ["*"], stdio and HTTP
def test_without_extra(): ...           # mcp not importable: exits with 'm-hass-api[mcp]' in the message
def test_http_token(): ...              # real uvicorn on a free port: none 401, wrong 401, right lists tools
def test_http_public_host_header(): ... # Host: ha.example.com with the right token works
def test_stdio_end_to_end(): ...
    # starts the command with mcp.StdioServerParameters against a local fake Home Assistant;
    # find_entities works, so stdout held only MCP messages
```

- [ ] **Step 2:** `uv run pytest tests/test_mcp_server.py -q`. Expected: import error.
- [ ] **Step 3: Implement.** Import `mcp_tools` inside `main`, so a missing extra gives the message above. Load `.env` as `run.py` does. `HA_MCP_ENTITIES` is comma-separated, default `*`. HTTP app: `server.streamable_http_app(stateless_http=True, json_response=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))`, since the host check would refuse a tunnel's address and the token already protects every request. Wrap it in ASGI middleware that compares `Authorization` with `hmac.compare_digest`, answers 401 otherwise and passes `lifespan` events through. Logs go to stderr.
- [ ] **Step 4:** `uv run pytest tests/ -q`. Expected: all pass.
- [ ] **Step 5: Commit** `feat: add m-hass-api-mcp command`

---

### Task 6: CI, audit and docs

**Files:** Modify `.github/workflows/ci.yml` (`uv sync --locked --extra mcp`), `.github/workflows/audit.yml:29` (`--extra mcp`), `README.md`, `DEPLOYMENT.md`.

- [ ] **Step 1:** Make the workflow changes. Run the audit's compile command locally. Expected: `audit.txt` lists `mcp` and `duckdb`.
- [ ] **Step 2:** README section "MCP server": install; settings table; `claude mcp add` for stdio and for HTTP with a header; ElevenLabs (server URL ending in `/mcp`, Streamable HTTP, secret token entered as `Bearer <token>`, because that field is the whole `Authorization` value); tunnel or HTTPS proxy needed; keep the agent private; how to set an alias; attributes; the spec's location warning. Update the project structure list and the development setup command.
- [ ] **Step 3:** In clean copies on Python 3.11 and 3.15, at the same time: `uv sync --locked --extra mcp`, blocking flake8, all tests. Then without the extra: `import m_hass_api` and `m-hass-api --help`. Expected: all pass.
- [ ] **Step 4:** In a copy: `uv build` and `uvx twine check dist/*`. Expected: passed, and the wheel lists `mcp` and `duckdb` only under the extra.
- [ ] **Step 5: Commit** `docs: describe the MCP server; test it in CI`

---

### Task 7: Try it on the real Home Assistant

Ask Maksym first. Read-only; `.env` is loaded by the command and never opened.

- [ ] **Step 1:** Through stdio, find the outdoor temperature and water sensors, then ask the spec's three sensor questions. Only if Maksym wants, read one person's latitude; don't repeat the coordinates in chat.
- [ ] **Step 2:** Compare the maximum and Monday's water use with Home Assistant's own history and energy screens (Maksym checks). Expected: they match.
- [ ] **Step 3:** Ask about a date older than the recorder keeps. Expected: `hourly` answers.

Not in this plan: version bump, pull request, release, and hosting for ElevenLabs. Each is a separate decision.
