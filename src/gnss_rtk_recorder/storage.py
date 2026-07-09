from __future__ import annotations

import csv
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .config import AppConfig


SCHEMA = "gnss-edge-recorder.v1"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def safe_session_id(value: str) -> str:
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
    cleaned = "".join(ch for ch in value if ch in allowed)
    if not cleaned or cleaned != value:
        raise ValueError("invalid session id")
    return cleaned


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


class StoragePolicy:
    def __init__(self, config: AppConfig):
        self.config = config
        self.root = config.storage.root.resolve()
        self.paths = {
            "db": self.root / "db",
            "sessions": self.root / "sessions",
            "exports": self.root / "exports",
            "logs": self.root / "logs",
            "tmp": self.root / "tmp",
        }

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for path in self.paths.values():
            path.mkdir(parents=True, exist_ok=True)
        self.validate()

    def validate(self) -> None:
        bad = []
        for name, path in self.paths.items():
            if not is_relative_to(path, self.root):
                bad.append("%s=%s" % (name, path))
        if bad:
            raise RuntimeError("writable path outside recorder data root: " + ", ".join(bad))

    def free_mb(self) -> int:
        usage = shutil.disk_usage(str(self.root))
        return int(usage.free / (1024 * 1024))

    def mode(self) -> str:
        free = self.free_mb()
        if free <= self.config.storage.write_pause_free_mb:
            return "write_paused"
        if free <= self.config.storage.raw_pause_free_mb:
            return "raw_paused"
        if free <= self.config.storage.warning_free_mb:
            return "warning"
        return "normal"

    def status(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "free_mb": self.free_mb(),
            "mode": self.mode(),
            "paths": {name: str(path) for name, path in self.paths.items()},
        }


class EventStore:
    def __init__(self, config: AppConfig, policy: StoragePolicy):
        self.config = config
        self.policy = policy
        self.db_path = policy.paths["db"] / "gnss-edge.sqlite"
        self.session_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        self.session_dir = policy.paths["sessions"] / self.session_id
        self.raw_path = self.session_dir / "raw.nmea"
        self.raw_bin_path = self.session_dir / "raw.bin"
        self.lock = threading.RLock()
        self.serial_state = "starting"
        self.serial_error: Optional[str] = None
        self.last_sentence_at: Optional[str] = None
        self.last_valid_position_at: Optional[str] = None
        self.sentence_rate = 0.0
        self.message_counters: dict[str, int] = {}
        self.parser_errors = 0
        self.quality_counters: dict[str, int] = {
            "nmea_checksum_invalid": 0,
            "framer_fragments": 0,
            "vendor_crc_unverified": 0,
        }
        self.current_fix: dict[str, Any] = {
            "fix_state": "waiting",
            "fix_quality": None,
            "latitude": None,
            "longitude": None,
            "satellites_used": None,
            "hdop": None,
            "altitude_m": None,
            "speed_kmh": None,
            "course_deg": None,
        }
        self.current_motion: dict[str, Any] = {
            "source": None,
            "source_seq": None,
            "receive_time_utc": None,
            "valid": False,
            "speed_kmh": None,
            "speed_mps": None,
            "heading_deg": None,
            "roll_deg": None,
            "pitch_deg": None,
            "ins_status": None,
            "position_type": None,
        }
        self._seq = 0
        self._last_rate_window = time.time()
        self._last_rate_count = 0

        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()
        self._seq = self._current_max_seq()
        self._init_session()
        self.enforce_retention()

    def close(self) -> None:
        with self.lock:
            self.conn.execute("UPDATE sessions SET ended_at = ? WHERE session_id = ?", (utc_now(), self.session_id))
            self.conn.commit()
            self.conn.close()

    def _init_db(self) -> None:
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA busy_timeout=3000")
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_info (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    schema TEXT NOT NULL,
                    version INTEGER NOT NULL
                );
                INSERT OR REPLACE INTO schema_info (id, schema, version)
                VALUES (1, 'gnss-edge-recorder.v1', 1);

                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    source TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    config_path TEXT,
                    session_dir TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS raw_sentences (
                    seq INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    receive_time_utc TEXT NOT NULL,
                    monotonic_time REAL NOT NULL,
                    sentence_type TEXT,
                    raw_text TEXT NOT NULL,
                    checksum_valid INTEGER,
                    checksum_scheme TEXT,
                    parser_error TEXT,
                    byte_length INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS parser_errors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seq INTEGER NOT NULL,
                    session_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    raw_text TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fix_snapshots (
                    seq INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    receive_time_utc TEXT NOT NULL,
                    fix_state TEXT NOT NULL,
                    fix_quality INTEGER,
                    latitude REAL,
                    longitude REAL,
                    satellites_used INTEGER,
                    hdop REAL,
                    altitude_m REAL,
                    speed_kmh REAL,
                    course_deg REAL
                );
                CREATE TABLE IF NOT EXISTS positions (
                    seq INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    receive_time_utc TEXT NOT NULL,
                    latitude REAL NOT NULL,
                    longitude REAL NOT NULL,
                    altitude_m REAL,
                    speed_kmh REAL,
                    course_deg REAL,
                    fix_quality INTEGER,
                    hdop REAL
                );
                CREATE TABLE IF NOT EXISTS satellite_snapshots (
                    seq INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    receive_time_utc TEXT NOT NULL,
                    talker TEXT,
                    satellites_in_view INTEGER,
                    snr_min INTEGER,
                    snr_avg REAL,
                    snr_max INTEGER
                );
                CREATE TABLE IF NOT EXISTS connection_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    time_utc TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail TEXT
                );
                CREATE TABLE IF NOT EXISTS storage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    time_utc TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    free_mb INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_raw_session_seq
                    ON raw_sentences(session_id, seq);
                CREATE INDEX IF NOT EXISTS idx_raw_session_time
                    ON raw_sentences(session_id, receive_time_utc);
                CREATE INDEX IF NOT EXISTS idx_positions_session_seq
                    ON positions(session_id, seq);
                CREATE INDEX IF NOT EXISTS idx_sessions_started
                    ON sessions(started_at);
                """
            )
            self.conn.commit()

    def _init_session(self) -> None:
        endpoint = "%s:%s" % (self.config.edge.host, self.config.edge.port)
        self.conn.execute(
            """
            INSERT OR REPLACE INTO sessions
                (session_id, started_at, source, endpoint, config_path, session_dir)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                self.session_id,
                utc_now(),
                "tcp",
                endpoint,
                str(self.config.config_path or ""),
                str(self.session_dir),
            ),
        )
        self.conn.commit()

    def _current_max_seq(self) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM raw_sentences").fetchone()
        return int(row["seq"] if row else 0)

    def enforce_retention(self) -> int:
        if self.config.storage.retention_days <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.config.storage.retention_days)).isoformat().replace("+00:00", "Z")
        with self.lock:
            rows = self.conn.execute(
                "SELECT session_id, session_dir FROM sessions WHERE started_at < ? AND session_id != ?",
                (cutoff, self.session_id),
            ).fetchall()
            deleted = 0
            for row in rows:
                sid = safe_session_id(row["session_id"])
                session_dir = Path(row["session_dir"])
                if is_relative_to(session_dir, self.policy.paths["sessions"]) and session_dir.exists():
                    shutil.rmtree(str(session_dir))
                for table in (
                    "raw_sentences",
                    "parser_errors",
                    "fix_snapshots",
                    "positions",
                    "satellite_snapshots",
                    "connection_events",
                    "storage_events",
                ):
                    self.conn.execute("DELETE FROM %s WHERE session_id = ?" % table, (sid,))
                self.conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
                deleted += 1
            if deleted:
                self.conn.commit()
            return deleted

    def record_connection(self, state: str, detail: Optional[str] = None) -> None:
        with self.lock:
            self.serial_state = state
            self.serial_error = detail
            self.conn.execute(
                "INSERT INTO connection_events (session_id, time_utc, state, detail) VALUES (?, ?, ?, ?)",
                (self.session_id, utc_now(), state, detail),
            )
            self.conn.commit()

    def record_storage_sample(self) -> None:
        status = self.policy.status()
        with self.lock:
            self.conn.execute(
                "INSERT INTO storage_events (session_id, time_utc, mode, free_mb) VALUES (?, ?, ?, ?)",
                (self.session_id, utc_now(), status["mode"], status["free_mb"]),
            )
            self.conn.commit()

    def ingest_many(self, sentences: list[tuple[str, dict[str, Any]]]) -> list[int]:
        if not sentences:
            return []
        seqs: list[int] = []
        raw_rows: list[tuple[Any, ...]] = []
        parser_rows: list[tuple[Any, ...]] = []
        parsed_rows: list[tuple[int, str, dict[str, Any]]] = []
        encoded_lines: list[bytes] = []

        with self.lock:
            storage_mode = self.policy.mode()
            for raw_line, parsed in sentences:
                now = utc_now()
                self._seq += 1
                seq = self._seq
                raw_line = raw_line.strip("\r\n")
                sentence_type = parsed.get("sentence_type") or parsed.get("type") or "UNKNOWN"
                checksum_value = parsed.get("checksum_valid")
                checksum_valid = None if checksum_value is None else bool(checksum_value)
                checksum_scheme = parsed.get("checksum_scheme")
                parser_error = parsed.get("parser_error")
                encoded = (raw_line + "\r\n").encode("ascii", errors="replace")

                seqs.append(seq)
                encoded_lines.append(encoded)
                parsed_rows.append((seq, now, parsed))
                raw_rows.append(
                    (
                        seq,
                        self.session_id,
                        now,
                        time.monotonic(),
                        sentence_type,
                        raw_line,
                        None if checksum_valid is None else int(checksum_valid),
                        checksum_scheme,
                        parser_error,
                        len(encoded),
                    )
                )
                if parser_error:
                    parser_rows.append((seq, self.session_id, parser_error, raw_line))
                self._record_counters(now, sentence_type, checksum_scheme, checksum_valid, parser_error)

            if storage_mode in ("normal", "warning"):
                payload = b"".join(encoded_lines)
                with self.raw_path.open("ab") as handle:
                    handle.write(payload)
                with self.raw_bin_path.open("ab") as handle:
                    handle.write(payload)

            self.conn.executemany(
                """
                INSERT INTO raw_sentences
                    (seq, session_id, receive_time_utc, monotonic_time, sentence_type,
                     raw_text, checksum_valid, checksum_scheme, parser_error, byte_length)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                raw_rows,
            )
            if parser_rows:
                self.conn.executemany(
                    "INSERT INTO parser_errors (seq, session_id, reason, raw_text) VALUES (?, ?, ?, ?)",
                    parser_rows,
                )
            for seq, now, parsed in parsed_rows:
                self._store_parsed(seq, now, parsed)
            self.conn.commit()
        return seqs

    def _record_counters(
        self,
        now: str,
        sentence_type: str,
        checksum_scheme: Optional[str],
        checksum_valid: Optional[bool],
        parser_error: Optional[str],
    ) -> None:
        self.last_sentence_at = now
        self.message_counters[sentence_type] = self.message_counters.get(sentence_type, 0) + 1
        if parser_error:
            self.parser_errors += 1
        if checksum_scheme == "nmea_xor" and checksum_valid is False:
            self.quality_counters["nmea_checksum_invalid"] += 1
        if checksum_scheme == "vendor_crc_unverified":
            self.quality_counters["vendor_crc_unverified"] += 1
        if parser_error == "framer_fragment":
            self.quality_counters["framer_fragments"] += 1

        self._last_rate_count += 1
        elapsed = max(0.001, time.time() - self._last_rate_window)
        if elapsed >= 1.0:
            self.sentence_rate = self._last_rate_count / elapsed
            self._last_rate_count = 0
            self._last_rate_window = time.time()

    def _store_parsed(self, seq: int, now: str, parsed: dict[str, Any]) -> None:
        self._merge_current_motion(seq, now, parsed)
        fix_state = parsed.get("fix_state")
        if fix_state:
            self._merge_current_fix(parsed)
            lat = parsed.get("latitude")
            lon = parsed.get("longitude")
            self.conn.execute(
                """
                INSERT OR REPLACE INTO fix_snapshots
                    (seq, session_id, receive_time_utc, fix_state, fix_quality,
                     latitude, longitude, satellites_used, hdop, altitude_m, speed_kmh, course_deg)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    seq,
                    self.session_id,
                    now,
                    fix_state,
                    parsed.get("fix_quality"),
                    lat,
                    lon,
                    parsed.get("satellites_used"),
                    parsed.get("hdop"),
                    parsed.get("altitude_m"),
                    parsed.get("speed_kmh"),
                    parsed.get("course_deg"),
                ),
            )
            if fix_state == "valid" and lat is not None and lon is not None:
                self.last_valid_position_at = now
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO positions
                        (seq, session_id, receive_time_utc, latitude, longitude, altitude_m,
                         speed_kmh, course_deg, fix_quality, hdop)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        seq,
                        self.session_id,
                        now,
                        lat,
                        lon,
                        parsed.get("altitude_m"),
                        parsed.get("speed_kmh"),
                        parsed.get("course_deg"),
                        parsed.get("fix_quality"),
                        parsed.get("hdop"),
                    ),
                )

        if parsed.get("sentence_type") == "GSV":
            snrs = [value for value in parsed.get("snrs", []) if value is not None]
            self.conn.execute(
                """
                INSERT OR REPLACE INTO satellite_snapshots
                    (seq, session_id, receive_time_utc, talker, satellites_in_view, snr_min, snr_avg, snr_max)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    seq,
                    self.session_id,
                    now,
                    parsed.get("talker"),
                    parsed.get("satellites_in_view"),
                    min(snrs) if snrs else None,
                    sum(snrs) / len(snrs) if snrs else None,
                    max(snrs) if snrs else None,
                ),
            )

    def _merge_current_fix(self, parsed: dict[str, Any]) -> None:
        fix_state = parsed.get("fix_state")
        if fix_state == "no_fix":
            self.current_fix.update(
                {
                    "fix_state": "no_fix",
                    "fix_quality": parsed.get("fix_quality"),
                    "latitude": None,
                    "longitude": None,
                    "satellites_used": parsed.get("satellites_used"),
                    "hdop": parsed.get("hdop"),
                    "altitude_m": None,
                    "speed_kmh": None,
                    "course_deg": None,
                }
            )
            return
        if fix_state == "valid":
            self.current_fix["fix_state"] = "valid"
            for key in ("fix_quality", "latitude", "longitude", "satellites_used", "hdop", "altitude_m", "speed_kmh", "course_deg"):
                value = parsed.get(key)
                if value is not None:
                    self.current_fix[key] = value

    def _merge_current_motion(self, seq: int, now: str, parsed: dict[str, Any]) -> None:
        speed_kmh = parsed.get("speed_kmh")
        horizontal_speed_mps = parsed.get("horizontal_speed_mps")
        speed_mps = parsed.get("speed_mps")
        if speed_kmh is None and horizontal_speed_mps is not None:
            speed_kmh = horizontal_speed_mps * 3.6
        if speed_mps is None and speed_kmh is not None:
            speed_mps = speed_kmh / 3.6
        if speed_kmh is None and speed_mps is None:
            return
        heading_deg = parsed.get("azimuth_deg")
        if heading_deg is None:
            heading_deg = parsed.get("course_deg")
        self.current_motion.update(
            {
                "source": parsed.get("motion_source") or parsed.get("sentence_type"),
                "source_seq": seq,
                "receive_time_utc": now,
                "valid": bool(parsed.get("motion_valid", True)),
                "speed_kmh": speed_kmh,
                "speed_mps": speed_mps,
                "heading_deg": heading_deg,
                "roll_deg": parsed.get("roll_deg"),
                "pitch_deg": parsed.get("pitch_deg"),
                "ins_status": parsed.get("ins_status"),
                "position_type": parsed.get("position_type"),
            }
        )
        if self.current_fix.get("fix_state") == "valid":
            self.current_fix["speed_kmh"] = speed_kmh
            if parsed.get("course_deg") is not None:
                self.current_fix["course_deg"] = parsed.get("course_deg")

    def latest_position(self) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM positions WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
            (self.session_id,),
        ).fetchone()
        return dict(row) if row else None

    def status(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "session_id": self.session_id,
            "edge": {
                "state": self.serial_state,
                "detail": self.serial_error,
                "host": self.config.edge.host,
                "port": self.config.edge.port,
                "last_sentence_at": self.last_sentence_at,
                "sentence_rate": round(self.sentence_rate, 2),
                "message_counters": dict(self.message_counters),
                "parser_errors": self.parser_errors,
                "quality_counters": dict(self.quality_counters),
            },
            "fix": dict(self.current_fix),
            "motion": dict(self.current_motion),
            "latest_position": self.latest_position(),
            "last_valid_position_at": self.last_valid_position_at,
            "storage": self.policy.status(),
            "raw_path": str(self.raw_path),
            "db_path": str(self.db_path),
            "time_utc": utc_now(),
        }


def latest_session(db_path: Path) -> Optional[dict[str, Any]]:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM sessions ORDER BY started_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def read_status_from_db(db_path: Path, session_id: Optional[str] = None) -> dict[str, Any]:
    if not db_path.exists():
        raise FileNotFoundError(str(db_path))
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if session_id is None or session_id == "latest":
            session = conn.execute("SELECT * FROM sessions ORDER BY started_at DESC LIMIT 1").fetchone()
        else:
            session = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (safe_session_id(session_id),)).fetchone()
        if session is None:
            raise ValueError("session not found")
        sid = session["session_id"]
        latest_raw = conn.execute(
            "SELECT seq, receive_time_utc, sentence_type, raw_text, parser_error FROM raw_sentences WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
            (sid,),
        ).fetchone()
        latest_position_row = conn.execute(
            "SELECT * FROM positions WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
            (sid,),
        ).fetchone()
        connection = conn.execute(
            "SELECT state, detail, time_utc FROM connection_events WHERE session_id = ? ORDER BY id DESC LIMIT 1",
            (sid,),
        ).fetchone()
        counts = conn.execute(
            "SELECT sentence_type, COUNT(*) AS count FROM raw_sentences WHERE session_id = ? GROUP BY sentence_type ORDER BY count DESC",
            (sid,),
        ).fetchall()
        return {
            "schema": SCHEMA,
            "session": dict(session),
            "connection": dict(connection) if connection else None,
            "latest_raw": dict(latest_raw) if latest_raw else None,
            "latest_position": dict(latest_position_row) if latest_position_row else None,
            "message_counters": {row["sentence_type"]: row["count"] for row in counts},
        }
    finally:
        conn.close()


def export_positions_csv(db_path: Path, session_id: str, output_path: Path) -> Path:
    if session_id == "latest":
        session = latest_session(db_path)
        if session is None:
            raise ValueError("session not found")
        session_id = session["session_id"]
    sid = safe_session_id(session_id)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM positions WHERE session_id = ? ORDER BY seq ASC", (sid,)).fetchall()
    finally:
        conn.close()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["seq", "receive_time_utc", "latitude", "longitude", "altitude_m", "speed_kmh", "course_deg", "fix_quality", "hdop"]
    with output_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({key: row[key] for key in fields})
    return output_path
