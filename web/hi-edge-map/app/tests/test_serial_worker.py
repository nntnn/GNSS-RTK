import socket
import threading
import time

from hi_edge_map.config import AppConfig, MapConfig, ReplayConfig, SerialConfig, ServerConfig, StorageConfig
from hi_edge_map.serial_worker import SerialSupervisor, serial_open_kwargs


def make_config(tmp_path, serial=None):
    return AppConfig(
        root=tmp_path,
        serial=serial or SerialConfig(source="none"),
        storage=StorageConfig(),
        server=ServerConfig(),
        map=MapConfig(),
        replay=ReplayConfig(),
    )


class InMemoryStore:
    def __init__(self):
        self.lines = []
        self.events = []
        self.serial_state = None
        self.lock = threading.Lock()

    def ingest(self, line, parsed):
        with self.lock:
            self.lines.append(line)

    def record_connection(self, state, detail=None):
        with self.lock:
            self.serial_state = state
            self.events.append((state, detail))

    def line_count(self):
        with self.lock:
            return len(self.lines)


def wait_until(predicate, timeout=2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_serial_open_kwargs_honors_parity_and_stop_bits(tmp_path):
    cfg = make_config(tmp_path, SerialConfig(source="serial", parity="even", stop_bits=2))

    kwargs = serial_open_kwargs(cfg)

    assert kwargs["parity"] == "E"
    assert kwargs["stopbits"] == 2


def test_ingest_worker_survives_store_exception(tmp_path):
    class Store:
        def __init__(self):
            self.calls = 0
            self.events = []

        def ingest(self, line, parsed):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("boom")

        def record_connection(self, state, detail=None):
            self.events.append((state, detail))

    store = Store()
    supervisor = SerialSupervisor(make_config(tmp_path), store)
    supervisor.start()
    try:
        supervisor.queue.put("$GNGGA,,,,,,0,,,,,,,,*78")
        deadline = time.time() + 2
        while store.calls < 1 and time.time() < deadline:
            time.sleep(0.01)

        assert store.calls == 1
        assert supervisor.worker_thread.is_alive()
        assert store.events and store.events[-1][0] == "error"

        supervisor.queue.put("$GNGGA,,,,,,0,,,,,,,,*78")
        deadline = time.time() + 2
        while store.calls < 2 and time.time() < deadline:
            time.sleep(0.01)

        assert store.calls == 2
        assert supervisor.worker_thread.is_alive()
    finally:
        supervisor.stop()


def test_ingest_worker_batches_queued_lines(tmp_path):
    class BatchStore:
        def __init__(self):
            self.lines = []
            self.batch_sizes = []
            self.events = []
            self.lock = threading.Lock()

        def ingest(self, line, parsed):
            raise AssertionError("worker should prefer ingest_many when available")

        def ingest_many(self, sentences):
            with self.lock:
                self.batch_sizes.append(len(sentences))
                self.lines.extend(line for line, _parsed in sentences)

        def record_connection(self, state, detail=None):
            with self.lock:
                self.events.append((state, detail))

        def line_count(self):
            with self.lock:
                return len(self.lines)

    store = BatchStore()
    supervisor = SerialSupervisor(
        make_config(
            tmp_path,
            SerialConfig(
                source="none",
                ingest_batch_size=5,
                ingest_batch_max_wait_ms=50,
                queue_max_size=20,
            ),
        ),
        store,
    )
    supervisor.start()
    try:
        for _ in range(12):
            supervisor.queue.put("$GNGGA,,,,,,0,,,,,,,,*78")

        assert wait_until(lambda: store.line_count() == 12)
        assert store.batch_sizes[:2] == [5, 5]
        assert store.batch_sizes[-1] == 2
    finally:
        supervisor.stop()


def test_tcp_client_source_ingests_socket_lines(tmp_path):
    store = InMemoryStore()
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def serve_once():
        conn, _addr = listener.accept()
        with conn:
            conn.sendall(b"$GNGGA,,,,,,0,,,,,,,,*78\r\n")

    thread = threading.Thread(target=serve_once, daemon=True)
    thread.start()
    supervisor = SerialSupervisor(
        make_config(
            tmp_path,
            SerialConfig(
                source="tcp_client",
                network_host="127.0.0.1",
                network_port=port,
                reconnect_initial_ms=50,
                reconnect_max_ms=50,
            ),
        ),
        store,
    )
    supervisor.start()
    try:
        assert wait_until(lambda: store.line_count() == 1)
        assert store.lines[0].startswith("$GNGGA")
    finally:
        supervisor.stop()
        listener.close()


def test_udp_source_ingests_datagram_lines(tmp_path):
    store = InMemoryStore()
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    supervisor = SerialSupervisor(
        make_config(
            tmp_path,
            SerialConfig(source="udp", network_host="127.0.0.1", network_port=port),
        ),
        store,
    )
    supervisor.start()
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        assert wait_until(lambda: any(state == "connected" for state, _detail in store.events))
        sender.sendto(b"$GNGGA,,,,,,0,,,,,,,,*78\r\n", ("127.0.0.1", port))
        assert wait_until(lambda: store.line_count() == 1)
        assert store.lines[0].startswith("$GNGGA")
    finally:
        sender.close()
        supervisor.stop()


def test_udp_source_recovers_connected_state_after_stale(tmp_path):
    store = InMemoryStore()
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()

    supervisor = SerialSupervisor(
        make_config(
            tmp_path,
            SerialConfig(
                source="udp",
                network_host="127.0.0.1",
                network_port=port,
                stale_after_seconds=0.05,
            ),
        ),
        store,
    )
    supervisor.start()
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        assert wait_until(lambda: store.serial_state == "stale")
        sender.sendto(b"$GNGGA,,,,,,0,,,,,,,,*78\r\n", ("127.0.0.1", port))
        assert wait_until(lambda: store.serial_state == "connected")
    finally:
        sender.close()
        supervisor.stop()
