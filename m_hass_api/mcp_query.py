"""Run one SELECT on Home Assistant data in a locked, in-memory DuckDB."""

import math
import threading
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Tuple

import duckdb
import pandas as pd

from m_hass_api.mcp_data import COLUMNS

MEMORY_LIMIT = "256MB"
THREADS = 2


class QueryError(Exception):
    """A query that can't be run. The message is written for the agent."""


def run_query(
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
    connection = duckdb.connect(":memory:")
    try:
        connection.execute("SET TimeZone = ?", [timezone])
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
        raise QueryError(
            f"The query took longer than {timeout:g} s and was stopped. "
            "Make it simpler or use fewer entities or days."
        ) from e
    except duckdb.OutOfMemoryException as e:
        raise QueryError(
            f"The query needed more than {MEMORY_LIMIT} of memory. Aggregate more."
        ) from e
    except duckdb.Error as e:
        raise QueryError(f"The query failed: {e}") from e
    finally:
        timer.cancel()
    return {
        "columns": columns,
        "rows": [[_json_ready(value) for value in row] for row in rows[:max_rows]],
        "truncated": len(rows) > max_rows,
    }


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
