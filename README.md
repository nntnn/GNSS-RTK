# GNSS-RTK EDGE Recorder

Raspi5에서 EDGE Raw NMEA TCP 서버에 자동 접속해 GNSS 데이터를 저장하는 헤드리스 수집기입니다. 프론트엔드 없이 Raw NMEA 파일과 SQLite DB만 남깁니다.

## 기본 연결값

```text
Raspi5 eth0:     169.254.32.89/16
EDGE eth0:       169.254.32.88/16
EDGE TCP server: 169.254.32.88:12345
```

## 빠른 실행

```bash
python3 -m venv .venv
.venv/bin/pip install -e .

# 필요할 때만 Raspi5 Ethernet 주소를 임시 설정
INTERFACE=eth0 ./scripts/configure-raspi-edge-ethernet.sh

.venv/bin/gnss-edge-recorder --config config/edge-recorder.toml doctor
.venv/bin/gnss-edge-recorder --config config/edge-recorder.toml run
```

## Raspi systemd 설치

```bash
./scripts/install-raspi-service.sh
sudo systemctl status gnss-edge-recorder.service
journalctl -u gnss-edge-recorder.service -f
```

설치 스크립트는 기본적으로 설정을 `/etc/gnss-rtk/edge-recorder.toml`, 데이터를 `/var/lib/gnss-rtk`에 둡니다.

## 저장 구조

```text
data/
  db/gnss-edge.sqlite
  sessions/<session_id>/raw.nmea
  sessions/<session_id>/raw.bin
  exports/
```

SQLite에는 `sessions`, `raw_sentences`, `positions`, `fix_snapshots`, `satellite_snapshots`, `connection_events`가 저장됩니다.

## 조회와 내보내기

```bash
.venv/bin/gnss-edge-recorder --config config/edge-recorder.toml status
.venv/bin/gnss-edge-recorder --config config/edge-recorder.toml status --json
.venv/bin/gnss-edge-recorder --config config/edge-recorder.toml export-csv --session latest
```

## HI-EDGE 진단 웹 앱

`web/hi-edge-map`에는 HI-EDGE RS232/Ethernet NMEA 스트림을 로컬 웹 UI로
확인하는 FastAPI 기반 진단 앱이 포함되어 있습니다.

```bash
cd web/hi-edge-map
python3 -m venv app/.venv
app/.venv/bin/pip install -r app/requirements.txt
PYTHONPATH=app app/.venv/bin/python -m pytest app/tests -q
./app/scripts/start.sh
```

## 설정

`config/edge-recorder.toml`에서 EDGE 주소, 포트, 재연결 간격, 저장 위치를 바꿀 수 있습니다. 주요 환경변수:

```text
GNSS_EDGE_CONFIG
GNSS_EDGE_HOST
GNSS_EDGE_PORT
GNSS_EDGE_DATA_DIR
```

## 테스트

```bash
PYTHONPATH=src python3 -m unittest discover -s tests
```
