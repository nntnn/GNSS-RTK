import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import yaml


SCHEMA = "edge-map.v1"


@dataclass
class SerialConfig:
    source: str = "serial"
    port: str = "COM14"
    baud_rate: int = 115200
    data_bits: int = 8
    parity: str = "none"
    stop_bits: int = 1
    reconnect_initial_ms: int = 500
    reconnect_max_ms: int = 10000
    stale_after_seconds: float = 3.0
    max_line_length: int = 8192
    fixture_path: Optional[str] = None
    fixture_interval_ms: int = 100
    network_host: str = "127.0.0.1"
    network_port: int = 4001
    network_connect_timeout_seconds: float = 5.0
    network_read_size: int = 16384
    queue_max_size: int = 10000
    ingest_batch_size: int = 100
    ingest_batch_max_wait_ms: int = 100


@dataclass
class StorageConfig:
    warning_free_mb: int = 5120
    raw_pause_free_mb: int = 2048
    write_pause_free_mb: int = 512
    retention_days: int = 30


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    token_mode: str = "per_run"
    allow_debug_ingest: bool = False


@dataclass
class MapConfig:
    online_tiles: bool = False
    fallback_grid: bool = True


@dataclass
class ReplayConfig:
    enabled: bool = True


@dataclass
class AppConfig:
    root: Path
    serial: SerialConfig
    storage: StorageConfig
    server: ServerConfig
    map: MapConfig
    replay: ReplayConfig
    config_path: Optional[Path] = None
    config_overlays: Tuple[Path, ...] = ()


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def package_root() -> Path:
    return Path(__file__).resolve().parents[2]


def platform_key() -> str:
    override = os.environ.get("HI_EDGE_CONFIG_OS")
    if override:
        return override.strip().lower()
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    if sys.platform == "darwin":
        return "macos"
    return sys.platform.replace(" ", "_").lower()


def default_root_for_platform() -> str:
    if "HI_EDGE_ROOT" in os.environ:
        return os.environ["HI_EDGE_ROOT"]
    return str(package_root())


def default_config_path() -> Path:
    return Path(default_root_for_platform()) / "config" / "edge-map.yaml"


def _overlay_enabled(os_name: str) -> bool:
    return os_name not in ("", "0", "false", "off", "none", "no", "disabled")


def _config_overlay_paths(path: Path, os_name: str) -> Tuple[Path, ...]:
    overlays = []
    if _overlay_enabled(os_name):
        overlays.append(path.with_name("%s.%s%s" % (path.stem, os_name, path.suffix)))
    extra = os.environ.get("HI_EDGE_CONFIG_OVERLAY")
    if extra:
        overlays.extend(Path(item) for item in extra.split(os.pathsep) if item.strip())
    return tuple(overlays)


def default_config_dict(root: Optional[str] = None) -> Dict[str, Any]:
    app_root = root or default_root_for_platform()
    return {
        "root": app_root,
        "serial": {
            "source": "serial",
            "port": "COM14",
            "baud_rate": 115200,
            "data_bits": 8,
            "parity": "none",
            "stop_bits": 1,
            "reconnect_initial_ms": 500,
            "reconnect_max_ms": 10000,
            "stale_after_seconds": 3,
            "max_line_length": 8192,
            "fixture_interval_ms": 100,
            "network_host": "127.0.0.1",
            "network_port": 4001,
            "network_connect_timeout_seconds": 5.0,
            "network_read_size": 16384,
            "queue_max_size": 10000,
            "ingest_batch_size": 100,
            "ingest_batch_max_wait_ms": 100,
        },
        "storage": {
            "warning_free_mb": 5120,
            "raw_pause_free_mb": 2048,
            "write_pause_free_mb": 512,
            "retention_days": 30,
        },
        "server": {
            "host": "127.0.0.1",
            "port": 8765,
            "token_mode": "per_run",
            "allow_debug_ingest": False,
        },
        "map": {"online_tiles": False, "fallback_grid": True},
        "replay": {"enabled": True},
    }


def _as_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


def apply_env_overrides(raw: Dict[str, Any]) -> Dict[str, Any]:
    env_map = {
        "HI_EDGE_ROOT": ("root",),
        "HI_EDGE_PORT": ("serial", "port"),
        "HI_EDGE_BAUD": ("serial", "baud_rate"),
        "HI_EDGE_SERIAL_SOURCE": ("serial", "source"),
        "HI_EDGE_FIXTURE": ("serial", "fixture_path"),
        "HI_EDGE_NETWORK_HOST": ("serial", "network_host"),
        "HI_EDGE_NETWORK_PORT": ("serial", "network_port"),
        "HI_EDGE_NETWORK_CONNECT_TIMEOUT": ("serial", "network_connect_timeout_seconds"),
        "HI_EDGE_NETWORK_READ_SIZE": ("serial", "network_read_size"),
        "HI_EDGE_MAX_LINE_LENGTH": ("serial", "max_line_length"),
        "HI_EDGE_QUEUE_MAX_SIZE": ("serial", "queue_max_size"),
        "HI_EDGE_INGEST_BATCH_SIZE": ("serial", "ingest_batch_size"),
        "HI_EDGE_INGEST_BATCH_MAX_WAIT_MS": ("serial", "ingest_batch_max_wait_ms"),
        "HI_EDGE_HOST": ("server", "host"),
        "HI_EDGE_HTTP_PORT": ("server", "port"),
        "HI_EDGE_ALLOW_DEBUG_INGEST": ("server", "allow_debug_ingest"),
    }
    merged = dict(raw)
    for env_name, path in env_map.items():
        if env_name not in os.environ:
            continue
        cursor = merged
        for segment in path[:-1]:
            cursor = cursor.setdefault(segment, {})
        value: Any = os.environ[env_name]
        if path[-1] in ("baud_rate", "network_port", "network_read_size", "max_line_length", "queue_max_size", "ingest_batch_size", "ingest_batch_max_wait_ms") or path == ("server", "port"):
            value = int(value)
        if path[-1] in ("network_connect_timeout_seconds",):
            value = float(value)
        if path[-1] == "allow_debug_ingest":
            value = _as_bool(str(value))
        cursor[path[-1]] = value
    return merged


def load_config(config_path: Optional[str] = None) -> AppConfig:
    path = Path(config_path) if config_path else Path(os.environ.get("HI_EDGE_CONFIG", str(default_config_path())))
    raw = default_config_dict()
    if path.exists():
        with path.open("r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle) or {}
        raw = deep_merge(raw, loaded)
    applied_overlays = []
    for overlay_path in _config_overlay_paths(path, platform_key()):
        if overlay_path.exists():
            with overlay_path.open("r", encoding="utf-8") as handle:
                loaded = yaml.safe_load(handle) or {}
            raw = deep_merge(raw, loaded)
            applied_overlays.append(overlay_path)
    raw = apply_env_overrides(raw)
    root = Path(str(raw["root"])).resolve()
    serial = SerialConfig(**raw.get("serial", {}))
    storage = StorageConfig(**raw.get("storage", {}))
    server = ServerConfig(**raw.get("server", {}))
    map_config = MapConfig(**raw.get("map", {}))
    replay = ReplayConfig(**raw.get("replay", {}))
    return AppConfig(root=root, serial=serial, storage=storage, server=server, map=map_config, replay=replay, config_path=path, config_overlays=tuple(applied_overlays))


def configure_process_environment(root: Path) -> None:
    data = root / "data"
    env_paths = {
        "TMP": data / "tmp",
        "TEMP": data / "tmp",
        "PIP_CACHE_DIR": data / "cache" / "pip",
        "npm_config_cache": data / "cache" / "npm",
    }
    for key, path in env_paths.items():
        path.mkdir(parents=True, exist_ok=True)
        os.environ[key] = str(path)
    os.environ["HI_EDGE_ROOT"] = str(root)
