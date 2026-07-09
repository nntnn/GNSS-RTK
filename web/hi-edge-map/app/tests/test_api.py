import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hi_edge_map.app import create_app
from hi_edge_map.config import AppConfig, MapConfig, ReplayConfig, SerialConfig, ServerConfig, StorageConfig


def make_config(tmp_path):
    return AppConfig(
        root=tmp_path,
        serial=SerialConfig(source="none"),
        storage=StorageConfig(warning_free_mb=1, raw_pause_free_mb=1, write_pause_free_mb=1),
        server=ServerConfig(port=8765, allow_debug_ingest=True),
        map=MapConfig(),
        replay=ReplayConfig(),
    )


def test_status_debug_ingest_and_support_export(tmp_path):
    app = create_app(make_config(tmp_path))

    with TestClient(app) as client:
        token = app.state.token
        status = client.get("/api/status").json()
        assert status["schema"] == "edge-map.v1"
        assert status["serial"]["state"] == "disabled"
        assert status["serial"]["source"] == "none"
        assert status["config"]["serial_source"] == "none"
        assert "recording" in status["server"]["token_required_for"]

        unauthorized = client.post("/api/export?kind=support")
        assert unauthorized.status_code == 401

        line = "$GNGGA,,,,,,0,,,,,,,,*78"
        ingest = client.post("/api/debug/ingest", params={"token": token, "line": line})
        assert ingest.status_code == 200
        assert ingest.json()["parsed"]["fix_state"] == "no_fix"

        latest = client.get("/api/latest").json()
        assert latest["status"]["fix"]["fix_state"] == "no_fix"

        bad_checksum = "$GNGGA,,,,,,0,,,,,,,,*00"
        vendor = "#INSPVAXA,COM1,21071,36.0,FINE,2420,216797.200;INS_ALIGNMENT_COMPLETE*abc123"
        fragment = ",12649.94898257,E,1,19,0.8,12.3,M,0.0,M,,"
        for raw_line in (bad_checksum, vendor, fragment):
            response = client.post("/api/debug/ingest", params={"token": token, "line": raw_line})
            assert response.status_code == 200

        quality_status = client.get("/api/status").json()["serial"]
        raw_tail = {row["raw_text"]: row for row in client.get("/api/raw-tail", params={"limit": 4}).json()["tail"]}

        assert quality_status["quality_counters"]["nmea_checksum_invalid"] == 1
        assert quality_status["quality_counters"]["vendor_crc_unverified"] == 1
        assert quality_status["quality_counters"]["framer_fragments"] == 1
        assert quality_status["parser_errors"] == 1
        assert raw_tail[bad_checksum]["checksum_valid"] == 0
        assert raw_tail[bad_checksum]["checksum_scheme"] == "nmea_xor"
        assert raw_tail[vendor]["checksum_valid"] is None
        assert raw_tail[vendor]["checksum_scheme"] == "vendor_crc_unverified"
        assert raw_tail[fragment]["checksum_valid"] is None
        assert raw_tail[fragment]["parser_error"] == "framer_fragment"

        export = client.post("/api/export", params={"kind": "support", "token": token})
        assert export.status_code == 200
        path = Path(export.json()["path"])
        assert path.exists()
        assert path.suffix == ".zip"

        bad_track = client.get("/api/track", params={"session_id": "../bad"})
        assert bad_track.status_code == 400
        assert bad_track.json()["detail"]["code"] == "EDGE-INVALID-SESSION"

        bad_export = client.post("/api/export", params={"kind": "support", "token": token, "session_id": "../bad"})
        assert bad_export.status_code == 400
        assert bad_export.json()["detail"]["code"] == "EDGE-INVALID-SESSION"

        unauthorized_recording = client.post("/api/recording/start")
        assert unauthorized_recording.status_code == 401
        unauthorized_recording_stop = client.post("/api/recording/stop")
        assert unauthorized_recording_stop.status_code == 401

        recording_start = client.post("/api/recording/start", params={"token": token})
        assert recording_start.status_code == 200
        assert recording_start.json()["recording"]["active"] is True

        second_line = "$GNGGA,,,,,,0,,,,,,,,*78"
        client.post("/api/debug/ingest", params={"token": token, "line": second_line})
        recording_stop = client.post("/api/recording/stop", params={"token": token})
        assert recording_stop.status_code == 200
        recording = recording_stop.json()["recording"]
        assert recording["active"] is False
        assert recording["line_count"] == 1
        assert Path(recording["path"]).read_text(encoding="ascii") == second_line + "\n"

        status_after_stop = client.get("/api/status").json()["recording"]
        assert status_after_stop["active"] is False
        assert status_after_stop["path"] == recording["path"]
        assert status_after_stop["line_count"] == 1

        second_stop = client.post("/api/recording/stop", params={"token": token})
        assert second_stop.status_code == 200
        assert second_stop.json()["recording"]["path"] == recording["path"]

        sessions = client.get("/api/sessions").json()["sessions"]
        current_session = next(item for item in sessions if item["session_id"] == app.state.store.session_id)
        assert current_session["recording_count"] == 1
        assert current_session["recording_line_count"] == 1

        recordings = client.get("/api/recordings").json()["recordings"]
        assert recordings[0]["recording_id"] == recording["recording_id"]
        assert recordings[0]["session_id"] == app.state.store.session_id
        assert recordings[0]["status"] == "stopped"

        scoped_recordings = client.get("/api/recordings", params={"session_id": app.state.store.session_id}).json()["recordings"]
        assert len(scoped_recordings) == 1

        bad_recordings = client.get("/api/recordings", params={"session_id": "../bad"})
        assert bad_recordings.status_code == 400
        assert bad_recordings.json()["detail"]["code"] == "EDGE-INVALID-SESSION"


def test_recording_start_reports_storage_mode_failure(tmp_path, monkeypatch):
    app = create_app(make_config(tmp_path))

    with TestClient(app) as client:
        monkeypatch.setattr(app.state.store.policy, "mode", lambda: "write_paused")
        response = client.post("/api/recording/start", params={"token": app.state.token})

        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "EDGE-RECORDING-FAILED"
        assert app.state.store.recording_status()["active"] is False


def test_status_and_websocket_expose_motion_snapshot(tmp_path):
    app = create_app(make_config(tmp_path))
    line = "#INSPVAXA,COM1,21071,87.0,FINE,2425,282411.180,679737,1,18;INS_ALIGNMENT_COMPLETE,INS_PSRSP,37.47995011227,126.88843255573,9.6687,22.5882,-0.0146,-0.0062,-0.0118,-2.422209129,-0.754568645,126.923850060,1.7034,1.5763,1.9009,0.0423,0.0412,0.0385,0.654674768,0.810940325,2.263000727,201,0*5add87ad"

    with TestClient(app) as client:
        token = app.state.token
        response = client.post("/api/debug/ingest", params={"token": token, "line": line})
        assert response.status_code == 200

        status = client.get("/api/status").json()
        assert status["motion"]["source"] == "INSPVAXA"
        assert status["motion"]["speed_kmh"] == pytest.approx((((-0.0146) ** 2 + (-0.0062) ** 2) ** 0.5) * 3.6)
        assert status["motion"]["undulation_m"] == pytest.approx(22.5882)

        with client.websocket_connect(f"/ws/live?token={token}") as websocket:
            messages = [websocket.receive_json(), websocket.receive_json()]

        motion_messages = [message for message in messages if message["type"] == "motion"]
        assert motion_messages
        assert motion_messages[0]["payload"]["ins_status"] == "INS_ALIGNMENT_COMPLETE"
        assert motion_messages[0]["payload"]["speed_kmh"] == pytest.approx((((-0.0146) ** 2 + (-0.0062) ** 2) ** 0.5) * 3.6)


def test_track_overview_endpoint_samples_session_track(tmp_path):
    app = create_app(make_config(tmp_path))

    with TestClient(app) as client:
        token = app.state.token
        lines = [
            "$GPGGA,123519,4807.000,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,*00",
            "$GPGGA,123520,4807.010,N,01131.010,E,1,08,0.9,545.4,M,46.9,M,,*00",
            "$GPGGA,123521,4807.020,N,01131.020,E,1,08,0.9,545.4,M,46.9,M,,*00",
            "$GPGGA,123522,4807.030,N,01131.030,E,1,08,0.9,545.4,M,46.9,M,,*00",
        ]
        for line in lines:
            response = client.post("/api/debug/ingest", params={"token": token, "line": line})
            assert response.status_code == 200

        track = client.get("/api/track", params={"overview": "true", "limit": 2}).json()["track"]

        assert len(track) == 2
        assert track[0]["seq"] == 1
        assert track[-1]["seq"] == 4

        bounded = client.get(
            "/api/track",
            params={
                "overview": "true",
                "limit": 50,
                "min_lat": 48.1168,
                "max_lat": 48.1171,
                "min_lon": 11.5168,
                "max_lon": 11.5171,
            },
        ).json()
        assert [row["seq"] for row in bounded["track"]] == [2, 3]
        assert bounded["view"]["track_count"] == 2
        assert bounded["view"]["available_track_count"] == 2

        bad_bounds = client.get("/api/track", params={"overview": "true", "min_lat": 48.1})
        assert bad_bounds.status_code == 400
        assert bad_bounds.json()["detail"]["code"] == "EDGE-TRACK-BOUNDS"

        tail = client.get("/api/track", params={"tail": "true", "limit": 2}).json()["track"]
        assert [row["seq"] for row in tail] == [3, 4]


def test_analysis_endpoint_serves_summary_track_and_anomaly_coords(tmp_path):
    app = create_app(make_config(tmp_path))

    with TestClient(app) as client:
        sid = "20260526_222036_508444"
        analysis_dir = tmp_path / "data" / "analysis" / sid
        analysis_dir.mkdir(parents=True)
        (analysis_dir / "analysis_summary.json").write_text(json.dumps({"session_id": sid, "track": {"clean_distance_km": 1.2}}), encoding="utf-8")
        (analysis_dir / "clean_track.csv").write_text(
            "seq,receive_time_utc,latitude,longitude,altitude_m,fix_quality,hdop,dt_s,distance_m,derived_speed_kmh,quality_flag\n"
            "100,2026-05-26T13:00:00Z,37.1,126.1,10,1,0.7,,,,first_point\n"
            "200,2026-05-26T13:00:01Z,37.2,126.2,11,1,0.7,1,10,36,clean\n"
            "300,2026-05-26T13:00:02Z,37.3,126.3,12,1,0.8,1,20,72,clean\n",
            encoding="utf-8",
        )
        (analysis_dir / "anomalies.csv").write_text(
            "type,time_utc,from_seq,to_seq,seq,reason,dt_s,distance_m,speed_kmh,hdop,fix_quality,detail,raw_text\n"
            "position_segment,2026-05-26T13:00:01Z,100,200,,speed_outlier,1,100,360,0.7,1,,\n"
            "collection_event,2026-05-26T13:00:02Z,,,,ingest_queue_full,,,,,,dropped,\n",
            encoding="utf-8",
        )
        app.state.store.conn.execute(
            "INSERT INTO positions (seq, session_id, receive_time_utc, latitude, longitude, altitude_m, speed_kmh, course_deg, fix_quality, hdop) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (200, sid, "2026-05-26T13:00:01Z", 37.2, 126.2, 11, None, None, 1, 0.7),
        )
        app.state.store.conn.commit()

        payload = client.get(f"/api/analysis/{sid}", params={"track_limit": 2, "anomaly_limit": 1}).json()

        assert payload["schema"] == "edge-map.v1"
        assert payload["summary"]["track"]["clean_distance_km"] == 1.2
        assert [row["seq"] for row in payload["clean_track"]] == [100, 300]
        assert payload["anomalies"]["position_segments"][0]["latitude"] == 37.2
        assert len(payload["anomalies"]["collection_events"]) == 1

        bounded = client.get(
            f"/api/analysis/{sid}",
            params={"track_limit": 50, "min_lat": 37.15, "max_lat": 37.25, "min_lon": 126.15, "max_lon": 126.25},
        ).json()
        assert [row["seq"] for row in bounded["clean_track"]] == [200]
        assert bounded["view"]["available_track_count"] == 1

        bad_bounds = client.get(f"/api/analysis/{sid}", params={"min_lat": 37.15})
        assert bad_bounds.status_code == 400
        assert bad_bounds.json()["detail"]["code"] == "EDGE-ANALYSIS-BOUNDS"

        missing = client.get("/api/analysis/20260526_missing")
        assert missing.status_code == 404
        assert missing.json()["detail"]["code"] == "EDGE-ANALYSIS-NOT-FOUND"


def test_websocket_rejects_missing_token_and_accepts_valid_token(tmp_path):
    app = create_app(make_config(tmp_path))

    with TestClient(app) as client:
        token = app.state.token
        with client.websocket_connect(f"/ws/live?token={token}") as websocket:
            messages = [websocket.receive_json(), websocket.receive_json()]
            assert all(message["schema"] == "edge-map.v1" for message in messages)
            assert any(message["type"] == "state" for message in messages)
