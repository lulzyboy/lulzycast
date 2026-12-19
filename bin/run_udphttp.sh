#!/usr/bin/env bash
# Multicast -> HTTP relay for nginx /ts/ (systemd: lulzycast-udphttp).
# Listens on http.relay_address: 127.0.0.1 behind nginx (TLS, geo policy, limits),
# or e.g. 0.0.0.0 when http.nginx is false and viewers connect directly.
set -euo pipefail
BIN_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
eval "$("$BIN_DIR/lulzycastctl" env --relay)"
# -b 0: no stdin listener; -m: join groups on loopback; -r: 4 MB UDP rcvbuf
exec "$BIN_DIR/UdpServer" -a "$RELAY_ADDRESS" -p "$RELAY_PORT" -b 0 -m 127.0.0.1 -r 4194304
