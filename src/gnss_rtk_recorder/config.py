from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class EdgeConfig:
    host: str = "169.254.32.88"
    port: int = 12345
    connect_timeout_seconds: float = 5.0
    read_size: int = 16384
    stale_after_seconds: float = 3.0
    reconnect_initial_seconds: float = 0.5
    reconnect_max_seconds: float = 10.0
    max_line_length: int = 8192
    ingest_batch_size: int = 100
    ingest_batch_max_wait_ms: int = 100


@dataclass(frozen=True)
class StorageConfig:
    root: Path = Path("data")
    retention_days: int = 30
    warning_free_mb: int = 5120
    raw_pause_free_mb: int = 2048
    write_pause_free_mb: int = 512


@dataclass(frozen=True)
class RuntimeConfig:
    status_interval_seconds: float = 10.0


@dataclass(frozen=True)
class AppConfig:
    edge: EdgeConfig
    storage: StorageConfig
    runtime: RuntimeConfig
    config_path: Optional[Path] = None


def default_config_path() -> Path:
    return Path(os.environ.get("GNSS_EDGE_CONFIG", "config/edge-recorder.toml"))


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _env_float(name: str, current: float) -> float:
    value = os.environ.get(name)
    return current if value is None else float(value)


def _env_int(name: str, current: int) -> int:
    value = os.environ.get(name)
    return current if value is None else int(value)


def _env_str(name: str, current: str) -> str:
    value = os.environ.get(name)
    return current if value is None else value


def load_config(path: Optional[str | Path] = None) -> AppConfig:
    config_path = Path(path) if path is not None else default_config_path()
    raw: Mapping[str, Any] = {}
    if config_path.exists():
        with config_path.open("rb") as handle:
            raw = tomllib.load(handle)

    edge_raw = _as_mapping(raw.get("edge"))
    storage_raw = _as_mapping(raw.get("storage"))
    runtime_raw = _as_mapping(raw.get("runtime"))

    edge = EdgeConfig(
        host=_env_str("GNSS_EDGE_HOST", str(edge_raw.get("host", EdgeConfig.host))),
        port=_env_int("GNSS_EDGE_PORT", int(edge_raw.get("port", EdgeConfig.port))),
        connect_timeout_seconds=float(edge_raw.get("connect_timeout_seconds", EdgeConfig.connect_timeout_seconds)),
        read_size=int(edge_raw.get("read_size", EdgeConfig.read_size)),
        stale_after_seconds=float(edge_raw.get("stale_after_seconds", EdgeConfig.stale_after_seconds)),
        reconnect_initial_seconds=float(edge_raw.get("reconnect_initial_seconds", EdgeConfig.reconnect_initial_seconds)),
        reconnect_max_seconds=float(edge_raw.get("reconnect_max_seconds", EdgeConfig.reconnect_max_seconds)),
        max_line_length=int(edge_raw.get("max_line_length", EdgeConfig.max_line_length)),
        ingest_batch_size=int(edge_raw.get("ingest_batch_size", EdgeConfig.ingest_batch_size)),
        ingest_batch_max_wait_ms=int(edge_raw.get("ingest_batch_max_wait_ms", EdgeConfig.ingest_batch_max_wait_ms)),
    )
    edge = EdgeConfig(
        **{
            **edge.__dict__,
            "connect_timeout_seconds": _env_float("GNSS_EDGE_CONNECT_TIMEOUT", edge.connect_timeout_seconds),
            "read_size": _env_int("GNSS_EDGE_READ_SIZE", edge.read_size),
        }
    )

    storage_root = Path(os.environ.get("GNSS_EDGE_DATA_DIR", str(storage_raw.get("root", StorageConfig.root))))
    storage = StorageConfig(
        root=storage_root,
        retention_days=int(storage_raw.get("retention_days", StorageConfig.retention_days)),
        warning_free_mb=int(storage_raw.get("warning_free_mb", StorageConfig.warning_free_mb)),
        raw_pause_free_mb=int(storage_raw.get("raw_pause_free_mb", StorageConfig.raw_pause_free_mb)),
        write_pause_free_mb=int(storage_raw.get("write_pause_free_mb", StorageConfig.write_pause_free_mb)),
    )
    runtime = RuntimeConfig(
        status_interval_seconds=float(runtime_raw.get("status_interval_seconds", RuntimeConfig.status_interval_seconds)),
    )
    return AppConfig(edge=edge, storage=storage, runtime=runtime, config_path=config_path)
