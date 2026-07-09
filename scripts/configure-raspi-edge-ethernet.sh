#!/usr/bin/env bash
set -euo pipefail

INTERFACE="${INTERFACE:-eth0}"
RASPI_ADDRESS="${RASPI_ADDRESS:-169.254.32.89/16}"
EDGE_HOST="${EDGE_HOST:-169.254.32.88}"
EDGE_PORT="${EDGE_PORT:-12345}"

if ! ip link show dev "$INTERFACE" >/dev/null 2>&1; then
  echo "Interface not found: $INTERFACE" >&2
  exit 1
fi

sudo ip link set dev "$INTERFACE" up
sudo ip addr replace "$RASPI_ADDRESS" dev "$INTERFACE"

echo "Configured $INTERFACE with $RASPI_ADDRESS"
ip -4 addr show dev "$INTERFACE"

if ping -c 1 -W 1 "$EDGE_HOST" >/dev/null 2>&1; then
  echo "Ping OK: $EDGE_HOST"
else
  echo "Ping failed: $EDGE_HOST" >&2
fi

if command -v nc >/dev/null 2>&1; then
  nc -vz -w 2 "$EDGE_HOST" "$EDGE_PORT"
else
  echo "nc is not installed; run recorder doctor after installing the Python package."
fi
