import argparse
import asyncio
import csv
import json
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .config import AppConfig, configure_process_environment, load_config
from .export_service import ExportService
from .nmea import parse_nmea
from .serial_worker import SerialSupervisor
from .storage import EventStore, StoragePolicy, safe_session_id


def _is_local_or_lan_host(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "0.0.0.0") or host.startswith("192.168.0.")


def _is_allowed_browser_origin(origin: Optional[str], port: int) -> bool:
    if not origin:
        return True
    parsed = urlparse(origin)
    host = parsed.hostname or ""
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.port is not None and parsed.port != port:
        return False
    return _is_local_or_lan_host(host)


def _analysis_root(policy: StoragePolicy) -> Path:
    return (policy.root / "data" / "analysis").resolve()


def _analysis_dir(policy: StoragePolicy, session_id: str) -> Path:
    root = _analysis_root(policy)
    path = (root / session_id).resolve()
    if not str(path).startswith(str(root)):
        raise ValueError("analysis path outside allowlist")
    return path


def _coerce_csv_value(value: str) -> Any:
    if value == "":
        return None
    try:
        number = float(value)
    except ValueError:
        return value
    if number.is_integer() and "." not in value and "e" not in value.lower():
        return int(number)
    return number


def _read_csv_rows(path: Path) -> List[Dict[str, Any]]:
    with path.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        return [{key: _coerce_csv_value(value or "") for key, value in row.items()} for row in reader]


def _sample_rows(rows: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    if len(rows) <= limit:
        return rows
    if limit <= 1:
        return rows[:1]
    step = (len(rows) - 1) / float(limit - 1)
    sampled: List[Dict[str, Any]] = []
    last_index = -1
    for index in range(limit):
        row_index = round(index * step)
        if row_index != last_index:
            sampled.append(rows[row_index])
            last_index = row_index
    if sampled and sampled[-1].get("seq") != rows[-1].get("seq"):
        sampled[-1] = rows[-1]
    return sampled


def _row_in_bounds(row: Dict[str, Any], bounds: Optional[Dict[str, float]]) -> bool:
    if bounds is None:
        return True
    lat = row.get("latitude")
    lon = row.get("longitude")
    if lat is None or lon is None:
        return False
    return bounds["min_lat"] <= float(lat) <= bounds["max_lat"] and bounds["min_lon"] <= float(lon) <= bounds["max_lon"]


def _filter_bounds(rows: List[Dict[str, Any]], bounds: Optional[Dict[str, float]]) -> List[Dict[str, Any]]:
    if bounds is None:
        return rows
    return [row for row in rows if _row_in_bounds(row, bounds)]


def _position_lookup(db_path: Path, session_id: str, seqs: List[int]) -> Dict[int, Dict[str, Any]]:
    if not seqs:
        return {}
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        result: Dict[int, Dict[str, Any]] = {}
        for start in range(0, len(seqs), 400):
            chunk = seqs[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            query = f"SELECT seq, receive_time_utc, latitude, longitude FROM positions WHERE session_id = ? AND seq IN ({placeholders})"
            rows = conn.execute(query, [session_id, *chunk]).fetchall()
            result.update({int(row["seq"]): dict(row) for row in rows})
        return result
    finally:
        conn.close()


def _read_track_payload(db_path: Path, session_id: str, limit: int, bounds: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        params: List[Any] = [session_id]
        where = "session_id = ?"
        if bounds is not None:
            where += " AND latitude BETWEEN ? AND ? AND longitude BETWEEN ? AND ?"
            params.extend([bounds["min_lat"], bounds["max_lat"], bounds["min_lon"], bounds["max_lon"]])
        rows = [dict(row) for row in conn.execute(f"SELECT * FROM positions WHERE {where} ORDER BY seq ASC", params).fetchall()]
    finally:
        conn.close()
    track_rows = _sample_rows(rows, limit)
    return {
        "schema": "edge-map.v1",
        "session_id": session_id,
        "view": {"bounds": bounds, "track_limit": limit, "track_count": len(track_rows), "available_track_count": len(rows)},
        "track": track_rows,
    }


def _analysis_bounds(
    min_lat: Optional[float],
    max_lat: Optional[float],
    min_lon: Optional[float],
    max_lon: Optional[float],
) -> Optional[Dict[str, float]]:
    values = (min_lat, max_lat, min_lon, max_lon)
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise ValueError("analysis bounds require min_lat, max_lat, min_lon, and max_lon")
    if min_lat > max_lat or min_lon > max_lon:
        raise ValueError("analysis bounds are inverted")
    if not (-90 <= min_lat <= 90 and -90 <= max_lat <= 90 and -180 <= min_lon <= 180 and -180 <= max_lon <= 180):
        raise ValueError("analysis bounds outside latitude/longitude range")
    return {"min_lat": min_lat, "max_lat": max_lat, "min_lon": min_lon, "max_lon": max_lon}


def _read_analysis_payload(
    policy: StoragePolicy,
    db_path: Path,
    session_id: str,
    track_limit: int,
    anomaly_limit: int,
    bounds: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    analysis_dir = _analysis_dir(policy, session_id)
    summary_path = analysis_dir / "analysis_summary.json"
    if not summary_path.exists():
        raise FileNotFoundError(str(summary_path))

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    clean_track_rows = _filter_bounds(_read_csv_rows(analysis_dir / "clean_track.csv"), bounds)
    track_rows = _sample_rows(clean_track_rows, track_limit)
    anomaly_rows = _read_csv_rows(analysis_dir / "anomalies.csv")

    position_segments = [row for row in anomaly_rows if row.get("type") == "position_segment"]
    position_segments.sort(key=lambda row: abs(float(row.get("speed_kmh") or 0)), reverse=True)

    seqs = sorted({int(row["to_seq"]) for row in position_segments if row.get("to_seq") is not None})
    positions_by_seq = _position_lookup(db_path, session_id, seqs)
    for row in position_segments:
        seq = row.get("to_seq")
        if seq is not None and int(seq) in positions_by_seq:
            row.update(positions_by_seq[int(seq)])
    position_segments = _filter_bounds(position_segments, bounds)[:anomaly_limit]

    return {
        "schema": "edge-map.v1",
        "session_id": session_id,
        "view": {"bounds": bounds, "track_limit": track_limit, "track_count": len(track_rows), "available_track_count": len(clean_track_rows)},
        "summary": summary,
        "clean_track": track_rows,
        "anomalies": {
            "position_segments": position_segments,
            "collection_events": [row for row in anomaly_rows if row.get("type") == "collection_event"][:anomaly_limit],
            "parser_examples": [row for row in anomaly_rows if row.get("type") == "parser_error_example"][:50],
        },
    }


def create_app(config: Optional[AppConfig] = None) -> FastAPI:
    config = config or load_config()
    configure_process_environment(config.root)
    policy = StoragePolicy(config)
    policy.ensure()
    store = EventStore(config, policy)
    supervisor = SerialSupervisor(config, store)
    token = secrets.token_urlsafe(24)

    app = FastAPI(title="HI-EDGE Map", version="0.1.0")
    app.state.config = config
    app.state.policy = policy
    app.state.store = store
    app.state.supervisor = supervisor
    app.state.token = token
    static_dir = Path(__file__).parent / "static"

    allowed_origins = [
        "http://127.0.0.1:%s" % config.server.port,
        "http://localhost:%s" % config.server.port,
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|192\.168\.0\.[0-9]{1,3})(:[0-9]+)?$",
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.on_event("startup")
    def _startup() -> None:
        store.record_storage_sample()
        supervisor.start()

    @app.on_event("shutdown")
    def _shutdown() -> None:
        supervisor.stop()
        store.close()

    def require_token(token_query: Optional[str] = Query(None, alias="token")) -> None:
        if token_query != app.state.token:
            raise HTTPException(status_code=401, detail={"code": "EDGE-SECURITY-TOKEN", "message": "Invalid or missing token"})

    def invalid_session_response(exc: ValueError) -> HTTPException:
        return HTTPException(status_code=400, detail={"code": "EDGE-INVALID-SESSION", "message": str(exc)})

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(str(static_dir / "index.html"))

    @app.get("/api/status")
    def status() -> dict:
        payload = app.state.store.status()
        payload["serial"]["collection"] = app.state.supervisor.metrics()
        payload["server"] = {"host": config.server.host, "port": config.server.port, "token_required_for": ["export", "recording", "websocket"]}
        payload["config"] = {
            "path": str(config.config_path or ""),
            "overlays": [str(path) for path in config.config_overlays],
            "serial_source": config.serial.source,
            "network_endpoint": "%s:%s" % (config.serial.network_host, config.serial.network_port),
            "max_line_length": config.serial.max_line_length,
            "network_read_size": config.serial.network_read_size,
            "queue_max_size": config.serial.queue_max_size,
            "ingest_batch_size": config.serial.ingest_batch_size,
            "ingest_batch_max_wait_ms": config.serial.ingest_batch_max_wait_ms,
        }
        return payload

    @app.get("/api/latest")
    def latest() -> dict:
        return {"schema": "edge-map.v1", "status": app.state.store.status(), "latest_position": app.state.store.latest_position()}

    @app.get("/api/track")
    def track(
        session_id: Optional[str] = None,
        since_seq: int = 0,
        limit: int = 1000,
        overview: bool = False,
        tail: bool = False,
        min_lat: Optional[float] = None,
        max_lat: Optional[float] = None,
        min_lon: Optional[float] = None,
        max_lon: Optional[float] = None,
    ) -> dict:
        try:
            bounds = _analysis_bounds(min_lat, max_lat, min_lon, max_lon)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "EDGE-TRACK-BOUNDS", "message": str(exc)})
        try:
            sid = safe_session_id(session_id or app.state.store.session_id)
            if overview and bounds is not None:
                return _read_track_payload(app.state.store.db_path, sid, max(2, min(limit, 50000)), bounds)
            if overview:
                rows = app.state.store.track_overview(session_id, limit)
            elif tail:
                rows = app.state.store.track_tail(session_id, limit)
            else:
                rows = app.state.store.track(session_id, since_seq, limit)
        except ValueError as exc:
            raise invalid_session_response(exc)
        return {"schema": "edge-map.v1", "session_id": session_id or app.state.store.session_id, "track": rows}

    @app.get("/api/sessions")
    def sessions() -> dict:
        return {"schema": "edge-map.v1", "sessions": app.state.store.sessions()}

    @app.get("/api/recordings")
    def recordings(session_id: Optional[str] = None, limit: int = 100) -> dict:
        try:
            rows = app.state.store.recordings(session_id=session_id, limit=limit)
        except ValueError as exc:
            raise invalid_session_response(exc)
        return {"schema": "edge-map.v1", "recordings": rows}

    @app.get("/api/analysis/{session_id}")
    def analysis(
        session_id: str,
        track_limit: int = 2000,
        anomaly_limit: int = 250,
        min_lat: Optional[float] = None,
        max_lat: Optional[float] = None,
        min_lon: Optional[float] = None,
        max_lon: Optional[float] = None,
    ) -> dict:
        try:
            sid = safe_session_id(session_id)
        except ValueError as exc:
            raise invalid_session_response(exc)
        try:
            bounds = _analysis_bounds(min_lat, max_lat, min_lon, max_lon)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "EDGE-ANALYSIS-BOUNDS", "message": str(exc)})
        track_limit = max(2, min(track_limit, 50000))
        anomaly_limit = max(1, min(anomaly_limit, 500))
        try:
            return _read_analysis_payload(app.state.policy, app.state.store.db_path, sid, track_limit, anomaly_limit, bounds)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail={"code": "EDGE-ANALYSIS-NOT-FOUND", "message": "Analysis output not found for session"})
        except (OSError, json.JSONDecodeError, csv.Error, sqlite3.Error) as exc:
            raise HTTPException(status_code=500, detail={"code": "EDGE-ANALYSIS-READ", "message": str(exc)})

    @app.get("/api/raw-tail")
    def raw_tail(limit: int = 50) -> dict:
        return {"schema": "edge-map.v1", "tail": app.state.store.raw_tail(limit)}

    @app.post("/api/recording/start")
    def start_recording(_: None = Depends(require_token)) -> dict:
        try:
            recording = app.state.store.start_recording()
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail={"code": "EDGE-RECORDING-FAILED", "message": str(exc)})
        return {"schema": "edge-map.v1", "recording": recording}

    @app.post("/api/recording/stop")
    def stop_recording(_: None = Depends(require_token)) -> dict:
        return {"schema": "edge-map.v1", "recording": app.state.store.stop_recording()}

    @app.post("/api/export")
    def export(kind: str = "support", session_id: Optional[str] = None, _: None = Depends(require_token)) -> dict:
        try:
            sid = safe_session_id(session_id or app.state.store.session_id)
        except ValueError as exc:
            raise invalid_session_response(exc)
        try:
            path = ExportService(app.state.store).export(kind, sid)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "EDGE-EXPORT-FAILED", "message": str(exc)})
        if not str(path.resolve()).startswith(str(app.state.policy.paths["exports"].resolve())):
            raise HTTPException(status_code=400, detail={"code": "EDGE-EXPORT-PATH", "message": "Export path outside allowlist"})
        return {"schema": "edge-map.v1", "kind": kind, "session_id": sid, "path": str(path)}

    @app.post("/api/debug/ingest")
    def debug_ingest(line: str, _: None = Depends(require_token)) -> dict:
        if not config.server.allow_debug_ingest:
            raise HTTPException(status_code=404, detail="debug ingest disabled")
        parsed = parse_nmea(line, config.serial.max_line_length)
        seq = app.state.store.ingest(line, parsed)
        return {"schema": "edge-map.v1", "seq": seq, "parsed": parsed}

    @app.websocket("/ws/live")
    async def live_ws(websocket: WebSocket, token: Optional[str] = None):
        origin = websocket.headers.get("origin")
        if not _is_allowed_browser_origin(origin, config.server.port):
            await websocket.close(code=1008)
            return
        if token != app.state.token:
            await websocket.close(code=1008)
            return
        await websocket.accept()
        last_motion_seq = -1
        last_state_sent_at = 0.0
        try:
            while True:
                motion = app.state.store.motion_status()
                motion_seq = motion.get("source_seq") or 0
                if motion_seq != last_motion_seq:
                    await websocket.send_json({"schema": "edge-map.v1", "type": "motion", "seq": motion_seq, "payload": motion})
                    last_motion_seq = motion_seq
                now = time.monotonic()
                if now - last_state_sent_at >= 1.0:
                    status_payload = app.state.store.status()
                    latest = status_payload.get("latest_position")
                    state_seq = latest["seq"] if latest else 0
                    await websocket.send_json({"schema": "edge-map.v1", "type": "state", "seq": state_seq, "payload": status_payload})
                    last_state_sent_at = now
                await asyncio.sleep(0.05)
        except WebSocketDisconnect:
            return
        except Exception:
            return

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="HI-EDGE local diagnostic map")
    parser.add_argument("--config", default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()
    config = load_config(args.config)
    if args.host:
        config.server.host = args.host
    if args.port:
        config.server.port = args.port
    if not _is_local_or_lan_host(config.server.host):
        raise SystemExit("Refusing to bind non-local host without explicit code change: %s" % config.server.host)
    app = create_app(config)
    print("HI-EDGE Map starting", flush=True)
    print("Root: %s" % config.root, flush=True)
    print("URL: http://%s:%s/?token=%s" % (config.server.host, config.server.port, app.state.token), flush=True)
    print("Storage: %s" % app.state.policy.status(), flush=True)
    uvicorn.run(app, host=config.server.host, port=config.server.port, log_level="info")


if __name__ == "__main__":
    main()
