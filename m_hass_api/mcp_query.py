"""Run one SELECT on Home Assistant data in a locked, in-memory DuckDB.

The query runs in a process of its own. DuckDB's memory limit doesn't cover long
strings, lists or query planning, so that process stops itself when it grows too big,
without taking the server down.
"""

import json
import math
import os
import pickle
import subprocess
import sys
import threading
import time as clock
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Tuple

import duckdb
import pandas as pd

from m_hass_api.mcp_data import COLUMNS

MEMORY_LIMIT = "256MB"
THREADS = 2
MAX_PROCESS_BYTES = 1024**3
MAX_SQL_CHARACTERS = 10_000
MAX_RESULT_CHARACTERS = 100_000
OUT_OF_MEMORY_EXIT = 3
# Starting Python takes time on top of the query's own timeout
START_ALLOWANCE = 10


class QueryError(Exception):
    """A query that can't be run. The message is written for the agent."""


def run_query(
    sql: str,
    tables: Dict[str, List[Tuple]],
    timezone: str,
    timeout: float = 10,
    max_rows: int = 100,
) -> Dict[str, Any]:
    """Do the same as run_locked, in a process with limited time and memory."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("HA_")}
    try:
        done = subprocess.run(
            # -P: don't import modules from the current directory
            [sys.executable, "-P", "-m", "m_hass_api.mcp_query"],
            input=pickle.dumps((sql, tables, timezone, timeout, max_rows)),
            capture_output=True,
            timeout=timeout + START_ALLOWANCE,
            env=environment,
        )
    except subprocess.TimeoutExpired as e:
        raise _too_slow(timeout) from e
    if done.returncode == OUT_OF_MEMORY_EXIT:
        raise QueryError("The query needed too much memory. Aggregate more.")
    try:
        reply = json.loads(done.stdout)
    except ValueError as e:
        raise RuntimeError(
            f"The query process failed with exit code {done.returncode}: "
            f"{done.stderr.decode(errors='replace')[-2000:]}"
        ) from e
    if "error" in reply:
        raise QueryError(reply["error"])
    return reply


def _serve_one_query() -> None:
    """Answer run_query: read the job from stdin and write the reply to stdout."""
    if sys.platform != "win32":
        threading.Thread(target=_exit_when_too_big, daemon=True).start()
    try:
        reply = run_locked(*pickle.load(sys.stdin.buffer))
    except QueryError as e:
        reply = {"error": str(e)}
    sys.stdout.write(json.dumps(reply))


def _exit_when_too_big() -> None:
    import resource

    # Linux counts in KiB, macOS in bytes
    unit = 1 if sys.platform == "darwin" else 1024
    while True:
        used = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit
        if used > MAX_PROCESS_BYTES:
            os._exit(OUT_OF_MEMORY_EXIT)
        clock.sleep(0.02)


def _too_slow(timeout: float) -> QueryError:
    return QueryError(
        f"The query took longer than {timeout:g} s and was stopped. "
        "Make it simpler or use fewer entities or days."
    )


def run_locked(
    sql: str,
    tables: Dict[str, List[Tuple]],
    timezone: str,
    timeout: float = 10,
    max_rows: int = 100,
) -> Dict[str, Any]:
    """Load the tables, run one SELECT and return JSON-ready columns and rows.

    Raises:
        QueryError: If the SQL isn't a single valid SELECT or breaks a limit.
    """
    if len(sql) > MAX_SQL_CHARACTERS:
        raise QueryError(
            f"The SQL is too long. Use at most {MAX_SQL_CHARACTERS} characters."
        )
    connection = duckdb.connect(":memory:")
    try:
        connection.execute("SET TimeZone = ?", [timezone])
        # It would be printed to stdout
        connection.execute("SET enable_progress_bar = false")
        # Never write overflow to disk: a heavy query could fill it with sensor data
        connection.execute("SET temp_directory = ''")
        for table, columns in COLUMNS.items():
            _load(connection, table, columns, tables.get(table, []))
        try:
            _lock(connection)
        except duckdb.OutOfMemoryException as e:
            raise QueryError(
                f"That is more than {MEMORY_LIMIT} of data. "
                "Ask for fewer entities or days."
            ) from e
        return _select(connection, sql, timeout, max_rows)
    finally:
        connection.close()


def _load(connection, table: str, columns: List[Tuple[str, str]], rows) -> None:
    definition = ", ".join(f'"{name}" {type_}' for name, type_ in columns)
    connection.execute(f"CREATE TABLE {table} ({definition})")
    if not rows:
        return
    frame = pd.DataFrame(rows, columns=[name for name, _ in columns])
    # A column of only None has no type for DuckDB to go by
    casts = ", ".join(f'CAST("{name}" AS {type_})' for name, type_ in columns)
    connection.register("loading", frame)
    connection.execute(f"INSERT INTO {table} SELECT {casts} FROM loading")
    connection.unregister("loading")


def _lock(connection) -> None:
    """Block files, network and extensions, in a way SQL can't undo."""
    connection.execute(f"SET memory_limit = '{MEMORY_LIMIT}'")
    connection.execute(f"SET threads = {THREADS}")
    connection.execute("SET enable_external_access = false")
    connection.execute("SET lock_configuration = true")  # must be last


def _select(connection, sql: str, timeout: float, max_rows: int) -> Dict[str, Any]:
    try:
        statements = connection.extract_statements(sql)
    except duckdb.Error as e:
        raise QueryError(f"Invalid SQL: {e}") from e
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        raise QueryError("Send exactly one SELECT statement.")

    timer = threading.Timer(timeout, connection.interrupt)
    timer.start()
    try:
        connection.execute(statements[0])
        columns = [column[0] for column in connection.description]
        rows = connection.fetchmany(max_rows + 1)
    except duckdb.InterruptException as e:
        raise _too_slow(timeout) from e
    except duckdb.OutOfMemoryException as e:
        raise QueryError(
            f"The query needed more than {MEMORY_LIMIT} of memory. Aggregate more."
        ) from e
    except duckdb.Error as e:
        raise QueryError(f"The query failed: {e}") from e
    finally:
        timer.cancel()
    result = {
        "columns": columns,
        "rows": [[_json_ready(value) for value in row] for row in rows[:max_rows]],
        "truncated": len(rows) > max_rows,
    }
    if len(json.dumps(result)) > MAX_RESULT_CHARACTERS:
        raise QueryError("The result is too large. Aggregate or select fewer columns.")
    return result


def _json_ready(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (float, Decimal)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    if isinstance(value, dict):
        return {str(_json_ready(k)): _json_ready(v) for k, v in value.items()}
    return str(value)


if __name__ == "__main__":
    _serve_one_query()
