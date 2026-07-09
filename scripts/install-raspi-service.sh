#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="${SERVICE_NAME:-gnss-edge-recorder}"
SERVICE_USER="${SERVICE_USER:-$(id -un)}"
SERVICE_GROUP="${SERVICE_GROUP:-$(id -gn)}"
CONFIG_DIR="${CONFIG_DIR:-/etc/gnss-rtk}"
DATA_DIR="${DATA_DIR:-/var/lib/gnss-rtk}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

if ! command -v sudo >/dev/null 2>&1; then
  echo "sudo is required for service installation" >&2
  exit 1
fi

"$PYTHON_BIN" -m venv "$APP_DIR/.venv"
cat > "$APP_DIR/.venv/bin/gnss-edge-recorder" <<EOF
#!/usr/bin/env bash
export PYTHONPATH="$APP_DIR/src\${PYTHONPATH:+:\$PYTHONPATH}"
exec "$APP_DIR/.venv/bin/python" -m gnss_rtk_recorder.cli "\$@"
EOF
chmod 0755 "$APP_DIR/.venv/bin/gnss-edge-recorder"

sudo install -d -o root -g root -m 0755 "$CONFIG_DIR"
sudo install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0755 "$DATA_DIR"

CONFIG_PATH="$CONFIG_DIR/edge-recorder.toml"
if [ ! -f "$CONFIG_PATH" ]; then
  sed "s#root = \"data\"#root = \"$DATA_DIR\"#" "$APP_DIR/config/edge-recorder.toml" | sudo tee "$CONFIG_PATH" >/dev/null
  sudo chmod 0644 "$CONFIG_PATH"
fi

SERVICE_PATH="/etc/systemd/system/${SERVICE_NAME}.service"
sudo tee "$SERVICE_PATH" >/dev/null <<EOF
[Unit]
Description=GNSS EDGE Raw NMEA recorder
Wants=network-online.target
After=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_GROUP
WorkingDirectory=$APP_DIR
Environment=PYTHONUNBUFFERED=1
ExecStart=$APP_DIR/.venv/bin/gnss-edge-recorder --config $CONFIG_PATH run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now "${SERVICE_NAME}.service"

echo "Installed ${SERVICE_NAME}.service"
echo "Config: $CONFIG_PATH"
echo "Data:   $DATA_DIR"
echo "Check:  sudo systemctl status ${SERVICE_NAME}.service"
echo "Logs:   journalctl -u ${SERVICE_NAME}.service -f"
