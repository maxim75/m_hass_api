"""Command line entry point: show Home Assistant entities and watch them change."""

import argparse
import logging
import os
import sys
from datetime import UTC, datetime, timedelta
from time import sleep
from zoneinfo import ZoneInfo

from dotenv import find_dotenv, load_dotenv

from m_hass_api.hass_api_client import APIError, HassApiClient
from m_hass_api.hass_state_monitor import HassStateMonitor

DATA_TYPES = ("str", "numeric", "int", "bool", "datetime")
HISTORY_ROWS = 5
TIME_FORMAT = "%Y-%m-%d %H:%M:%S %Z"


def on_state_change(state_change):
    print(f"Entity {state_change.entity_id} ({state_change.data_type}) changed:")
    print(f"  Old state: {state_change.old_state} (type: {type(state_change.old_state).__name__})")
    print(f"  New state: {state_change.new_state} (type: {type(state_change.new_state).__name__})")
    print(f"  Raw old: {state_change.old_state_raw}")
    print(f"  Raw new: {state_change.new_state_raw}")
    print(f" last_updated: {state_change.last_updated}")
    
    # Example: Type-specific handling
    if state_change.data_type == 'numeric':
        if state_change.new_state is not None and state_change.old_state is not None:
            change = state_change.new_state - state_change.old_state
            print(f"  Numeric change: {'+' if change > 0 else ''}{change}")
    elif state_change.data_type == 'datetime':
        if state_change.new_state is not None and state_change.old_state is not None:
            diff = state_change.new_state - state_change.old_state
            print(f"  Time difference: {diff}")


def parse_entity(value):
    """Parse an ENTITY_ID[=TYPE] argument."""
    entity_id, _, data_type = value.partition("=")
    data_type = data_type or "str"
    if "." not in entity_id:
        raise argparse.ArgumentTypeError(f"invalid entity ID: {entity_id!r}")
    if data_type not in DATA_TYPES:
        raise argparse.ArgumentTypeError(
            f"invalid type {data_type!r} (choose from {', '.join(DATA_TYPES)})"
        )
    return entity_id, data_type


def parse_timezone(value):
    """Parse a timezone name."""
    try:
        return ZoneInfo(value)
    except (KeyError, ValueError, OSError):
        raise argparse.ArgumentTypeError(f"unknown timezone: {value!r}") from None


def parse_args(argv=None):
    """Parse the command line arguments."""
    parser = argparse.ArgumentParser(
        prog="m-hass-api",
        description="Show Home Assistant entities, then watch them for changes. "
        "Reads HA_HOSTNAME and HA_TOKEN from the environment or a .env file.",
    )
    parser.add_argument(
        "entities",
        nargs="*",
        type=parse_entity,
        metavar="ENTITY_ID[=TYPE]",
        help=f"entities to show; TYPE is one of {', '.join(DATA_TYPES)} "
        "(default: sun.sun, as str)",
    )
    parser.add_argument(
        "--tz",
        type=parse_timezone,
        help="timezone for timestamps, e.g. Europe/London (default: as received)",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=60,
        help="seconds to watch for changes (default: 60)",
    )
    return parser.parse_args(argv)


def localize(value, tz):
    """Format a timestamp string in the given timezone; return other values as is."""
    if tz is None or not isinstance(value, str) or "T" not in value:
        return value
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return value
    if timestamp.tzinfo is None:
        return value
    return timestamp.astimezone(tz).strftime(TIME_FORMAT)


def show_entities(client, entity_ids):
    """Print the current state, attributes and latest history of each entity."""
    states_df = client.get_states().set_index("entity_id")
    history_df = client.get_state_history(
        entity_ids, start_time=datetime.now(UTC) - timedelta(hours=1)
    )
    if not history_df.empty:
        history_df = history_df.sort_values(by="last_updated")

    for entity_id in entity_ids:
        if entity_id not in states_df.index:
            print(f"{entity_id}: not found")
            continue
        row = states_df.loc[entity_id]
        print(f"{entity_id}: {localize(row['state'], client.tz)}")
        for name, value in row["attributes"].items():
            print(f"  {name}: {localize(value, client.tz)}")

        entries = history_df
        if not history_df.empty:
            entries = history_df[history_df["entity_id"] == entity_id]
        if entries.empty:
            print("  No history in the last hour")
            continue
        print(f"  Latest history (up to {HISTORY_ROWS} entries from the last hour):")
        for entry in entries.tail(HISTORY_ROWS).itertuples():
            time = entry.last_updated.strftime(TIME_FORMAT)
            print(f"    {time}  {localize(entry.state, client.tz)}")


def main(argv=None) -> None:
    """Show the requested entities, then print their changes for a while."""
    args = parse_args(argv)
    entities = dict(args.entities) or {"sun.sun": "str"}

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Look for .env in the current directory, not next to the installed package
    load_dotenv(find_dotenv(usecwd=True))

    hostname = os.getenv("HA_HOSTNAME", "").rstrip("/")
    token = os.getenv("HA_TOKEN", "")
    missing = [
        name
        for name, value in (("HA_HOSTNAME", hostname), ("HA_TOKEN", token))
        if not value
    ]
    if missing:
        sys.exit(f"Missing required environment variables: {', '.join(missing)}")

    with HassApiClient(base_url=hostname, api_key=token, tz=args.tz) as client:
        try:
            show_entities(client, list(entities))
        except APIError as e:
            sys.exit(str(e))

    monitor = HassStateMonitor(
        hostname.replace("http", "ws", 1),  # http -> ws, https -> wss
        token,
        entities,
        on_state_change,
        tz=args.tz,
    )
    monitor.start()
    try:
        sleep(args.duration)
    except KeyboardInterrupt:
        pass
    finally:
        monitor.stop()


if __name__ == "__main__":
    main()
