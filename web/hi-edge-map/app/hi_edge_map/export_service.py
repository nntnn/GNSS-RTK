import json
import zipfile
from pathlib import Path
from typing import Optional

from .csv_safety import neutralize_csv_cell
from .storage import EventStore, safe_session_id, utc_now


class ExportService:
    def __init__(self, store: EventStore):
        self.store = store
        self.export_root = store.policy.paths["exports"]

    def export(self, kind: str, session_id: Optional[str] = None) -> Path:
        sid = safe_session_id(session_id or self.store.session_id)
        stamp = utc_now().replace(":", "").replace("-", "").replace(".", "_").replace("Z", "")
        if kind == "csv":
            return self.store.export_csv(sid, self.export_root / ("%s_%s.csv" % (sid, stamp)))
        if kind == "geojson":
            return self.store.export_geojson(sid, self.export_root / ("%s_%s.geojson" % (sid, stamp)))
        if kind == "support":
            return self.support_bundle(sid, self.export_root / ("%s_%s_support.zip" % (sid, stamp)))
        if kind == "raw":
            return self.raw_copy(sid, self.export_root / ("%s_%s_raw.nmea" % (sid, stamp)))
        raise ValueError("unsupported export kind: %s" % kind)

    def raw_copy(self, session_id: str, output_path: Path) -> Path:
        session_dir = self.store.policy.paths["sessions"] / safe_session_id(session_id)
        raw_path = session_dir / "raw.nmea"
        if not raw_path.exists():
            output_path.write_text("", encoding="utf-8")
            return output_path
        output_path.write_bytes(raw_path.read_bytes())
        return output_path

    def support_bundle(self, session_id: str, output_path: Path) -> Path:
        sid = safe_session_id(session_id)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema": "edge-map.support.v1",
            "created_at": utc_now(),
            "session_id": sid,
            "app_version": "0.1.0",
            "storage": self.store.policy.status(),
            "status": self.store.status(),
            "message_counters": self.store.message_counters,
            "parser_errors": self.store.parser_errors,
            "quality_counters": self.store.quality_counters,
        }
        with zipfile.ZipFile(str(output_path), "w", zipfile.ZIP_DEFLATED) as bundle:
            bundle.writestr("manifest.json", json.dumps(manifest, indent=2))
            bundle.writestr("raw-tail.json", json.dumps(self.store.raw_tail(100), indent=2))
            session_dir = self.store.policy.paths["sessions"] / sid
            raw_path = session_dir / "raw.nmea"
            if raw_path.exists():
                data = raw_path.read_bytes()[-256 * 1024 :]
                bundle.writestr("recent-raw.nmea", data)
        return output_path
