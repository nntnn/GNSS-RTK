import queue
import socket
import threading
import time
from pathlib import Path
from typing import Optional

from .config import AppConfig
from .nmea import parse_nmea
from .storage import EventStore


def serial_parity(value: str) -> str:
    mapping = {
        "none": "N",
        "n": "N",
        "even": "E",
        "e": "E",
        "odd": "O",
        "o": "O",
        "mark": "M",
        "m": "M",
        "space": "S",
        "s": "S",
    }
    key = str(value).strip().lower()
    if key not in mapping:
        raise ValueError("unsupported parity: %s" % value)
    return mapping[key]


def serial_stopbits(value) -> float:
    parsed = float(value)
    if parsed not in (1.0, 1.5, 2.0):
        raise ValueError("unsupported stop bits: %s" % value)
    return int(parsed) if parsed.is_integer() else parsed


def serial_open_kwargs(config: AppConfig):
    return {
        "port": config.serial.port,
        "baudrate": config.serial.baud_rate,
        "bytesize": config.serial.data_bits,
        "parity": serial_parity(config.serial.parity),
        "stopbits": serial_stopbits(config.serial.stop_bits),
        "timeout": 0.2,
        "write_timeout": 0.2,
    }


def normalize_source(value: str) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def network_endpoint(config: AppConfig) -> str:
    return "%s:%s" % (config.serial.network_host, config.serial.network_port)


class LineFramer:
    def __init__(self, max_line_length: int):
        self.max_line_length = max_line_length
        self.buffer = bytearray()

    def _flush(self, lines) -> None:
        raw = bytes(self.buffer).decode("ascii", errors="replace").strip("\r")
        self.buffer.clear()
        if raw:
            lines.append(raw)

    def feed(self, data: bytes):
        lines = []
        for byte in data:
            if byte == 10:
                self._flush(lines)
            else:
                if byte in (35, 36) and self.buffer:
                    self._flush(lines)
                self.buffer.append(byte)
                if len(self.buffer) > self.max_line_length:
                    self._flush(lines)
        return lines

    def reset(self) -> None:
        self.buffer.clear()


class SerialSupervisor:
    def __init__(self, config: AppConfig, store: EventStore):
        self.config = config
        self.store = store
        self.stop_event = threading.Event()
        self.queue: "queue.Queue[str]" = queue.Queue(maxsize=max(1, int(config.serial.queue_max_size)))
        self.reader_thread: Optional[threading.Thread] = None
        self.worker_thread: Optional[threading.Thread] = None
        self.started = False
        self._active_detail: Optional[str] = None
        self._metrics_lock = threading.Lock()
        self._received_count = 0
        self._queued_count = 0
        self._dropped_count = 0
        self._last_drop_event_at = 0.0

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        self.worker_thread = threading.Thread(target=self._worker_loop, name="hi-edge-ingest", daemon=True)
        self.worker_thread.start()
        source = normalize_source(self.config.serial.source)
        if source == "none":
            self.store.record_connection("disabled", "serial source disabled")
            return
        self.reader_thread = threading.Thread(target=self._reader_loop, name="hi-edge-reader", daemon=True)
        self.reader_thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.reader_thread and self.reader_thread.is_alive():
            self.reader_thread.join(timeout=2)
        if self.worker_thread and self.worker_thread.is_alive():
            self.worker_thread.join(timeout=2)

    def _worker_loop(self) -> None:
        while not self.stop_event.is_set() or not self.queue.empty():
            try:
                line = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            batch = [line]
            batch_size = max(1, int(self.config.serial.ingest_batch_size))
            max_wait = max(0.0, float(self.config.serial.ingest_batch_max_wait_ms) / 1000.0)
            deadline = time.time() + max_wait
            while len(batch) < batch_size:
                timeout = max(0.0, deadline - time.time())
                if timeout == 0.0:
                    break
                try:
                    batch.append(self.queue.get(timeout=timeout))
                except queue.Empty:
                    break
            try:
                parsed_batch = [(item, parse_nmea(item, self.config.serial.max_line_length)) for item in batch]
                ingest_many = getattr(self.store, "ingest_many", None)
                if callable(ingest_many):
                    ingest_many(parsed_batch)
                else:
                    for item, parsed in parsed_batch:
                        self.store.ingest(item, parsed)
            except Exception as exc:
                try:
                    self.store.record_connection("error", "ingest failure: %s: %s" % (exc.__class__.__name__, exc))
                except Exception:
                    pass
            finally:
                for _item in batch:
                    self.queue.task_done()

    def _submit_line(self, line: str) -> None:
        with self._metrics_lock:
            self._received_count += 1
        try:
            self.queue.put_nowait(line)
            with self._metrics_lock:
                self._queued_count += 1
        except queue.Full:
            with self._metrics_lock:
                self._dropped_count += 1
                dropped_count = self._dropped_count
            now = time.time()
            if now - self._last_drop_event_at >= 1.0:
                self._last_drop_event_at = now
                self.store.record_connection("error", "ingest queue full; dropping sentence count=%s" % dropped_count)

    def metrics(self) -> dict:
        with self._metrics_lock:
            received_count = self._received_count
            queued_count = self._queued_count
            dropped_count = self._dropped_count
        return {
            "queue_size": self.queue.qsize(),
            "queue_max_size": self.queue.maxsize,
            "received_count": received_count,
            "queued_count": queued_count,
            "dropped_count": dropped_count,
            "ingest_batch_size": max(1, int(self.config.serial.ingest_batch_size)),
            "ingest_batch_max_wait_ms": max(0, int(self.config.serial.ingest_batch_max_wait_ms)),
        }

    def _record_active_data(self, detail: str) -> None:
        if getattr(self.store, "serial_state", None) != "connected" or self._active_detail != detail:
            self.store.record_connection("connected", detail)
            self._active_detail = detail

    def _reader_loop(self) -> None:
        source = normalize_source(self.config.serial.source)
        if source == "file":
            self._file_loop()
        elif source == "serial":
            self._serial_loop()
        elif source in ("tcp", "tcp_client", "ethernet", "network"):
            self._tcp_client_loop()
        elif source in ("tcp_server", "tcp_listen"):
            self._tcp_server_loop()
        elif source in ("udp", "udp_server", "udp_listen"):
            self._udp_loop()
        else:
            self.store.record_connection("error", "unsupported serial source: %s" % self.config.serial.source)

    def _file_loop(self) -> None:
        fixture = self.config.serial.fixture_path
        if not fixture:
            self.store.record_connection("error", "fixture path missing")
            return
        path = Path(fixture)
        if not path.is_absolute():
            path = self.config.root / path
        if not path.exists():
            self.store.record_connection("error", "fixture not found: %s" % path)
            return
        self.store.record_connection("connected", "reading fixture %s" % path)
        interval = max(0.001, self.config.serial.fixture_interval_ms / 1000.0)
        while not self.stop_event.is_set():
            with path.open("r", encoding="ascii", errors="replace") as handle:
                for line in handle:
                    if self.stop_event.is_set():
                        break
                    if line.strip():
                        self._submit_line(line.strip())
                    time.sleep(interval)

    def _serial_loop(self) -> None:
        try:
            import serial
        except ImportError:
            self.store.record_connection("error", "pyserial is not installed")
            return
        backoff = self.config.serial.reconnect_initial_ms / 1000.0
        max_backoff = self.config.serial.reconnect_max_ms / 1000.0
        while not self.stop_event.is_set():
            ser = None
            framer = LineFramer(self.config.serial.max_line_length)
            try:
                self.store.record_connection("connecting", self.config.serial.port)
                ser = serial.Serial(**serial_open_kwargs(self.config))
                self.store.record_connection("connected", self.config.serial.port)
                backoff = self.config.serial.reconnect_initial_ms / 1000.0
                last_data = time.time()
                while not self.stop_event.is_set():
                    data = ser.read(512)
                    if data:
                        last_data = time.time()
                        self._record_active_data(self.config.serial.port)
                        for line in framer.feed(data):
                            self._submit_line(line)
                    elif time.time() - last_data > self.config.serial.stale_after_seconds:
                        self.store.record_connection("stale", "no data for %.1fs" % self.config.serial.stale_after_seconds)
                        last_data = time.time()
            except Exception as exc:
                detail = "%s: %s" % (exc.__class__.__name__, exc)
                self.store.record_connection("reconnecting", detail)
                time.sleep(backoff)
                backoff = min(max_backoff, backoff * 2)
            finally:
                framer.reset()
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass

    def _tcp_client_loop(self) -> None:
        backoff = self.config.serial.reconnect_initial_ms / 1000.0
        max_backoff = self.config.serial.reconnect_max_ms / 1000.0
        endpoint = network_endpoint(self.config)
        while not self.stop_event.is_set():
            sock = None
            framer = LineFramer(self.config.serial.max_line_length)
            try:
                self.store.record_connection("connecting", "tcp client %s" % endpoint)
                sock = socket.create_connection(
                    (self.config.serial.network_host, self.config.serial.network_port),
                    timeout=max(0.2, self.config.serial.network_connect_timeout_seconds),
                )
                sock.settimeout(0.2)
                self.store.record_connection("connected", "tcp client %s" % endpoint)
                backoff = self.config.serial.reconnect_initial_ms / 1000.0
                self._socket_read_loop(sock, framer, "tcp client %s" % endpoint)
            except Exception as exc:
                detail = "tcp client %s: %s: %s" % (endpoint, exc.__class__.__name__, exc)
                self.store.record_connection("reconnecting", detail)
                time.sleep(backoff)
                backoff = min(max_backoff, backoff * 2)
            finally:
                framer.reset()
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass

    def _tcp_server_loop(self) -> None:
        backoff = self.config.serial.reconnect_initial_ms / 1000.0
        max_backoff = self.config.serial.reconnect_max_ms / 1000.0
        endpoint = network_endpoint(self.config)
        while not self.stop_event.is_set():
            listener = None
            conn = None
            framer = LineFramer(self.config.serial.max_line_length)
            try:
                listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((self.config.serial.network_host, self.config.serial.network_port))
                listener.listen(1)
                listener.settimeout(0.2)
                self.store.record_connection("listening", "tcp server %s" % endpoint)
                backoff = self.config.serial.reconnect_initial_ms / 1000.0
                while not self.stop_event.is_set():
                    try:
                        conn, addr = listener.accept()
                        break
                    except socket.timeout:
                        continue
                if conn is None:
                    continue
                conn.settimeout(0.2)
                self.store.record_connection("connected", "tcp client %s:%s" % addr[:2])
                self._socket_read_loop(conn, framer, "tcp client %s:%s" % addr[:2])
            except Exception as exc:
                detail = "tcp server %s: %s: %s" % (endpoint, exc.__class__.__name__, exc)
                self.store.record_connection("reconnecting", detail)
                time.sleep(backoff)
                backoff = min(max_backoff, backoff * 2)
            finally:
                framer.reset()
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if listener is not None:
                    try:
                        listener.close()
                    except Exception:
                        pass

    def _udp_loop(self) -> None:
        backoff = self.config.serial.reconnect_initial_ms / 1000.0
        max_backoff = self.config.serial.reconnect_max_ms / 1000.0
        endpoint = network_endpoint(self.config)
        while not self.stop_event.is_set():
            sock = None
            framer = LineFramer(self.config.serial.max_line_length)
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.bind((self.config.serial.network_host, self.config.serial.network_port))
                sock.settimeout(0.2)
                self.store.record_connection("connected", "udp %s" % endpoint)
                backoff = self.config.serial.reconnect_initial_ms / 1000.0
                last_data = time.time()
                while not self.stop_event.is_set():
                    try:
                        data, _addr = sock.recvfrom(self.config.serial.network_read_size)
                    except socket.timeout:
                        data = b""
                    if data:
                        last_data = time.time()
                        self._record_active_data("udp %s" % endpoint)
                        for line in framer.feed(data):
                            self._submit_line(line)
                    elif time.time() - last_data > self.config.serial.stale_after_seconds:
                        self.store.record_connection("stale", "no data for %.1fs" % self.config.serial.stale_after_seconds)
                        last_data = time.time()
            except Exception as exc:
                detail = "udp %s: %s: %s" % (endpoint, exc.__class__.__name__, exc)
                self.store.record_connection("reconnecting", detail)
                time.sleep(backoff)
                backoff = min(max_backoff, backoff * 2)
            finally:
                framer.reset()
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass

    def _socket_read_loop(self, sock: socket.socket, framer: LineFramer, active_detail: str) -> None:
        last_data = time.time()
        while not self.stop_event.is_set():
            timed_out = False
            try:
                data = sock.recv(self.config.serial.network_read_size)
            except socket.timeout:
                timed_out = True
                data = b""
            if data:
                last_data = time.time()
                self._record_active_data(active_detail)
                for line in framer.feed(data):
                    self._submit_line(line)
            elif timed_out:
                if time.time() - last_data > self.config.serial.stale_after_seconds:
                    self.store.record_connection("stale", "no data for %.1fs" % self.config.serial.stale_after_seconds)
                    last_data = time.time()
            else:
                raise ConnectionError("socket closed")
