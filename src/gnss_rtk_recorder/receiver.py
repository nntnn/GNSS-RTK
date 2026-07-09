from __future__ import annotations

import socket
import threading
import time
from typing import Optional

from .config import AppConfig
from .framer import LineFramer
from .nmea import parse_nmea
from .storage import EventStore


class EdgeTcpReceiver:
    def __init__(self, config: AppConfig, store: EventStore):
        self.config = config
        self.store = store
        self._active_detail: Optional[str] = None

    @property
    def endpoint(self) -> str:
        return "%s:%s" % (self.config.edge.host, self.config.edge.port)

    def run_forever(self, stop_event: threading.Event) -> None:
        backoff = self.config.edge.reconnect_initial_seconds
        max_backoff = self.config.edge.reconnect_max_seconds
        while not stop_event.is_set():
            sock: Optional[socket.socket] = None
            framer = LineFramer(self.config.edge.max_line_length)
            pending: list[str] = []
            try:
                self.store.record_connection("connecting", "tcp client %s" % self.endpoint)
                sock = socket.create_connection(
                    (self.config.edge.host, self.config.edge.port),
                    timeout=max(0.2, self.config.edge.connect_timeout_seconds),
                )
                sock.settimeout(0.2)
                self.store.record_connection("connected", "tcp client %s" % self.endpoint)
                self._active_detail = None
                backoff = self.config.edge.reconnect_initial_seconds
                self._read_loop(sock, framer, pending, stop_event)
            except Exception as exc:
                detail = "tcp client %s: %s: %s" % (self.endpoint, exc.__class__.__name__, exc)
                self.store.record_connection("reconnecting", detail)
                stop_event.wait(backoff)
                backoff = min(max_backoff, backoff * 2)
            finally:
                self._flush_pending(pending)
                framer.reset()
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass

    def _read_loop(
        self,
        sock: socket.socket,
        framer: LineFramer,
        pending: list[str],
        stop_event: threading.Event,
    ) -> None:
        batch_size = max(1, int(self.config.edge.ingest_batch_size))
        max_wait = max(0.0, float(self.config.edge.ingest_batch_max_wait_ms) / 1000.0)
        last_flush = time.monotonic()
        last_data = time.monotonic()
        last_stale_event = 0.0

        while not stop_event.is_set():
            timed_out = False
            try:
                data = sock.recv(self.config.edge.read_size)
            except socket.timeout:
                timed_out = True
                data = b""

            now = time.monotonic()
            if data:
                last_data = now
                self._record_active_data("tcp client %s" % self.endpoint)
                pending.extend(framer.feed(data))
            elif timed_out:
                if now - last_data > self.config.edge.stale_after_seconds and now - last_stale_event > self.config.edge.stale_after_seconds:
                    self.store.record_connection("stale", "no data for %.1fs" % self.config.edge.stale_after_seconds)
                    last_stale_event = now
            else:
                raise ConnectionError("socket closed")

            if pending and (len(pending) >= batch_size or now - last_flush >= max_wait):
                self._flush_pending(pending)
                last_flush = now

    def _record_active_data(self, detail: str) -> None:
        if self._active_detail != detail:
            self.store.record_connection("connected", detail)
            self._active_detail = detail

    def _flush_pending(self, pending: list[str]) -> None:
        if not pending:
            return
        batch = [(line, parse_nmea(line, self.config.edge.max_line_length)) for line in pending]
        pending.clear()
        self.store.ingest_many(batch)


def probe_edge(config: AppConfig, read_seconds: float) -> dict[str, object]:
    endpoint = "%s:%s" % (config.edge.host, config.edge.port)
    started = time.monotonic()
    framer = LineFramer(config.edge.max_line_length)
    with socket.create_connection(
        (config.edge.host, config.edge.port),
        timeout=max(0.2, config.edge.connect_timeout_seconds),
    ) as sock:
        sock.settimeout(0.2)
        bytes_read = 0
        lines: list[str] = []
        while time.monotonic() - started < read_seconds:
            try:
                data = sock.recv(config.edge.read_size)
            except socket.timeout:
                continue
            if not data:
                break
            bytes_read += len(data)
            lines.extend(framer.feed(data))
            if lines:
                break
    first_line = lines[0] if lines else None
    parsed = parse_nmea(first_line, config.edge.max_line_length) if first_line else None
    return {
        "endpoint": endpoint,
        "connected": True,
        "bytes_read": bytes_read,
        "line_count": len(lines),
        "first_line": first_line,
        "first_sentence_type": parsed.get("sentence_type") if parsed else None,
        "first_parser_error": parsed.get("parser_error") if parsed else None,
        "first_checksum_valid": parsed.get("checksum_valid") if parsed else None,
    }
