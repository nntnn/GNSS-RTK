import csv
import json
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import AppConfig, SCHEMA
from .csv_safety import neutralize_csv_cell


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
        self.root = config.root.resolve()
        self.paths = {
            "app": self.root / "app",
            "venv": self.root / "app" / ".venv",
            "tmp": self.root / "data" / "tmp",
            "pip_cache": self.root / "data" / "cache" / "pip",
            "npm_cache": self.root / "data" / "cache" / "npm",
            "browser_cache": self.root / "data" / "cache" / "browser",
            "db": self.root / "data" / "db",
            "sessions": self.root / "data" / "sessions",
            "recordings": self.root / "data" / "recordings",
            "exports": self.root / "data" / "exports",
            "logs": self.root / "data" / "logs",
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
        for env_name in ("TMP", "TEMP", "PIP_CACHE_DIR", "npm_config_cache"):
            value = os.environ.get(env_name)
            if value and not is_relative_to(Path(value), self.root):
                bad.append("%s=%s" % (env_name, value))
        if bad:
            raise RuntimeError("Writable path outside HI_EDGE_ROOT: " + ", ".join(bad))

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

    def status(self) -> Dict[str, Any]:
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
        self.root = policy.root
        self.db_path = policy.paths["db"] / "edge-map.sqlite"
        self.session_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        self.session_dir = policy.paths["sessions"] / self.session_id
        self.raw_path = self.session_dir / "raw.nmea"
        self.raw_bin_path = self.session_dir / "raw.bin"
        self.recording_id: Optional[str] = None
        self.recording_path: Optional[Path] = None
        self.recording_started_at: Optional[str] = None
        self.recording_line_count = 0
        self.recording_byte_count = 0
        self.recording_error: Optional[str] = None
        self.last_recording_status: Optional[Dict[str, Any]] = None
        self.lock = threading.RLock()
        self.message_counters: Dict[str, int] = {}
        self.parser_errors = 0
        self.quality_counters: Dict[str, int] = {
            "nmea_checksum_invalid": 0,
            "framer_fragments": 0,
            "vendor_crc_unverified": 0,
        }
        self.last_sentence_at: Optional[str] = None
        self.last_valid_position_at: Optional[str] = None
        self.current_fix: Dict[str, Any] = {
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
        self.current_motion: Dict[str, Any] = {
            "source": None,
            "source_seq": None,
            "receive_time_utc": None,
            "valid": False,
            "speed_kmh": None,
            "speed_mps": None,
            "speed_3d_kmh": None,
            "horizontal_speed_mps": None,
            "vertical_speed_mps": None,
            "course_deg": None,
            "heading_deg": None,
            "roll_deg": None,
            "pitch_deg": None,
            "ins_status": None,
            "position_type": None,
            "undulation_m": None,
            "vn_mps": None,
            "ve_mps": None,
            "vu_mps": None,
        }
        self.serial_state = "starting"
        self.serial_error: Optional[str] = None
        self.sentence_rate = 0.0
        self._last_rate_window = time.time()
        self._last_rate_count = 0
        self._seq = 0
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()
        self._seq = self._current_max_seq()
        self._init_session()
        self.enforce_retention()

    def close(self) -> None:
        with self.lock:
            if self.recording_id is not None:
                self.stop_recording("application shutdown")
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
                INSERT OR REPLACE INTO schema_info (id, schema, version) VALUES (1, 'edge-map.v1', 2);

                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    port TEXT,
                    baud_rate INTEGER,
                    app_version TEXT,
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
                    course_deg REAL,
                    stale INTEGER NOT NULL DEFAULT 0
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
                CREATE TABLE IF NOT EXISTS recordings (
                    recording_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    path TEXT NOT NULL,
                    line_count INTEGER NOT NULL DEFAULT 0,
                    byte_count INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_raw_session_seq ON raw_sentences(session_id, seq);
                CREATE INDEX IF NOT EXISTS idx_raw_session_time ON raw_sentences(session_id, receive_time_utc);
                CREATE INDEX IF NOT EXISTS idx_raw_type_time ON raw_sentences(sentence_type, receive_time_utc);
                CREATE INDEX IF NOT EXISTS idx_positions_session_seq ON positions(session_id, seq);
                CREATE INDEX IF NOT EXISTS idx_recordings_session_started ON recordings(session_id, started_at);
                """
            )
            self._migrate_raw_sentences_schema()
            self._create_raw_sentences_indexes()
            self.conn.commit()

    def _create_raw_sentences_indexes(self) -> None:
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_raw_session_seq ON raw_sentences(session_id, seq)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_raw_session_time ON raw_sentences(session_id, receive_time_utc)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_raw_type_time ON raw_sentences(sentence_type, receive_time_utc)")

    def _migrate_raw_sentences_schema(self) -> None:
        columns = {row["name"]: row for row in self.conn.execute("PRAGMA table_info(raw_sentences)").fetchall()}
        checksum_column = columns.get("checksum_valid")
        if checksum_column is not None and int(checksum_column["notnull"]) == 1:
            self.conn.execute("ALTER TABLE raw_sentences RENAME TO raw_sentences_legacy")
            self.conn.execute(
                """
                CREATE TABLE raw_sentences (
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
                )
                """
            )
            legacy_columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(raw_sentences_legacy)").fetchall()}
            scheme_expr = (
                "COALESCE(checksum_scheme, CASE WHEN raw_text LIKE '$%' THEN 'nmea_xor' WHEN raw_text LIKE '#%' THEN 'vendor_crc_unverified' ELSE NULL END)"
                if "checksum_scheme" in legacy_columns
                else "CASE WHEN raw_text LIKE '$%' THEN 'nmea_xor' WHEN raw_text LIKE '#%' THEN 'vendor_crc_unverified' ELSE NULL END"
            )
            self.conn.execute(
                """
                INSERT INTO raw_sentences (
                    seq,
                    session_id,
                    receive_time_utc,
                    monotonic_time,
                    sentence_type,
                    raw_text,
                    checksum_valid,
                    checksum_scheme,
                    parser_error,
                    byte_length
                )
                SELECT
                    seq,
                    session_id,
                    receive_time_utc,
                    monotonic_time,
                    sentence_type,
                    raw_text,
                    CASE WHEN raw_text LIKE '#%' OR raw_text NOT LIKE '$%' THEN NULL ELSE checksum_valid END,
                    """
                + scheme_expr
                + """,
                    parser_error,
                    byte_length
                FROM raw_sentences_legacy
                """
            )
            self.conn.execute("DROP TABLE raw_sentences_legacy")
            return

        if "checksum_scheme" not in columns:
            self.conn.execute("ALTER TABLE raw_sentences ADD COLUMN checksum_scheme TEXT")
        self.conn.execute(
            """
            UPDATE raw_sentences
            SET checksum_scheme = CASE
                WHEN raw_text LIKE '$%' THEN 'nmea_xor'
                WHEN raw_text LIKE '#%' THEN 'vendor_crc_unverified'
                ELSE NULL
            END
            WHERE checksum_scheme IS NULL
            """
        )
        self.conn.execute("UPDATE raw_sentences SET checksum_valid = NULL WHERE raw_text LIKE '#%' OR raw_text NOT LIKE '$%'")

    def _init_session(self) -> None:
        source = str(self.config.serial.source or "").strip().lower().replace("-", "_")
        session_port = self.config.serial.port
        if source in ("tcp", "tcp_client", "ethernet", "network", "tcp_server", "tcp_listen", "udp", "udp_server", "udp_listen"):
            session_port = "%s:%s:%s" % (self.config.serial.source, self.config.serial.network_host, self.config.serial.network_port)
        self.conn.execute(
            "INSERT OR REPLACE INTO sessions (session_id, started_at, port, baud_rate, app_version, config_path, session_dir) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                self.session_id,
                utc_now(),
                session_port,
                self.config.serial.baud_rate,
                "0.1.0",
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
                recording_dir = self.policy.paths["recordings"] / sid
                if is_relative_to(recording_dir, self.policy.paths["recordings"]) and recording_dir.exists():
                    shutil.rmtree(str(recording_dir))
                for table in ("raw_sentences", "parser_errors", "fix_snapshots", "positions", "satellite_snapshots", "connection_events", "storage_events", "recordings"):
                    self.conn.execute("DELETE FROM %s WHERE session_id = ?" % table, (sid,))
                self.conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
                deleted += 1
            if deleted:
                self.conn.commit()
            return deleted

    def next_seq(self) -> int:
        with self.lock:
            self._seq += 1
            return self._seq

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

    def recording_status(self) -> Dict[str, Any]:
        if self.recording_id is None:
            if self.last_recording_status is not None:
                return dict(self.last_recording_status)
            return {
                "active": False,
                "recording_id": None,
                "started_at": None,
                "ended_at": None,
                "path": None,
                "line_count": 0,
                "byte_count": 0,
                "error": None,
            }
        return {
            "active": True,
            "recording_id": self.recording_id,
            "started_at": self.recording_started_at,
            "ended_at": None,
            "path": str(self.recording_path) if self.recording_path else None,
            "line_count": self.recording_line_count,
            "byte_count": self.recording_byte_count,
            "error": self.recording_error,
        }

    def start_recording(self) -> Dict[str, Any]:
        with self.lock:
            if self.recording_id is not None:
                return self.recording_status()
            mode = self.policy.mode()
            if mode not in ("normal", "warning"):
                raise RuntimeError("recording unavailable while storage mode is %s" % mode)
            recording_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            recording_dir = self.policy.paths["recordings"] / self.session_id
            recording_dir.mkdir(parents=True, exist_ok=True)
            recording_path = recording_dir / ("%s.nmea" % recording_id)
            if not is_relative_to(recording_path, self.policy.paths["recordings"]):
                raise RuntimeError("recording path outside allowlist")
            started_at = utc_now()
            try:
                recording_path.touch()
                self.conn.execute(
                    "INSERT INTO recordings (recording_id, session_id, started_at, path, line_count, byte_count, status) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (recording_id, self.session_id, started_at, str(recording_path), 0, 0, "recording"),
                )
                self.conn.commit()
            except Exception as exc:
                try:
                    self.conn.rollback()
                except Exception:
                    pass
                try:
                    if recording_path.exists():
                        recording_path.unlink()
                except Exception:
                    pass
                raise RuntimeError("recording start failed: %s: %s" % (exc.__class__.__name__, exc))
            self.recording_id = recording_id
            self.recording_path = recording_path
            self.recording_started_at = started_at
            self.recording_line_count = 0
            self.recording_byte_count = 0
            self.recording_error = None
            self.last_recording_status = None
            return self.recording_status()

    def stop_recording(self, error: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            status = self.recording_status()
            if self.recording_id is None:
                return status
            ended_at = utc_now()
            final_status = "error" if error else "stopped"
            self.recording_error = error or self.recording_error
            self.conn.execute(
                "UPDATE recordings SET ended_at = ?, line_count = ?, byte_count = ?, status = ?, error = ? WHERE recording_id = ?",
                (ended_at, self.recording_line_count, self.recording_byte_count, final_status, self.recording_error, self.recording_id),
            )
            self.conn.commit()
            status = self.recording_status()
            status["ended_at"] = ended_at
            status["active"] = False
            self.last_recording_status = dict(status)
            self.recording_id = None
            self.recording_path = None
            self.recording_started_at = None
            self.recording_line_count = 0
            self.recording_byte_count = 0
            return status

    def _record_raw_if_active(self, encoded: bytes) -> None:
        self._record_raw_batch_if_active([encoded], self.policy.mode())

    def _record_raw_batch_if_active(self, encoded_lines: List[bytes], storage_mode: str) -> None:
        if self.recording_id is None or self.recording_path is None:
            return
        if storage_mode not in ("normal", "warning"):
            self.stop_recording("storage mode changed to %s" % storage_mode)
            return
        try:
            with self.recording_path.open("ab") as handle:
                handle.write(b"".join(encoded_lines))
            self.recording_line_count += len(encoded_lines)
            self.recording_byte_count += sum(len(encoded) for encoded in encoded_lines)
            self.conn.execute(
                "UPDATE recordings SET line_count = ?, byte_count = ? WHERE recording_id = ?",
                (self.recording_line_count, self.recording_byte_count, self.recording_id),
            )
        except Exception as exc:
            self.stop_recording("recording write failed: %s: %s" % (exc.__class__.__name__, exc))

    def ingest(self, raw_line: str, parsed: Dict[str, Any]) -> int:
        return self.ingest_many([(raw_line, parsed)])[0]

    def ingest_many(self, sentences: List[Tuple[str, Dict[str, Any]]]) -> List[int]:
        if not sentences:
            return []
        seqs: List[int] = []
        raw_rows: List[Tuple[Any, ...]] = []
        parser_rows: List[Tuple[Any, ...]] = []
        parsed_rows: List[Tuple[int, str, Dict[str, Any]]] = []
        encoded_lines: List[bytes] = []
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
                self.last_sentence_at = now
                self.message_counters[sentence_type] = self.message_counters.get(sentence_type, 0) + 1
                if checksum_scheme == "nmea_xor" and checksum_valid is False:
                    self.quality_counters["nmea_checksum_invalid"] += 1
                if checksum_scheme == "vendor_crc_unverified":
                    self.quality_counters["vendor_crc_unverified"] += 1
                if parser_error == "framer_fragment":
                    self.quality_counters["framer_fragments"] += 1
            self.parser_errors += len(parser_rows)
            self._last_rate_count += len(sentences)
            elapsed = max(0.001, time.time() - self._last_rate_window)
            if elapsed >= 1.0:
                self.sentence_rate = self._last_rate_count / elapsed
                self._last_rate_count = 0
                self._last_rate_window = time.time()
            if storage_mode in ("normal", "warning"):
                payload = b"".join(encoded_lines)
                with self.raw_path.open("ab") as handle:
                    handle.write(payload)
                with self.raw_bin_path.open("ab") as handle:
                    handle.write(payload)
            self._record_raw_batch_if_active(encoded_lines, storage_mode)
            self.conn.executemany(
                "INSERT INTO raw_sentences (seq, session_id, receive_time_utc, monotonic_time, sentence_type, raw_text, checksum_valid, checksum_scheme, parser_error, byte_length) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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

    def _store_parsed(self, seq: int, now: str, parsed: Dict[str, Any]) -> None:
        self._merge_current_motion(seq, now, parsed)
        fix_state = parsed.get("fix_state")
        if fix_state:
            self._merge_current_fix(parsed)
            lat = parsed.get("latitude")
            lon = parsed.get("longitude")
            self.conn.execute(
                "INSERT OR REPLACE INTO fix_snapshots (seq, session_id, receive_time_utc, fix_state, fix_quality, latitude, longitude, satellites_used, hdop, altitude_m, speed_kmh, course_deg, stale) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                    0,
                ),
            )
            if fix_state == "valid" and lat is not None and lon is not None:
                self.last_valid_position_at = now
                self.conn.execute(
                    "INSERT OR REPLACE INTO positions (seq, session_id, receive_time_utc, latitude, longitude, altitude_m, speed_kmh, course_deg, fix_quality, hdop) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                "INSERT OR REPLACE INTO satellite_snapshots (seq, session_id, receive_time_utc, talker, satellites_in_view, snr_min, snr_avg, snr_max) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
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

    def _merge_current_fix(self, parsed: Dict[str, Any]) -> None:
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

    def _merge_current_motion(self, seq: int, now: str, parsed: Dict[str, Any]) -> None:
        speed_kmh = parsed.get("speed_kmh")
        horizontal_speed_mps = parsed.get("horizontal_speed_mps")
        speed_mps = parsed.get("speed_mps")
        if speed_kmh is None and horizontal_speed_mps is None and speed_mps is None:
            return
        if speed_kmh is None and horizontal_speed_mps is not None:
            speed_kmh = horizontal_speed_mps * 3.6
        if speed_mps is None and speed_kmh is not None:
            speed_mps = speed_kmh / 3.6
        source = parsed.get("motion_source") or parsed.get("sentence_type")
        motion_valid = bool(parsed.get("motion_valid", True))
        heading_deg = parsed.get("azimuth_deg")
        if heading_deg is None:
            heading_deg = parsed.get("course_deg")
        if not motion_valid:
            self.current_motion.update(
                {
                    "source": source,
                    "source_seq": seq,
                    "receive_time_utc": now,
                    "valid": False,
                    "speed_kmh": None,
                    "speed_mps": None,
                    "speed_3d_kmh": None,
                    "horizontal_speed_mps": None,
                    "vertical_speed_mps": None,
                    "course_deg": None,
                    "heading_deg": None,
                    "roll_deg": parsed.get("roll_deg"),
                    "pitch_deg": parsed.get("pitch_deg"),
                    "ins_status": parsed.get("ins_status"),
                    "position_type": parsed.get("position_type"),
                    "undulation_m": parsed.get("undulation_m"),
                    "vn_mps": parsed.get("vn_mps"),
                    "ve_mps": parsed.get("ve_mps"),
                    "vu_mps": parsed.get("vu_mps"),
                }
            )
            if self.current_fix.get("fix_state") == "valid":
                self.current_fix["speed_kmh"] = None
                self.current_fix["course_deg"] = None
            return
        self.current_motion.update(
            {
                "source": source,
                "source_seq": seq,
                "receive_time_utc": now,
                "valid": True,
                "speed_kmh": speed_kmh,
                "speed_mps": speed_mps,
                "speed_3d_kmh": parsed.get("speed_3d_kmh"),
                "horizontal_speed_mps": horizontal_speed_mps,
                "vertical_speed_mps": parsed.get("vertical_speed_mps"),
                "course_deg": parsed.get("course_deg"),
                "heading_deg": heading_deg,
                "roll_deg": parsed.get("roll_deg"),
                "pitch_deg": parsed.get("pitch_deg"),
                "ins_status": parsed.get("ins_status"),
                "position_type": parsed.get("position_type"),
                "undulation_m": parsed.get("undulation_m"),
                "vn_mps": parsed.get("vn_mps"),
                "ve_mps": parsed.get("ve_mps"),
                "vu_mps": parsed.get("vu_mps"),
            }
        )
        if self.current_fix.get("fix_state") == "valid":
            self.current_fix["speed_kmh"] = speed_kmh
            if parsed.get("course_deg") is not None:
                self.current_fix["course_deg"] = parsed.get("course_deg")

    def latest_position(self) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM positions WHERE session_id = ? ORDER BY seq DESC LIMIT 1", (self.session_id,)).fetchone()
        return dict(row) if row else None

    def latest_fix(self) -> Optional[Dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM fix_snapshots WHERE session_id = ? ORDER BY seq DESC LIMIT 1", (self.session_id,)).fetchone()
        return dict(row) if row else None

    def raw_tail(self, limit: int = 50) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT seq, receive_time_utc, sentence_type, raw_text, checksum_valid, checksum_scheme, parser_error FROM raw_sentences WHERE session_id = ? ORDER BY seq DESC LIMIT ?",
            (self.session_id, min(limit, 500)),
        ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def track(self, session_id: Optional[str] = None, since_seq: int = 0, limit: int = 1000) -> List[Dict[str, Any]]:
        sid = safe_session_id(session_id or self.session_id)
        rows = self.conn.execute(
            "SELECT * FROM positions WHERE session_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
            (sid, since_seq, min(limit, 5000)),
        ).fetchall()
        return [dict(row) for row in rows]

    def track_tail(self, session_id: Optional[str] = None, limit: int = 5000) -> List[Dict[str, Any]]:
        sid = safe_session_id(session_id or self.session_id)
        rows = self.conn.execute(
            "SELECT * FROM (SELECT * FROM positions WHERE session_id = ? ORDER BY seq DESC LIMIT ?) ORDER BY seq ASC",
            (sid, min(limit, 5000)),
        ).fetchall()
        return [dict(row) for row in rows]

    def track_overview(self, session_id: Optional[str] = None, limit: int = 5000) -> List[Dict[str, Any]]:
        sid = safe_session_id(session_id or self.session_id)
        max_points = max(2, min(limit, 5000))
        rows = [dict(row) for row in self.conn.execute("SELECT * FROM positions WHERE session_id = ? ORDER BY seq ASC", (sid,)).fetchall()]
        if len(rows) <= max_points:
            return rows
        step = (len(rows) - 1) / float(max_points - 1)
        sampled = []
        last_index = -1
        for index in range(max_points):
            row_index = round(index * step)
            if row_index != last_index:
                sampled.append(rows[row_index])
                last_index = row_index
        if sampled[-1]["seq"] != rows[-1]["seq"]:
            sampled[-1] = rows[-1]
        return sampled

    def sessions(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT
                s.*,
                COUNT(r.recording_id) AS recording_count,
                COALESCE(SUM(r.line_count), 0) AS recording_line_count,
                COALESCE(SUM(r.byte_count), 0) AS recording_byte_count
            FROM sessions s
            LEFT JOIN recordings r ON r.session_id = s.session_id
            GROUP BY s.session_id
            ORDER BY s.started_at DESC
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def recordings(self, session_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        bounded_limit = max(1, min(limit, 500))
        if session_id is not None:
            sid = safe_session_id(session_id)
            rows = self.conn.execute(
                "SELECT * FROM recordings WHERE session_id = ? ORDER BY started_at DESC LIMIT ?",
                (sid, bounded_limit),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM recordings ORDER BY started_at DESC LIMIT ?", (bounded_limit,)).fetchall()
        return [dict(row) for row in rows]

    def motion_status(self) -> Dict[str, Any]:
        with self.lock:
            return dict(self.current_motion)

    def status(self) -> Dict[str, Any]:
        storage = self.policy.status()
        latest_position = self.latest_position()
        return {
            "schema": SCHEMA,
            "session_id": self.session_id,
            "serial": {
                "source": self.config.serial.source,
                "state": self.serial_state,
                "error": self.serial_error,
                "port": self.config.serial.port,
                "baud_rate": self.config.serial.baud_rate,
                "network_host": self.config.serial.network_host,
                "network_port": self.config.serial.network_port,
                "network_endpoint": "%s:%s" % (self.config.serial.network_host, self.config.serial.network_port),
                "fixture_path": self.config.serial.fixture_path,
                "last_sentence_at": self.last_sentence_at,
                "sentence_rate": round(self.sentence_rate, 2),
                "message_counters": self.message_counters,
                "parser_errors": self.parser_errors,
                "quality_counters": dict(self.quality_counters),
            },
            "fix": dict(self.current_fix),
            "motion": dict(self.current_motion),
            "latest_position": latest_position,
            "last_valid_position_at": self.last_valid_position_at,
            "recording": self.recording_status(),
            "storage": storage,
            "time_utc": utc_now(),
        }

    def export_csv(self, session_id: Optional[str], output_path: Path) -> Path:
        rows = self.track(session_id=session_id)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with output_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=["seq", "receive_time_utc", "latitude", "longitude", "altitude_m", "speed_kmh", "course_deg", "fix_quality", "hdop"])
            writer.writeheader()
            for row in rows:
                writer.writerow({key: neutralize_csv_cell(row.get(key)) for key in writer.fieldnames})
        return output_path

    def export_geojson(self, session_id: Optional[str], output_path: Path) -> Path:
        rows = self.track(session_id=session_id)
        features = []
        for row in rows:
            features.append(
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [row["longitude"], row["latitude"]]},
                    "properties": {key: row.get(key) for key in row.keys() if key not in ("latitude", "longitude")},
                }
            )
        payload = {"type": "FeatureCollection", "features": features}
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return output_path
