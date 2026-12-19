#!/usr/bin/env bash
# Multiplex (MPTS) of several channels (systemd: lulzycast-mux@<name>).
#
#   channel multicast feeds ─► tsp -P merge (packets only, one per channel) ─► one CBR TS ─► mux multicast
#
# The members' elementary streams and PMTs are inserted as they are (they
# already use distinct PIDs and service ids, validated by lulzycastctl); their
# null packets and PSI/SI are dropped. The multiplex gets its own PAT, SDT,
# NIT (all services, from epg_generator.py), TDT/TOT, EIT schedule for all
# services (eitinject) and EIT present/following (the members' <ch>_pf.bin).
# Not merging PSI/SI in tsp keeps this ~4x cheaper.
set -euo pipefail

MUX="${1:?usage: run_mux.sh <multiplex>}"
BIN_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
eval "$("$BIN_DIR/lulzycastctl" env --mux "$MUX")"
PF_PID=8176

M="${RUNTIME_DIR}/mux_${MUX}"
if [[ ! -f "${M}_nit.xml" || ! -f "${M}_pat.xml" || ! -f "${M}_sdt.xml" || ! -d "${M}_eit" || ! -f "${RUNTIME_DIR}/tdt_tot.xml" ]]; then
  /usr/bin/python3 "$BIN_DIR/epg_generator.py"
fi

MERGES=()
for g in $MEMBER_GROUPS; do
  MERGES+=(-P merge --no-psi-merge --max-queue 20000
           "tsp --buffer-size-mb 4 -I ip --local-address 127.0.0.1 --buffer-size 4194304 $g -O file")
done
PF=()
for k in $MEMBER_KEYS; do
  PF+=("${RUNTIME_DIR}/${k}_pf.bin=500")
done

exec tsp \
  --realtime \
  --bitrate "$MUX_RATE" \
  --buffer-size-mb 4 \
  --control-port "$CONTROL_PORT" \
  -I null \
  -P regulate --bitrate "$MUX_RATE" \
  "${MERGES[@]}" \
  -P inject --poll-files --pid 0 --bitrate 15000 --stuffing "${M}_pat.xml=100" \
  -P inject --poll-files --pid 17 --bitrate 4000 --stuffing "${M}_sdt.xml=1000" \
  -P inject --poll-files --pid 16 --bitrate 3000 --stuffing "${M}_nit.xml=2000" \
  -P inject --poll-files --pid 20 --bitrate 1500 --stuffing "${RUNTIME_DIR}/tdt_tot.xml=5000" \
  -P timeref --system-synchronous \
  -P eitinject --actual-schedule --files "${M}_eit/*.xml" --time system --bitrate 600000 \
  -P inject --poll-files --pid "$PF_PID" --bitrate 40000 "${PF[@]}" \
  -P sections --pid 18 --pid "$PF_PID" --output-pid 18 --null-pid-reuse \
  -P pcradjust --bitrate "$MUX_RATE" \
  -O ip --packet-burst 7 --enforce-burst --local-address 127.0.0.1 --ttl 1 "$MUX_MCAST"
