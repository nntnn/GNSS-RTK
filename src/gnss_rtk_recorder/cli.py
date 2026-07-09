from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from .config import AppConfig, load_config
from .receiver import EdgeTcpReceiver, probe_edge
from .storage import EventStore, StoragePolicy, export_positions_csv, read_status_from_db


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        args.command = "run"
    try:
        if args.command == "run":
            return run_command(args)
        if args.command == "doctor":
            return doctor_command(args)
        if args.command == "status":
            return status_command(args)
        if args.command == "export-csv":
            return export_csv_command(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print("%s: %s" % (exc.__class__.__name__, exc), file=sys.stderr)
        return 1
    parser.print_help()
    return 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Headless EDGE GNSS Raw NMEA recorder")
    parser.add_argument("--config", default=None, help="Path to recorder TOML config")
    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser("run", help="Connect to EDGE and keep recording")
    run_parser.add_argument("--config", default=argparse.SUPPRESS, help="Path to recorder TOML config")
    run_parser.add_argument("--json", action="store_true", help="Print periodic status as JSON")
    run_parser.add_argument("--quiet", action="store_true", help="Do not print periodic status")

    doctor_parser = subparsers.add_parser("doctor", help="Check TCP reachability and sample one NMEA sentence")
    doctor_parser.add_argument("--config", default=argparse.SUPPRESS, help="Path to recorder TOML config")
    doctor_parser.add_argument("--read-seconds", type=float, default=5.0, help="Seconds to wait for data after connecting")
    doctor_parser.add_argument("--json", action="store_true", help="Print result as JSON")

    status_parser = subparsers.add_parser("status", help="Read the latest saved session status from SQLite")
    status_parser.add_argument("--config", default=argparse.SUPPRESS, help="Path to recorder TOML config")
    status_parser.add_argument("--session", default="latest", help="Session id or 'latest'")
    status_parser.add_argument("--json", action="store_true", help="Print status as JSON")

    export_parser = subparsers.add_parser("export-csv", help="Export saved positions to CSV")
    export_parser.add_argument("--config", default=argparse.SUPPRESS, help="Path to recorder TOML config")
    export_parser.add_argument("--session", default="latest", help="Session id or 'latest'")
    export_parser.add_argument("--output", default=None, help="Output CSV path")
    return parser


def run_command(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    policy = StoragePolicy(config)
    policy.ensure()
    store = EventStore(config, policy)
    receiver = EdgeTcpReceiver(config, store)
    stop_event = threading.Event()

    def stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    worker = threading.Thread(target=receiver.run_forever, args=(stop_event,), name="edge-tcp-receiver", daemon=True)
    worker.start()
    try:
        if not args.quiet:
            print("recording session=%s endpoint=%s:%s raw=%s db=%s" % (store.session_id, config.edge.host, config.edge.port, store.raw_path, store.db_path), flush=True)
        interval = max(1.0, float(config.runtime.status_interval_seconds))
        while not stop_event.wait(interval):
            store.record_storage_sample()
            if not args.quiet:
                status = store.status()
                print(_format_live_status(status, as_json=args.json), flush=True)
    finally:
        stop_event.set()
        worker.join(timeout=3)
        store.close()
    return 0


def doctor_command(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    try:
        result = probe_edge(config, read_seconds=max(0.1, args.read_seconds))
    except Exception as exc:
        result = {
            "endpoint": "%s:%s" % (config.edge.host, config.edge.port),
            "connected": False,
            "error": "%s: %s" % (exc.__class__.__name__, exc),
        }
        print_json_or_human(result, args.json)
        return 1
    print_json_or_human(result, args.json)
    return 0 if result.get("line_count", 0) else 2


def status_command(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    policy = StoragePolicy(config)
    db_path = policy.paths["db"] / "gnss-edge.sqlite"
    status = read_status_from_db(db_path, session_id=args.session)
    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        print(_format_saved_status(status))
    return 0


def export_csv_command(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    policy = StoragePolicy(config)
    db_path = policy.paths["db"] / "gnss-edge.sqlite"
    output = Path(args.output) if args.output else policy.paths["exports"] / ("%s-positions.csv" % args.session)
    path = export_positions_csv(db_path, session_id=args.session, output_path=output)
    print(str(path))
    return 0


def print_json_or_human(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for key, value in payload.items():
        print("%s: %s" % (key, value))


def _format_live_status(status: dict[str, Any], as_json: bool) -> str:
    if as_json:
        return json.dumps(status, ensure_ascii=False)
    edge = status["edge"]
    fix = status["fix"]
    counters = edge["message_counters"]
    latest = status.get("latest_position")
    position = "none"
    if latest:
        position = "%.8f,%.8f seq=%s" % (latest["latitude"], latest["longitude"], latest["seq"])
    return (
        "state=%s rate=%s/s last=%s fix=%s sats=%s messages=%s position=%s storage=%s free_mb=%s"
        % (
            edge["state"],
            edge["sentence_rate"],
            edge["last_sentence_at"],
            fix["fix_state"],
            fix["satellites_used"],
            counters,
            position,
            status["storage"]["mode"],
            status["storage"]["free_mb"],
        )
    )


def _format_saved_status(status: dict[str, Any]) -> str:
    session = status["session"]
    connection = status["connection"] or {}
    latest_raw = status["latest_raw"] or {}
    latest_position = status["latest_position"] or {}
    lines = [
        "session: %s" % session["session_id"],
        "started_at: %s" % session["started_at"],
        "ended_at: %s" % session["ended_at"],
        "endpoint: %s" % session["endpoint"],
        "connection: %s %s" % (connection.get("state"), connection.get("detail")),
        "latest_raw: seq=%s type=%s time=%s" % (latest_raw.get("seq"), latest_raw.get("sentence_type"), latest_raw.get("receive_time_utc")),
        "messages: %s" % status["message_counters"],
    ]
    if latest_position:
        lines.append(
            "latest_position: seq=%s lat=%.8f lon=%.8f time=%s"
            % (
                latest_position["seq"],
                latest_position["latitude"],
                latest_position["longitude"],
                latest_position["receive_time_utc"],
            )
        )
    else:
        lines.append("latest_position: none")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
