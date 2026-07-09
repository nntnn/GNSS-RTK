import os
import sqlite3
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hi_edge_map.config import AppConfig, MapConfig, ReplayConfig, SerialConfig, ServerConfig, StorageConfig, configure_process_environment
from hi_edge_map.nmea import parse_nmea
from hi_edge_map.storage import EventStore, StoragePolicy, safe_session_id


def make_config(tmp_path):
    return AppConfig(
        root=tmp_path,
        serial=SerialConfig(source="none"),
        storage=StorageConfig(warning_free_mb=1, raw_pause_free_mb=1, write_pause_free_mb=1),
        server=ServerConfig(allow_debug_ingest=True),
        map=MapConfig(),
        replay=ReplayConfig(),
    )


def test_storage_policy_rejects_writable_paths_outside_root(tmp_path, monkeypatch):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    monkeypatch.setenv("TMP", os.path.expanduser("~"))

    with pytest.raises(RuntimeError):
        StoragePolicy(cfg).validate()


def test_safe_session_id_rejects_path_traversal():
    assert safe_session_id("20260526_010203") == "20260526_010203"

    with pytest.raises(ValueError):
        safe_session_id("../20260526")


def test_session_ids_include_subsecond_precision(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    first = EventStore(cfg, policy)
    second = None
    try:
        second = EventStore(cfg, policy)

        assert first.session_id != second.session_id
    finally:
        first.close()
        if second is not None:
            second.close()


def test_event_store_persists_nofix_and_valid_positions(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    try:
        nofix_seq = store.ingest("$GNGGA,,,,,,0,,,,,,,,*78", parse_nmea("$GNGGA,,,,,,0,,,,,,,,*78"))
        status = store.status()

        assert nofix_seq == 1
        assert status["fix"]["fix_state"] == "no_fix"
        assert status["latest_position"] is None
        assert store.raw_tail(1)[0]["raw_text"] == "$GNGGA,,,,,,0,,,,,,,,*78"

        valid = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
        valid_seq = store.ingest(valid, parse_nmea(valid))
        latest = store.latest_position()

        assert valid_seq == 2
        assert latest is not None
        assert latest["latitude"] == pytest.approx(48.1173)
        assert store.sessions()[0]["session_id"] == store.session_id

        rmc = "$GPRMC,123520,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*60"
        store.ingest(rmc, parse_nmea(rmc))
        merged_fix = store.status()["fix"]

        assert merged_fix["fix_state"] == "valid"
        assert merged_fix["fix_quality"] == 1
        assert merged_fix["satellites_used"] == 8
        assert merged_fix["speed_kmh"] == pytest.approx(41.4848)
        assert merged_fix["course_deg"] == pytest.approx(84.4)
    finally:
        store.close()


def test_event_store_tracks_raw_quality_categories(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    bad_nmea = "$GNGGA,,,,,,0,,,,,,,,*00"
    vendor = "#INSPVAXA,COM1,21071,36.0,FINE,2420,216797.200;INS_ALIGNMENT_COMPLETE*abc123"
    fragment = ",12649.94898257,E,1,19,0.8,12.3,M,0.0,M,,"
    try:
        store.ingest(bad_nmea, parse_nmea(bad_nmea))
        store.ingest(vendor, parse_nmea(vendor))
        store.ingest(fragment, parse_nmea(fragment))

        serial = store.status()["serial"]
        tail = {row["raw_text"]: row for row in store.raw_tail(3)}

        assert serial["quality_counters"]["nmea_checksum_invalid"] == 1
        assert serial["quality_counters"]["vendor_crc_unverified"] == 1
        assert serial["quality_counters"]["framer_fragments"] == 1
        assert serial["parser_errors"] == 1
        assert tail[bad_nmea]["checksum_valid"] == 0
        assert tail[bad_nmea]["checksum_scheme"] == "nmea_xor"
        assert tail[vendor]["checksum_valid"] is None
        assert tail[vendor]["checksum_scheme"] == "vendor_crc_unverified"
        assert tail[fragment]["checksum_valid"] is None
        assert tail[fragment]["checksum_scheme"] is None
        assert tail[fragment]["parser_error"] == "framer_fragment"
    finally:
        store.close()


def test_event_store_tracks_inspvaxa_motion_snapshot(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    line = "#INSPVAXA,COM1,21071,87.0,FINE,2425,282411.180,679737,1,18;INS_ALIGNMENT_COMPLETE,INS_PSRSP,37.47995011227,126.88843255573,9.6687,22.5882,-0.0146,-0.0062,-0.0118,-2.422209129,-0.754568645,126.923850060,1.7034,1.5763,1.9009,0.0423,0.0412,0.0385,0.654674768,0.810940325,2.263000727,201,0*5add87ad"
    try:
        seq = store.ingest(line, parse_nmea(line))
        motion = store.status()["motion"]

        assert seq == 1
        assert motion["source"] == "INSPVAXA"
        assert motion["source_seq"] == 1
        assert motion["valid"] is True
        assert motion["speed_kmh"] == pytest.approx((((-0.0146) ** 2 + (-0.0062) ** 2) ** 0.5) * 3.6)
        assert motion["vertical_speed_mps"] == pytest.approx(-0.0118)
        assert motion["course_deg"] == pytest.approx((math.degrees(math.atan2(-0.0062, -0.0146)) + 360.0) % 360.0)
        assert motion["heading_deg"] == pytest.approx(126.923850060)
        assert motion["undulation_m"] == pytest.approx(22.5882)
        assert motion["ins_status"] == "INS_ALIGNMENT_COMPLETE"
        assert motion["position_type"] == "INS_PSRSP"
    finally:
        store.close()


def test_event_store_suppresses_invalid_inspvaxa_motion_speed(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    line = "#INSPVAXA,COM1,21071,89.0,FINE,2425,282128.760,397317,0,18;INS_ALIGNING,NONE,0.00000000000,0.00000000000,-17.0000,17.0000,0.0000,0.0000,0.0000,0.000000000,0.000000000,0.000000000,0.0000,0.0000,0.0000,0.0000,0.0000,0.0000,0.000000000,0.000000000,0.000000000,1,0*562726ea"
    try:
        seq = store.ingest(line, parse_nmea(line))
        motion = store.status()["motion"]

        assert seq == 1
        assert motion["source"] == "INSPVAXA"
        assert motion["source_seq"] == 1
        assert motion["valid"] is False
        assert motion["speed_kmh"] is None
        assert motion["speed_mps"] is None
        assert motion["course_deg"] is None
        assert motion["ins_status"] == "INS_ALIGNING"
        assert motion["position_type"] == "NONE"
        assert motion["undulation_m"] == pytest.approx(17.0)
        assert motion["vn_mps"] == pytest.approx(0.0)
        assert motion["ve_mps"] == pytest.approx(0.0)
    finally:
        store.close()


def test_event_store_clears_fix_motion_speed_when_inspvaxa_becomes_invalid(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    gga = "$GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*47"
    valid_motion = "#INSPVAXA,COM1,21071,87.0,FINE,2425,282411.180,679737,1,18;INS_ALIGNMENT_COMPLETE,INS_PSRSP,37.47995011227,126.88843255573,9.6687,22.5882,-0.0146,-0.0062,-0.0118,-2.422209129,-0.754568645,126.923850060,1.7034,1.5763,1.9009,0.0423,0.0412,0.0385,0.654674768,0.810940325,2.263000727,201,0*5add87ad"
    invalid_motion = "#INSPVAXA,COM1,21071,89.0,FINE,2425,282128.760,397317,0,18;INS_ALIGNING,NONE,0.00000000000,0.00000000000,-17.0000,17.0000,0.0000,0.0000,0.0000,0.000000000,0.000000000,0.000000000,0.0000,0.0000,0.0000,0.0000,0.0000,0.0000,0.000000000,0.000000000,0.000000000,1,0*562726ea"
    try:
        store.ingest(gga, parse_nmea(gga))
        store.ingest(valid_motion, parse_nmea(valid_motion))
        assert store.status()["fix"]["speed_kmh"] is not None

        store.ingest(invalid_motion, parse_nmea(invalid_motion))
        status = store.status()

        assert status["motion"]["valid"] is False
        assert status["motion"]["speed_kmh"] is None
        assert status["fix"]["speed_kmh"] is None
        assert status["fix"]["course_deg"] is None
    finally:
        store.close()


def test_event_store_migrates_legacy_checksum_schema(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    db_path = policy.paths["db"] / "edge-map.sqlite"
    vendor = "#INSPVAXA,COM1,21071,36.0,FINE,2420,216797.200;INS_ALIGNMENT_COMPLETE*abc123"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE raw_sentences (
                seq INTEGER PRIMARY KEY,
                session_id TEXT NOT NULL,
                receive_time_utc TEXT NOT NULL,
                monotonic_time REAL NOT NULL,
                sentence_type TEXT,
                raw_text TEXT NOT NULL,
                checksum_valid INTEGER NOT NULL,
                parser_error TEXT,
                byte_length INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO raw_sentences (seq, session_id, receive_time_utc, monotonic_time, sentence_type, raw_text, checksum_valid, byte_length) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (1, "legacy", "2026-05-27T00:00:00Z", 0.0, "INSPVAXA", vendor, 0, len(vendor)),
        )
        conn.commit()
    finally:
        conn.close()

    store = EventStore(cfg, policy)
    try:
        columns = {row["name"]: row for row in store.conn.execute("PRAGMA table_info(raw_sentences)").fetchall()}
        row = store.conn.execute("SELECT checksum_valid, checksum_scheme FROM raw_sentences WHERE seq = 1").fetchone()

        assert int(columns["checksum_valid"]["notnull"]) == 0
        assert "checksum_scheme" in columns
        assert row["checksum_valid"] is None
        assert row["checksum_scheme"] == "vendor_crc_unverified"
        store.ingest(vendor, parse_nmea(vendor))
        assert store.raw_tail(1)[0]["checksum_valid"] is None
    finally:
        store.close()


def test_recording_captures_raw_lines_between_start_and_stop(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    line = "$GNGGA,,,,,,0,,,,,,,,*78"
    try:
        started = store.start_recording()
        assert started["active"] is True
        assert started["line_count"] == 0

        store.ingest(line, parse_nmea(line))
        store.ingest(line, parse_nmea(line))
        stopped = store.stop_recording()

        path = stopped["path"]
        assert stopped["active"] is False
        assert stopped["line_count"] == 2
        assert stopped["byte_count"] > 0
        assert path is not None
        assert Path(path).read_text(encoding="ascii") == line + "\n" + line + "\n"
    finally:
        store.close()


def test_batch_ingest_preserves_all_raw_and_recording_lines(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    base_line = "#INSPVAXA,COM1,0,0.0,FINE,0,0.0;INS_SOLUTION_FREE,INS,37.0,126.0,10.0,0,0,0,0,0,0,0.1,0.1,0.1,0.01,0.01,0.01,0.2,0.2,0.2*abcd"
    sentences = [(base_line + ",%03d" % index, parse_nmea(base_line + ",%03d" % index, max_line_length=8192)) for index in range(150)]
    try:
        started = store.start_recording()
        seqs = store.ingest_many(sentences)
        stopped = store.stop_recording()

        assert seqs == list(range(1, 151))
        assert stopped["line_count"] == 150
        assert stopped["byte_count"] > 150 * len(base_line)
        assert started["path"] == stopped["path"]
        assert Path(stopped["path"]).read_text(encoding="ascii").count("\n") == 150
        assert store.raw_path.read_text(encoding="ascii").count("\n") == 150
        row = store.conn.execute("SELECT COUNT(*) AS count FROM raw_sentences WHERE session_id = ?", (store.session_id,)).fetchone()
        assert row["count"] == 150
        assert store.status()["serial"]["message_counters"]["INSPVAXA"] == 150
    finally:
        store.close()


def test_close_finalizes_active_recording(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    line = "$GNGGA,,,,,,0,,,,,,,,*78"
    started = store.start_recording()
    recording_id = started["recording_id"]
    path = Path(started["path"])

    store.ingest(line, parse_nmea(line))
    store.close()

    conn = sqlite3.connect(str(policy.paths["db"] / "edge-map.sqlite"))
    try:
        row = conn.execute("SELECT status, error, line_count FROM recordings WHERE recording_id = ?", (recording_id,)).fetchone()
        assert row == ("error", "application shutdown", 1)
        assert path.read_text(encoding="ascii") == line + "\n"
    finally:
        conn.close()


class FailingRecordingInsertConnection:
    def __init__(self, wrapped):
        self.wrapped = wrapped

    def execute(self, sql, *args, **kwargs):
        if sql.startswith("INSERT INTO recordings"):
            raise sqlite3.OperationalError("database is locked")
        return self.wrapped.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.wrapped, name)


def test_start_recording_rolls_back_file_and_state_when_db_insert_fails(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    store.conn = FailingRecordingInsertConnection(store.conn)
    try:
        with pytest.raises(RuntimeError, match="recording start failed"):
            store.start_recording()

        status = store.recording_status()
        recording_dir = policy.paths["recordings"] / store.session_id
        assert status["active"] is False
        assert status["path"] is None
        assert list(recording_dir.glob("*.nmea")) == []
        assert store.conn.execute("SELECT 1 FROM recordings WHERE session_id = ?", (store.session_id,)).fetchone() is None
    finally:
        store.close()


def test_event_store_sequence_resumes_existing_database(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    first = EventStore(cfg, policy)
    try:
        first.ingest("$GNGGA,,,,,,0,,,,,,,,*78", parse_nmea("$GNGGA,,,,,,0,,,,,,,,*78"))
    finally:
        first.close()

    second = EventStore(cfg, policy)
    try:
        seq = second.ingest("$GNGGA,,,,,,0,,,,,,,,*78", parse_nmea("$GNGGA,,,,,,0,,,,,,,,*78"))

        assert seq == 2
        assert second.raw_tail(1)[0]["seq"] == 2
    finally:
        second.close()


def test_track_overview_samples_full_track_with_first_and_last_points(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    lines = [
        "$GPGGA,123519,4807.000,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*00",
        "$GPGGA,123520,4807.010,N,01131.010,E,1,08,0.9,545.4,M,46.9,M,,*00",
        "$GPGGA,123521,4807.020,N,01131.020,E,1,08,0.9,545.4,M,46.9,M,,*00",
        "$GPGGA,123522,4807.030,N,01131.030,E,1,08,0.9,545.4,M,46.9,M,,*00",
        "$GPGGA,123523,4807.040,N,01131.040,E,1,08,0.9,545.4,M,46.9,M,,*00",
        "$GPGGA,123524,4807.050,N,01131.050,E,1,08,0.9,545.4,M,46.9,M,,*00",
    ]
    try:
        for line in lines:
            store.ingest(line, parse_nmea(line))

        overview = store.track_overview(limit=3)

        assert len(overview) == 3
        assert overview[0]["seq"] == 1
        assert overview[-1]["seq"] == 6
        assert overview[0]["latitude"] == pytest.approx(48.1166666667)
        assert overview[-1]["longitude"] == pytest.approx(11.5175)
    finally:
        store.close()


def test_track_tail_returns_recent_points_in_ascending_order(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    lines = [
        "$GPGGA,123519,4807.000,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*00",
        "$GPGGA,123520,4807.010,N,01131.010,E,1,08,0.9,545.4,M,46.9,M,,*00",
        "$GPGGA,123521,4807.020,N,01131.020,E,1,08,0.9,545.4,M,46.9,M,,*00",
        "$GPGGA,123522,4807.030,N,01131.030,E,1,08,0.9,545.4,M,46.9,M,,*00",
    ]
    try:
        for line in lines:
            store.ingest(line, parse_nmea(line))

        tail = store.track_tail(limit=2)

        assert [row["seq"] for row in tail] == [3, 4]
        assert tail[0]["latitude"] < tail[1]["latitude"]
    finally:
        store.close()


def test_retention_removes_old_sessions_and_files(tmp_path):
    cfg = make_config(tmp_path)
    cfg.storage.retention_days = 1
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    old_sid = "old_session"
    old_dir = policy.paths["sessions"] / old_sid
    old_dir.mkdir(parents=True)
    (old_dir / "raw.nmea").write_text("$GNGGA,,,,,,0,,,,,,,,*78\r\n", encoding="ascii")
    old_recording_dir = policy.paths["recordings"] / old_sid
    old_recording_dir.mkdir(parents=True)
    old_recording_path = old_recording_dir / "old.nmea"
    old_recording_path.write_text("$GNGGA,,,,,,0,,,,,,,,*78\r\n", encoding="ascii")
    old_started = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    try:
        store.conn.execute(
            "INSERT INTO sessions (session_id, started_at, port, baud_rate, app_version, config_path, session_dir) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (old_sid, old_started, "COM14", 115200, "0.1.0", "", str(old_dir)),
        )
        store.conn.execute(
            "INSERT INTO raw_sentences (seq, session_id, receive_time_utc, monotonic_time, sentence_type, raw_text, checksum_valid, byte_length) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (999999, old_sid, old_started, 0.0, "GGA", "$GNGGA,,,,,,0,,,,,,,,*78", 1, 28),
        )
        store.conn.execute(
            "INSERT INTO recordings (recording_id, session_id, started_at, ended_at, path, line_count, byte_count, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("old_recording", old_sid, old_started, old_started, str(old_recording_path), 1, 28, "stopped"),
        )
        store.conn.commit()

        assert store.enforce_retention() == 1
        assert not old_dir.exists()
        assert not old_recording_dir.exists()
        assert not store.conn.execute("SELECT 1 FROM sessions WHERE session_id = ?", (old_sid,)).fetchone()
        assert not store.conn.execute("SELECT 1 FROM raw_sentences WHERE session_id = ?", (old_sid,)).fetchone()
        assert not store.conn.execute("SELECT 1 FROM recordings WHERE session_id = ?", (old_sid,)).fetchone()
    finally:
        store.close()


def test_csv_export_neutralizes_formula_cells(tmp_path):
    cfg = make_config(tmp_path)
    configure_process_environment(cfg.root)
    policy = StoragePolicy(cfg)
    policy.ensure()
    store = EventStore(cfg, policy)
    output = policy.paths["exports"] / "positions.csv"
    try:
        store.conn.execute(
            "INSERT INTO positions (seq, session_id, receive_time_utc, latitude, longitude, altitude_m, speed_kmh, course_deg, fix_quality, hdop) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, store.session_id, "=cmd", 48.0, 11.0, None, None, None, 1, 0.9),
        )
        store.conn.commit()

        store.export_csv(store.session_id, output)

        assert "'=cmd" in output.read_text(encoding="utf-8")
    finally:
        store.close()
