#!/usr/bin/env bash
# SRT listener for TV operators (systemd: lulzycast-srt@<channel>).
# Re-sends the channel's AAC multicast (udp_mcast) unchanged; operators connect
# as caller: srt://<server>:<srt_port>?mode=caller&latency=<ms>
set -euo pipefail

CH="${1:?usage: run_srt.sh <channel>}"
BIN_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
eval "$("$BIN_DIR/lulzycastctl" env "$CH")"

# Optional AES encryption: "srt": {"passphrase": "..."} globally or
# "srt_passphrase" per channel (10-79 chars). Operators must use the same one.
ENC_ARGS=()
if [[ -n "$SRT_PASSPHRASE" ]]; then
  ENC_ARGS=(--passphrase "$SRT_PASSPHRASE" --pbkeylen 16)
fi

exec tsp \
  --realtime \
  --bitrate "$MUXRATE" \
  --buffer-size-mb 0.5 \
  --initial-input-packets 500 \
  -I ip --local-address 127.0.0.1 "$UDP_MCAST" \
  -O srt \
    --listener "0.0.0.0:${SRT_PORT}" \
    --multiple \
    --restart-delay 100 \
    --transtype live \
    --latency "$SRT_LATENCY" \
    "${ENC_ARGS[@]}" \
    --input-bw "$MUXRATE" \
    --ohead-bw 25 \
    --max-bw 0 \
    --packet-burst 7 \
    --enforce-burst \
    --nakreport \
    --tlpktdrop 1
