# MCP server for Home Assistant sensors: design

Status: approved. Built from the plan in `docs/superpowers/plans/2026-12-24-mcp-server.md`.

Items marked **(call)** are proposals, not something Maksym asked for. Change any of them.

## Intent

Let an AI agent answer questions about Home Assistant sensors, now and in the past:

- "Tell me the maximum outdoor temperature yesterday."
- "When was the maximum temperature yesterday?"
- "How many litres of water were used on Monday?"
- "What is this person's latitude?", and other entity attributes.

The agents in mind are an ElevenLabs agent and Claude Code. **(call: read from the
questions asked, not confirmed)**

## Decided

- The server runs over both stdio and Streamable HTTP, with the same tools.
- The agent asks by sending a SQL query.
- Entity attributes are included.
- All entities are accessible by default, including people and trackers, over stdio and HTTP.
- Historical data is loaded into an in-memory DuckDB database, which the query runs on.

## Goals

- Correct numbers, with the time they happened, in Home Assistant's local time.
- One query call per question once the sensor is known.
- Results short enough to be spoken.

## Non-goals (call)

- Controlling devices or changing anything in Home Assistant.
- Charts, alerts, a permanent copy of the data, or OAuth sign-in.

## What would make it a failure

- A confident wrong answer: the wrong day, or a wrong total after a meter reset.
- A query that reads or writes files, or reaches the network.
- Entities exposed on the internet without a token.

## Approaches

| | Trade-off |
|---|---|
| A. Question-shaped tools (`summarise`) | Most predictable, but new kinds of question need new tools |
| B. Raw history, the AI does the maths | Least code, but slow and error-prone |
| **C. SQL query tool (picked)** | Answers almost anything, but needs a guard, and the AI must write correct SQL |

Maksym picked C, first with Polars and then with DuckDB after a comparison on the same
made-up data. DuckDB blocks file and network access by a setting, can cap memory and stop a
query, and handles local time correctly. Polars needed our own SQL checker, a separate
process and converted times.

How data gets into DuckDB:

- **Load per query (call):** fetch only the sensors and dates the query needs. Always up to
  date, and nothing stored.
- Copying all history in the background would make queries faster, but adds storage and
  syncing. It can be added later without changing the tools.

## Tools

### `find_entities(search, limit=20)`

Matches words against entity ID, name, aliases, unit and device class. Aliases are the ones set
on the entity in Home Assistant, read from its entity registry. Returns the `entities` columns
below, so it also answers "what is it now?". Attributes are listed by name only, to keep the
result short.

### `query_entities(sql, entities, start=None, end=None, attributes=False)`

- `entities`: 1 to 10 entity IDs to load.
- `start`, `end`: local dates (`2026-12-23`) or date-times. `end` is exclusive.
  Give both or neither: without them only the `entities` table is filled.
- `attributes`: also load past attributes into `history`. Off by default, because Home Assistant
  then has to return every attribute change, not only state changes.
- `sql`: one SELECT statement.

Returns columns, rows (at most 100, with a flag if cut off), the timezone, and which tables
had data for each sensor. The tool description lists the tables and has a worked example for
each question above. Every response from both tools includes the current local date and time,
so that "yesterday" is worked out from the right day.

## Tables

`entities`: current state of the accessible entities

| Column | Meaning |
|---|---|
| `entity_id`, `name`, `aliases`, `unit`, `device_class`, `state_class` | Description; `aliases` is comma-separated |
| `state`, `value` | Text, and the number if it is one |
| `last_updated` | With timezone |
| `attributes` | JSON, e.g. `attributes->>'latitude'` |

`history`: every recorded change (Home Assistant keeps 10 days by default)

| Column | Meaning |
|---|---|
| `entity_id`, `state`, `value` | As above |
| `time` | When it changed, with timezone |
| `used` | Increase since the previous reading, for meters |
| `attributes` | JSON; empty unless `attributes` was requested |

`hourly`: Home Assistant's long-term statistics, never deleted automatically

| Column | Meaning |
|---|---|
| `entity_id`, `time` | Start of the hour, with timezone |
| `min`, `max`, `mean` | For measurements |
| `used` | Increase during the hour, for meters |

Examples:

```sql
-- maximum yesterday, and when
SELECT MAX(value), arg_max(time, value) FROM history
WHERE entity_id = 'sensor.outdoor_temp' AND CAST(time AS DATE) = '2026-12-23'

-- litres on Monday
SELECT SUM(used) FROM history
WHERE entity_id = 'sensor.water_total' AND CAST(time AS DATE) = '2026-12-21'

-- where someone is now
SELECT attributes->>'latitude', attributes->>'longitude' FROM entities
WHERE entity_id = 'person.max'
```

For dates `history` no longer covers, the agent uses `hourly`, and can only say which hour a
maximum fell in. The tool description says so. A sensor without a `state_class` has no
hourly statistics, and `hourly` never has attributes.

## Rules that keep answers right

- **Local days.** Times are stored as `TIMESTAMPTZ` and DuckDB's `TimeZone` is set to the one
  in Home Assistant's configuration. `CAST(time AS DATE)` then gives the local day (tested
  with Sydney), and ordering stays right across clock changes.
- **Meter resets.** In the test, `MAX - MIN` gave 1,642 for a day with a reset when the real use was
  about 432. So the server works out `used`:
  - `total_increasing`: a drop of more than 10% is a reset, and the new value counts as use.
    A smaller drop is a plain negative difference. This is Home Assistant's own rule.
  - `total`: the plain difference, which can be negative. If `last_reset` changed, the new value
    counts as use instead, as in Home Assistant's own statistics.
  - Anything else: empty.
- The reading in force at `start` is loaded, so the first `used` value isn't lost.
- `unknown` and `unavailable` have an empty `value` and are skipped when working out `used`.

## Security

- **Locked database:** each call gets its own in-memory database. Once the data is loaded,
  `enable_external_access=false`, a memory limit and then `lock_configuration=true` are set.
  In the test this refused every attempt to read or write files, open URLs, load extensions or
  change the settings back.
- **One SELECT only:** anything else gets a clear error. Even if a `DELETE` ran, it would only
  touch that call's temporary copy.
- **Own process:** each query runs in a separate process without the tokens. DuckDB's memory
  limit doesn't cover long strings, lists or query planning, so the process stops itself above
  1 GB (Linux and macOS only).
- **Limits (call):** 10 seconds per query (then interrupted), 256 MB for the database, 2 threads,
  10,000 characters of SQL and 100,000 characters of result.
  At most 31 days of `history` or 366 days of `hourly` per call.
- **HTTP** requires `Authorization: Bearer <token>`, compared in constant time. It will not
  start without a token. It listens on `127.0.0.1` unless told
  otherwise, and HTTPS is left to the tunnel or proxy in front.
- **All entities** the token's Home Assistant user can see are accessible. `HA_MCP_ENTITIES` can
  narrow that for one server, for example the one ElevenLabs uses. The limit then applies to both
  tools before anything is fetched.
- **Attributes** `access_token` and `entity_picture` are always removed, because they can hold
  access tokens. **(call)**
- Tokens never appear in logs, errors or results.

## Running it (call)

An optional install, so current users get no new dependencies: `m-hass-api[mcp]` adds `mcp`
and `duckdb`.

```text
m-hass-api-mcp                                   stdio, for Claude Code
m-hass-api-mcp --http --host 0.0.0.0 --port 8000 HTTP, for ElevenLabs
```

| Setting | Meaning |
|---|---|
| `HA_HOSTNAME`, `HA_TOKEN` | As for the existing command |
| `HA_MCP_TOKEN` | Token that HTTP clients must send |
| `HA_MCP_ENTITIES` | Optional limit, e.g. `sensor.*,person.max`. Not set: all entities |

## Changes to existing code

- `HassApiClient.get_states()` prints to stdout, which would corrupt stdio messages, and
  caches forever. Remove the print and add `refresh=False`.
- Add WebSocket calls for `recorder/statistics_during_period` and
  `config/entity_registry/get_entries` (aliases). Home Assistant's source has no admin
  requirement on either.
- `audit.yml` must include the new extra, or its libraries won't be checked.
- CI installs the extra and runs the new tests on every current version and platform.
- README: setup for Claude Code and ElevenLabs, and a warning that everything, including people's
  locations, is available to whoever can talk to the agent unless `HA_MCP_ENTITIES` limits it.

## Errors

Messages are written for the agent to act on: an unknown or disallowed entity (use
`find_entities`), refused SQL and why, a timeout, no data for those dates, Home Assistant
unreachable, or its token rejected.

## Testing

- Unit tests with fake Home Assistant data: the three questions, day boundaries, clock
  changes, resets, `unavailable`, dates older than `history`, and row limits.
- Every hostile query from the comparison, plus the time and memory limits.
- Both transports end to end with an MCP client, including a missing and a wrong token.
- A read-only run against the real Home Assistant, with Maksym's go-ahead.

## Still to check

- Which device will host the HTTP server, and its public address. This doesn't affect the
  code.

## Left to the builder

Module layout, the token check's implementation, and exact
wording of messages.
