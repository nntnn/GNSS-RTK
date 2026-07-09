# HI-EDGE Diagnostic Map

Local diagnostic web app for HI-EDGE RS232 or Ethernet NMEA data.

## Quick Start

Run everything from PowerShell:

```powershell
cd web\hi-edge-map
.\app\scripts\setup.ps1
.\app\scripts\doctor.ps1
.\app\scripts\start.ps1
```

On Linux, run from the repository root:

```bash
cd web/hi-edge-map
./app/scripts/start.sh
```

Open the URL printed by `start.ps1`. It includes a per-run token for export and WebSocket access.

## OS-Specific Config Overrides

The app loads `config/edge-map.yaml` first, then automatically applies an
optional OS overlay next to it:

- Windows: `config/edge-map.windows.yaml`
- Linux: `config/edge-map.linux.yaml`
- macOS: `config/edge-map.macos.yaml`

This keeps shared defaults in `edge-map.yaml` while letting each OS override
paths and receiver endpoints. The Linux overlay points at the EDGE Ethernet TCP
server used by the companion recorder:

```yaml
serial:
  source: tcp_client
  network_host: 169.254.32.88
  network_port: 12345
  network_read_size: 16384
  max_line_length: 8192
  queue_max_size: 10000
  ingest_batch_size: 100
  ingest_batch_max_wait_ms: 100
```

Useful overrides:

```bash
HI_EDGE_CONFIG_OS=off ./app/scripts/start.sh
HI_EDGE_CONFIG_OVERLAY=/path/to/local.yaml ./app/scripts/start.sh
HI_EDGE_NETWORK_HOST=169.254.32.88 HI_EDGE_NETWORK_PORT=12345 ./app/scripts/start.sh
```

The `edge-map.fixture.yaml` and `edge-map.track.yaml` configs are QA fixtures only. The UI shows `Source=file` and the fixture path when one of those configs is running.

For Ethernet input, copy or edit `config/edge-map.ethernet.yaml` and set:

```yaml
serial:
  source: tcp_client   # tcp_client, tcp_server, or udp
  network_host: 192.168.0.10
  network_port: 4001
  network_read_size: 16384
  max_line_length: 8192
  queue_max_size: 10000
  ingest_batch_size: 100
  ingest_batch_max_wait_ms: 100
```

Run it with:

```powershell
$env:HI_EDGE_CONFIG="config\edge-map.ethernet.yaml"
.\app\scripts\start.ps1
```

Use `tcp_client` when this PC connects to the EDGE receiver, and `tcp_server` or `udp` when the receiver pushes data to this PC.
For 50 Hz Ethernet streams, keep raw line length, socket read size, queue size, and batch ingest settings high enough for long vendor messages such as `INSPVAXA`.

For the laptop-hosted Wi-Fi AP path, use the dedicated wireless profile:

```powershell
.\app\scripts\start.ps1 -Config .\config\edge-map.wifi.yaml
```

That profile reads from:

```text
10.42.0.185:12345
```

The frontend still opens from the URL printed by `start.ps1`. In the Connection
panel, a successful wireless run should show `Source=tcp_client`,
`Endpoint=10.42.0.185:12345`, and a live `Last sentence` age. The raw drawer
should show recent NMEA sentences from `/api/raw-tail`.

The first successful state on the current device is expected to be:

```text
COM14 / Receiving / No Fix
```

That means RS232 is working but GNSS has not produced a valid position yet.

## Paths

All writable paths stay under the `web/hi-edge-map` sub-app root.

- App: `web/hi-edge-map/app`
- Config: `web/hi-edge-map/config/edge-map.yaml`
- Sessions: `web/hi-edge-map/data/sessions`
- Database: `web/hi-edge-map/data/db`
- Exports: `web/hi-edge-map/data/exports`
- Logs: `web/hi-edge-map/data/logs`

## Testing

```powershell
.\app\scripts\test.ps1
```

Use fixture configs or tests to verify no-fix, valid-track, malformed NMEA, storage, API, and UI behavior.

## Troubleshooting

- `EDGE-SERIAL-PORT-BUSY`: close other serial tools or change the configured COM port.
- Ethernet input reconnects automatically. If the Connection panel stays `reconnecting`, verify `network_host`, `network_port`, firewall, and whether the receiver expects `tcp_client`, `tcp_server`, or `udp`.
- `EDGE-GNSS-NO-FIX`: NMEA is arriving, but antenna/sky/config has not produced a fix.
- `EDGE-STORAGE-C-PATH`: a writable path resolved outside the sub-app root; rerun setup and doctor.
- `EDGE-STORAGE-LOW-D`: export/delete old sessions or free space on D:.
