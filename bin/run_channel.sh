#!/usr/bin/env bash
# Lulzycast playout for one channel (systemd: lulzycast-ts@<channel>).
#
#   source (SRT/RTSP/RTMP/UDP/HLS/HTTP/file/YouTube..., with failover to backup_sources)
#   teletext.py (T42, optional) ─┐
#                                ▼
#   ffmpeg (restarts on its own) ─► udp 127.0.0.1:<control port> ─┐
#                                                                  ▼
#   output stage (never restarts):  tsswitch ─► tsp SI + CBR chain ─► multicast group ─► HTTP relay / SRT
#                                      ▲
#   fault screen loop (filler) ────────┘  only while ffmpeg sends nothing
#
# ffmpeg, the source selection and the watchdogs live in an inner loop: a dead or
# stalled source restarts only that loop. The output stage keeps running, switches
# to the fault screen (same PIDs, same PMT) within ~1 s of ffmpeg going quiet and
# back as soon as ffmpeg sends again, so receivers and relays never see the
# stream stop. All timestamps (ffmpeg and filler) are wall-clock based, so a
# switch is a small step instead of a jump.
#
# Outputs: with AUDIO_TRACKS (channels.json "audio_tracks", e.g. mp2 ac3 aac) one
# output: video copy + every audio track (MP2 on audio_pid, AC-3 on ac3_pid, AAC
# copied on aac_pid) -> one group for SRT and HTTP. Without: output 0 = video + AAC
# copy -> udp_mcast (SRT), output 1 = video + MP2 -> http_mcast (HTTP).
# Every output chain adds PAT/SDT/PMT/NIT/TDT/TOT and EIT and regulates to CBR.
# The SDT (channel name) and NIT come from files epg_generator.py rewrites, so a
# rename goes on air without a restart.
# All parameters come from channels.json via `lulzycastctl env <channel>`.
#
#   run_channel.sh <channel>                 the playout (systemd)
#   run_channel.sh <channel> filler <k>      fault-screen loop for output k (tsswitch input)
#   run_channel.sh <channel> make-filler     encode the fault screen for the source format
set -euo pipefail

CH="${1:?usage: run_channel.sh <channel> [filler <k>|make-filler]}"
MODE="${2:-run}"
BIN_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
eval "$("$BIN_DIR/lulzycastctl" env "$CH")"

PF_PID=8176   # scratch PID for EIT p/f, merged into PID 18 by "-P sections"
VBSF=()       # video bitstream filter (aspect ratio), set per source in the playout loop
FILLER_DIR="${FILLER_DIR:-/var/lib/lulzycast/filler}"
FMT_FILE="$FILLER_DIR/${CH}.format"

# Wall-clock seconds modulo the 33-bit PTS wrap (2^33 / 90 kHz): used as every
# output's timestamp origin, so all of them follow the same continuous clock.
ts_offset() { awk -v t="$(date +%s.%N)" 'BEGIN{w=8589934592/90000; printf "%.3f", t - int(t/w)*w}'; }

# Sample aspect ratio for <W> <H> shown as <aspect> ("16:9") -> "64/45" (reduced).
sar_for() {
  awk -v w="$1" -v h="$2" -v a="$3" 'function g(x,y){return y?g(y,x%y):x}
    BEGIN{split(a,r,":"); n=r[1]*h; d=r[2]*w; k=g(n,d); printf "%d/%d", n/k, d/k}'
}

# HbbTV red button (channels.json "hbbtv": true): the PMT gets an AIT stream (type 0x05
# + application_signalling_descriptor) and the AIT from epg_generator.py (<ch>_ait.xml,
# re-read live) is sent on AIT_PID. TVs with HbbTV then offer the red button app.
HBB_PMT=(); HBB_AIT=()
if [[ "${HBBTV:-0}" == 1 ]]; then
  HBB_PMT=(--patch-xml "${RUNTIME_DIR}/${CH}_hbbtv_pmt.xml")
  HBB_AIT=(-P inject --poll-files --pid "$AIT_PID" --bitrate 3000 --stuffing "${RUNTIME_DIR}/${CH}_ait.xml=1000")
fi

# BISS-1 (channels.json "biss_key"): outputs whose group is in BISS_GROUPS are
# scrambled (DVB-CSA2, fixed control word read from a root-only file, so it isn't in
# `ps`); video/audio/teletext only, PSI/SI and the AIT stay clear. Their SDT marks
# the service scrambled (<ch>_sdt_ca.xml).
BISS_FILE="${RUNTIME_DIR}/${CH}_biss.cw"

# One tsp SI + CBR chain: <muxrate> <control port> <multicast group> [scrambled 0|1],
# TS on stdin.
playout_tsp() {
  local sdt="${RUNTIME_DIR}/${CH}_sdt.xml" scr=()
  if [[ "${4:-0}" == 1 ]]; then
    sdt="${RUNTIME_DIR}/${CH}_sdt_ca.xml"
    scr=(-P scrambler --dvb-csa2 --cw-file "$BISS_FILE" "$SERVICE_ID")
  fi
  exec tsp \
    --realtime \
    --bitrate "$1" \
    --buffer-size-mb 1.0 \
    --initial-input-packets 1000 \
    --control-port "$2" \
    -I file \
    -P filter --negate --pid 16 --pid 17 --pid 18 --pid 20 --stuffing \
    -P pat --ts-id "$TS_ID" --nit 16 \
    -P inject --poll-files --pid 17 --bitrate 4000 --stuffing "${sdt}=500" \
    -P pmt --service "$SERVICE_ID" "${HBB_PMT[@]}" \
    "${HBB_AIT[@]}" \
    -P inject --poll-files --pid 16 --bitrate 3000 --stuffing "${RUNTIME_DIR}/${CH}_nit.xml=2000" \
    -P inject --poll-files --pid 20 --bitrate 1500 --stuffing "${RUNTIME_DIR}/tdt_tot.xml=5000" \
    -P timeref --system-synchronous \
    -P eitinject --actual-schedule --files "${RUNTIME_DIR}/eit_${CH}/*.xml" --time system --bitrate 150000 \
    -P inject --poll-files --pid "$PF_PID" --bitrate 8000 "${RUNTIME_DIR}/${CH}_pf.bin=500" \
    -P sections --pid 18 --pid "$PF_PID" --output-pid 18 --null-pid-reuse \
    "${scr[@]}" \
    -P pcradjust --bitrate "$1" \
    -P regulate --pcr-synchronous \
    -O ip --packet-burst 7 --enforce-burst --local-address 127.0.0.1 --ttl 1 "$3"
}

# PIDs by output stream index: 0 = video, then the audio track(s), then teletext
# (then the DVB subtitle track, which teletext.py sends beside it).
stream_ids() {  # <with teletext 0|1> <pid of each audio track...>
  local tt=$1 i=1; shift
  printf '%s\n' -streamid "0:${VIDEO_PID}"
  for pid in "$@"; do printf '%s\n' -streamid "${i}:${pid}"; i=$((i + 1)); done
  [[ "$tt" == 1 ]] && printf '%s\n' -streamid "${i}:${TT_PID}"
  [[ "$tt" == 1 && "${DVBSUB:-0}" == 1 ]] && printf '%s\n' -streamid "$((i + 1)):${DVBSUB_PID}"
  return 0
}

# ffmpeg output options apply per output, so they are repeated for each one.
MUX_ARGS=(
  -metadata:s:a "language=${AUDIO_LANG}"
  -mpegts_pmt_start_pid "$PMT_PID"
  -mpegts_transport_stream_id "$TS_ID"
  -mpegts_original_network_id "$ON_ID"
  -mpegts_service_id "$SERVICE_ID"
  -mpegts_service_type 0x01
  -metadata service_provider="$SERVICE_PROVIDER"
  -metadata service_name="$SERVICE_NAME"
  -max_muxing_queue_size 4096
  -f mpegts
  -muxdelay 0.4
  -muxpreload 0.4
  -pcr_period 35
  -mpegts_flags +resend_headers+pat_pmt_at_frames+system_b+initial_discontinuity
)

# Outputs: rate, control port (TCP for tsp; the same number on UDP 127.0.0.1 is
# the ffmpeg -> output stage hop) and multicast group.
if [[ -n "$AUDIO_TRACKS" ]]; then
  OUT_RATE=("$MUXRATE"); OUT_PORT=("$CONTROL_PORT"); OUT_GROUP=("$UDP_MCAST")
else
  OUT_RATE=("$MUXRATE"); OUT_PORT=("$CONTROL_PORT"); OUT_GROUP=("$UDP_MCAST")
  if [[ "$HTTP_ENABLED" == 1 ]]; then
    OUT_RATE+=("$HTTP_MUXRATE"); OUT_PORT+=("$HTTP_CONTROL_PORT"); OUT_GROUP+=("$HTTP_MCAST")
  fi
fi

# Level of an encoded audio track (channels.json mp2_gain_db / ac3_gain_db, dB):
# prints the -filter:a value, or nothing at 0 dB (the command line then stays as
# it was). Above 0 a limiter follows so the louder track cannot clip. AAC is
# copied from the source, so it has no level setting.
gain_af() {
  awk -v g="${1:-0}" 'BEGIN{ if (g+0 > 0) printf "volume=%sdB,alimiter=limit=0.95:level=false", g;
                            else if (g+0 < 0) printf "volume=%sdB", g }'
}

# ffmpeg output options for output <k> -> array OA. Input 0 = video + audio,
# input 1 = teletext (only when <with teletext> is 1).
build_out() {  # <k> <with teletext 0|1>
  local k=$1 tt=$2 t i=0 ttmap=() amap=() acodec=() apids=() sids=() f
  # teletext.py's PTS is 33-bit and wraps 26 h 30 min after it starts. ffmpeg
  # corrects neither that wrap nor jumps on this subtitle-only input, so without
  # this every teletext packet is clamped from then on (Non-monotonic DTS flood).
  # setts unwraps it: each PTS/DTS is moved by the multiple of 2^33 that puts it
  # nearest the previous output timestamp (a no-op except at the wrap).
  [[ "$tt" == 1 ]] && ttmap=(-map 1:0 $([[ "${DVBSUB:-0}" == 1 ]] && echo "-map 1:1") -c:s copy -bsf:s 'setts=pts=if(eq(PREV_OUTPTS\,NOPTS)\,PTS\,PTS+8589934592*round((PREV_OUTPTS-PTS)/8589934592)):dts=if(eq(PREV_OUTDTS\,NOPTS)\,DTS\,DTS+8589934592*round((PREV_OUTDTS-DTS)/8589934592))')
  if [[ -n "$AUDIO_TRACKS" ]]; then
    # every audio track from the same decoded source: shared timestamps, in sync
    local mp2codec="libtwolame"; [[ "$HTTP_ACODEC" == mp2 ]] && mp2codec=mp2
    for t in $AUDIO_TRACKS; do
      amap+=(-map 0:a:0)
      case "$t" in
        mp2) acodec+=(-c:a:$i "$mp2codec" -b:a:$i "$HTTP_ABITRATE" -ar:a:$i "$HTTP_ASAMPLERATE" -ac:a:$i 2)
             f="$(gain_af "$MP2_GAIN_DB")"; [[ -n "$f" ]] && acodec+=(-filter:a:$i "$f")
             apids+=("$AUDIO_PID") ;;
        ac3) acodec+=(-c:a:$i ac3 -b:a:$i "$AC3_BITRATE" -ar:a:$i "$HTTP_ASAMPLERATE" -ac:a:$i 2)
             f="$(gain_af "$AC3_GAIN_DB")"; [[ -n "$f" ]] && acodec+=(-filter:a:$i "$f")
             apids+=("$AC3_PID") ;;
        aac) if [[ "${SOURCE_AUDIO:-aac}" == aac ]]; then
               acodec+=(-c:a:$i copy -copyinkf:a:$i)   # source AAC untouched, see -copyinkf below
             else   # e.g. a TV channel from a tuner (MP2 / AC-3): make the AAC track
               acodec+=(-c:a:$i aac -b:a:$i 192k -ar:a:$i "$HTTP_ASAMPLERATE" -ac:a:$i 2)
             fi
             apids+=("$AAC_PID") ;;
        *) echo "lulzycast-ts@${CH}: unknown audio track '$t'" >&2; exit 1 ;;
      esac
      i=$((i + 1))
    done
    mapfile -t sids < <(stream_ids "$tt" "${apids[@]}")
    OA=(-map 0:v:0 "${amap[@]}" "${ttmap[@]}" -c:v copy "${VBSF[@]}" "${acodec[@]}"
        "${sids[@]}" "${MUX_ARGS[@]}" -muxrate "$MUXRATE")
  else
    mapfile -t sids < <(stream_ids "$tt" "$AUDIO_PID")
    if [[ "$k" == 0 ]]; then
      # SRT output: AAC passed through untouched. -copyinkf:a is REQUIRED for RTSP
      # sources (harmless otherwise): MediaMTX's RTSP AAC packets arrive without
      # the keyframe flag and a plain copy would drop them all (0 b/s audio).
      OA=(-map 0:v:0 -map 0:a:0 "${ttmap[@]}" -c:v copy "${VBSF[@]}" -c:a copy -copyinkf:a
          "${sids[@]}" "${MUX_ARGS[@]}" -muxrate "$MUXRATE")
    else
      # HTTP output: MPEG-1 Layer II audio for plain DVB set-top boxes
      f="$(gain_af "$MP2_GAIN_DB")"
      OA=(-map 0:v:0 -map 0:a:0 "${ttmap[@]}" -c:v copy "${VBSF[@]}"
          -c:a "$HTTP_ACODEC" -b:a "$HTTP_ABITRATE" -ar "$HTTP_ASAMPLERATE" -ac 2 ${f:+-filter:a "$f"}
          "${sids[@]}" "${MUX_ARGS[@]}" -muxrate "$HTTP_MUXRATE")
    fi
  fi
}

# ---------------------------------------------------------------- fault screen
# Encoded ONCE per source format (WxH, frame rate) into FILLER_DIR, from
# channels.json "fault_screen" (a video or an image), or black + silence.
# Looping it needs no video encoding; only the audio tracks are made as usual.
filler_master() {
  local fmt key src="${FAULT_SCREEN:-}"
  fmt="$(cat "$FMT_FILE" 2>/dev/null)" || return 1
  [[ -n "$fmt" ]] || return 1
  # "v2": bump when make_filler draws differently, so old screens are made again
  key="$(printf 'v2|%s|%s|%s|%s' "$src" "$(stat -c %Y "$src" 2>/dev/null || true)" "$fmt" "${ASPECT_RATIO:-}" | md5sum | cut -c1-12)"
  echo "$FILLER_DIR/${CH}_${key}.ts"
}

make_filler() {
  local out W H FPS PROF tmp vb in=() amap=() vf DW
  out="$(filler_master)" || { echo "make-filler: source format not known yet" >&2; return 1; }
  [[ -s "$out" ]] && return 0
  mkdir -p "$FILLER_DIR"
  exec 9>"$FILLER_DIR/.${CH}.lock"; flock -n 9 || return 0   # one encode at a time
  read -r W H FPS PROF SAR CODEC < "$FMT_FILE"
  SAR="${SAR:-1/1}"; [[ -n "${ASPECT_RATIO:-}" ]] && SAR="$(sar_for "$W" "$H" "$ASPECT_RATIO")"
  PROF="${PROF:-high}"; vb=4M; (( H <= 576 )) && vb=1500k
  if [[ -n "${FAULT_SCREEN:-}" && -r "$FAULT_SCREEN" ]]; then
    case "${FAULT_SCREEN,,}" in
      *.png|*.jpg|*.jpeg|*.bmp|*.webp) in=(-loop 1 -t 5 -i "$FAULT_SCREEN") ;;
      *) in=(-i "$FAULT_SCREEN") ;;
    esac
    if [[ -n "$(ffprobe -v error -select_streams a -show_entries stream=index -of csv=p=0 "$FAULT_SCREEN" 2>/dev/null)" ]]; then
      amap=(-map 0:a:0)
    else
      in+=(-f lavfi -i "anullsrc=r=48000:cl=stereo"); amap=(-map 1:a:0 -shortest)
    fi
  else
    in=(-f lavfi -i "color=c=black:s=${W}x${H}:r=${FPS}:d=5" -f lavfi -i "anullsrc=r=48000:cl=stereo")
    amap=(-map 1:a:0 -shortest)
  fi
  # fit the picture by its displayed shape, not its pixel count: SD 16:9 is 720x576
  # with wide pixels (shown as 1024x576), so fit into DWxH, then squeeze to WxH
  DW="$(awk -v w="$W" -v s="$SAR" 'BEGIN{split(s,r,"/"); x=int(w*r[1]/(r[2]?r[2]:1)+0.5); print x+x%2}')"
  vf="scale=trunc(iw*sar/2)*2:ih,setsar=1,scale=${DW}:${H}:force_original_aspect_ratio=decrease,pad=${DW}:${H}:(ow-iw)/2:(oh-ih)/2,scale=${W}:${H},setsar=${SAR},fps=${FPS},format=yuv420p"
  # same codec as the channel: MPEG-2 sources (SD set-top boxes) get an MPEG-2
  # fault screen, interlaced when SD; everything else H.264
  local venc
  if [[ "${CODEC:-}" == mpeg2video ]]; then
    venc=(-c:v mpeg2video -b:v "$vb" -maxrate "$vb" -bufsize "$vb")
    (( H <= 576 )) && venc+=(-flags +ilme+ildct -top 1)
  else
    venc=(-c:v libx264 -preset veryfast -profile:v "$PROF" -b:v "$vb" -maxrate "$vb" -bufsize "$vb")
  fi
  mkdir -p "$FILLER_DIR"; tmp="${out%.ts}.tmp.ts"
  if nice -n 15 ffmpeg -nostdin -hide_banner -loglevel error -y "${in[@]}" -map 0:v:0 "${amap[@]}" \
       -vf "$vf" "${venc[@]}" \
       -g "$(awk -v f="$FPS" 'BEGIN{split(f,a,"/"); printf "%d", a[1]/(a[2]?a[2]:1)}')" -threads 1 \
       -c:a aac -b:a 192k -ar 48000 -ac 2 -f mpegts "$tmp"; then
    mv -f "$tmp" "$out"
    # only this channel's screens: <ch>_<12 hex>.ts (music_* would also match music_sd_*)
    find "$FILLER_DIR" -maxdepth 1 -name "${CH}_????????????.ts" ! -path "$out" -delete
    echo "lulzycast-ts@${CH}: fault screen ready for ${W}x${H} ${FPS}: $out" >&2
  else
    rm -f "$tmp"; echo "lulzycast-ts@${CH}: fault screen encode failed" >&2; return 1
  fi
}

# tsswitch input 1 for output <k>: the fault screen, looped in real time.
run_filler() {
  local k=$1 m
  until m="$(filler_master 2>/dev/null)" && [[ -s "$m" ]]; do
    # the fault screen for the current format/file is not made yet: start making
    # it, and meanwhile use the previous one if there is one
    setsid -f "$BIN_DIR/run_channel.sh" "$CH" make-filler >/dev/null 2>&1 </dev/null
    m="$(ls -t "$FILLER_DIR/${CH}_"????????????.ts 2>/dev/null | head -1)"
    [[ -n "$m" ]] && break
    sleep 5
  done
  build_out "$k" 0
  # -tables_version 1: the playout's tables are version 0, so every switch between
  # the two changes the PAT/PMT version and receivers (and tsp's pmt plugin) re-read
  # them. With equal versions the first PMT seen would stay in force: wrong video
  # stream type, teletext missing.
  exec ffmpeg -nostdin -hide_banner -loglevel error -re -stream_loop -1 -i "$m" \
    "${OA[@]}" -tables_version 1 -output_ts_offset "$(ts_offset)" pipe:1
}

case "$MODE" in
  filler)      run_filler "${3:?output index}"; exit ;;
  make-filler) make_filler; exit ;;
  run) ;;
  *) echo "unknown mode $MODE" >&2; exit 2 ;;
esac

# ---------------------------------------------------------------- playout
# SI/EIT files must exist before tsp starts (normally done by ExecStartPre).
if [[ ! -f "${RUNTIME_DIR}/${CH}_nit.xml" || ! -f "${RUNTIME_DIR}/${CH}_sdt.xml" || ! -f "${RUNTIME_DIR}/tdt_tot.xml" \
      || ( "${HBBTV:-0}" == 1 && ! -f "${RUNTIME_DIR}/${CH}_ait.xml" ) \
      || ( -n "${BISS_GROUPS:-}" && ! -f "${RUNTIME_DIR}/${CH}_sdt_ca.xml" ) \
      || ! -f "${RUNTIME_DIR}/eit_${CH}/schedule.xml" || ! -f "${RUNTIME_DIR}/${CH}_pf.bin" ]]; then
  /usr/bin/python3 "$BIN_DIR/epg_generator.py"
fi

if [[ "${HBBTV:-0}" == 1 ]]; then
  cat > "${RUNTIME_DIR}/${CH}_hbbtv_pmt.xml" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<tsduck>
  <PMT>
    <component x-node="add" elementary_PID="${AIT_PID}" stream_type="0x05">
      <application_signalling_descriptor>
        <application application_type="0x0010" AIT_version_number="0"/>
      </application_signalling_descriptor>
    </component>
  </PMT>
</tsduck>
EOF
fi

# Tells lulzycastctl apply this playout takes its name from the SDT file (renames
# need no restart). Holds the playout's PID, so a stale file counts for nothing.
echo $$ > "${RUNTIME_DIR}/${CH}_sdt.live"

cleanup() {
  trap - TERM INT EXIT
  kill 0 2>/dev/null || true
}
trap cleanup TERM INT EXIT

if [[ -n "${BISS_GROUPS:-}" ]]; then
  (umask 077; printf '%s\n' "$BISS_CW" > "$BISS_FILE")
else
  rm -f "$BISS_FILE"
fi

# Output stage, one per output, started once.
OUT_PIDS=()
for k in "${!OUT_PORT[@]}"; do
  SW=(--infinite --primary-input 0 --receive-timeout "$FILLER_TIMEOUT_MS")
  [[ "$k" == 0 ]] && SW+=(--event-command "/usr/bin/python3 $BIN_DIR/monitor.py --filler-event" --event-user-data "$CH")
  tsswitch "${SW[@]}" \
      -I ip --buffer-size 4194304 --local-address 127.0.0.1 "${OUT_PORT[$k]}" \
      -I fork "$(printf '%q ' "$BIN_DIR/run_channel.sh" "$CH" filler "$k")" \
      -O file \
    | playout_tsp "${OUT_RATE[$k]}" "${OUT_PORT[$k]}" "${OUT_GROUP[$k]}" \
        "$([[ " ${BISS_GROUPS:-} " == *" ${OUT_GROUP[$k]} "* ]] && echo 1 || echo 0)" &
  OUT_PIDS+=($!)
done

# Failover (channels.json "backup_sources"): use the first source that answers.
# While on a backup, the main source is checked every 15 s and the loop restarts
# onto it when it is back. Every change of source is alerted.
# How to open a source. Prints one word:
#   live        srt/rtsp/rtmp/udp/rtp URL, or a live HTTP stream (HLS etc.): read as it comes
#   vod         a finite file over HTTP(S): looped in real time like a local file
#   file        a local file (or file:/path): looped in real time from a random start
#   ytdlp       a YouTube page (or ytdlp:<url>): yt-dlp finds the live HLS URL, ffmpeg reads it.
#               YouTube often asks servers to sign in: put a browser cookies.txt export in
#               $COOKIES_FILE. The URL expires after some hours; the loop then re-resolves it.
#   streamlink  another web page streamlink knows (Twitch, Dailymotion, Kick, ...) or
#               streamlink:<url>, piped through streamlink
# "#quality" at the end picks the quality: streamlink names (720p, best) or a yt-dlp height (720).
COOKIES_FILE="${COOKIES_FILE:-/etc/lulzycast/cookies.txt}"
src_kind() {
  case "$1" in
    streamlink:*) echo streamlink ;;
    ytdlp:*) echo ytdlp ;;
    https://www.youtube.com/*|https://youtube.com/*|https://m.youtube.com/*|https://youtu.be/*)
      echo ytdlp ;;
    srt://*|rtsp://*|rtsps://*|rtmp://*|rtmps://*|rtmpt://*|udp://*|rtp://*) echo live ;;
    http://*|https://*)
      local path="${1%%[?#]*}"
      case "${path,,}" in
        *.m3u8|*.ts|*.mpd|*.flv) echo live; return ;;
        *.mp4|*.mkv|*.mov|*.m4v|*.webm|*.avi|*.mpg|*.mpeg) echo vod; return ;;
      esac
      if command -v streamlink >/dev/null && streamlink --can-handle-url-no-redirect "${1%%#*}" >/dev/null 2>&1; then
        echo streamlink
      else
        echo live   # unknown HTTP: ffmpeg works it out (HLS playlists without .m3u8, TS over HTTP, ...)
      fi ;;
    *) echo file ;;
  esac
}
sl_url()     { local u="${1#streamlink:}"; u="${u#ytdlp:}"; echo "${u%%#*}"; }
sl_quality() { local u="${1#streamlink:}"; [[ "$u" == *#* ]] && echo "${u##*#}" || echo best; }
# YouTube page -> HLS URL (empty when not live / refused).
ytdlp_url() {
  local q f a=(--no-warnings --js-runtimes quickjs)
  q="$(sl_quality "$1")"; q="${q%p}"
  if [[ "$q" =~ ^[0-9]+$ ]]; then f="best[protocol^=m3u8][height<=$q]/best[height<=$q]"; else f="best[protocol^=m3u8]/best"; fi
  [[ -r "$COOKIES_FILE" ]] && a+=(--cookies "$COOKIES_FILE")
  timeout 60 yt-dlp "${a[@]}" -f "$f" -g "$(sl_url "$1")" 2>/dev/null | head -1
}
# HLS playlist with several qualities -> URL of the best one (or "#720p" etc.); ffmpeg
# would otherwise take whichever variant is listed first. Unchanged without streamlink.
hls_pick() {
  local u="${1%%#*}" v
  case "${u%%\?*}" in *.m3u8|*.M3U8) ;; *) echo "$u"; return ;; esac
  command -v streamlink >/dev/null || { echo "$u"; return; }
  v="$(timeout 20 streamlink --loglevel none --stream-url "hls://$u" "$(sl_quality "$1")" 2>/dev/null | head -1)"
  [[ "$v" == http* ]] && echo "$v" || echo "$u"
}
# Input options for ffprobe/ffmpeg: give up after N s without data.
net_args() {
  case "$1" in
    rtsp://*|rtsps://*) echo "-rtsp_transport tcp -timeout ${2}000000" ;;
    file:*|/*) ;;
    *) echo "-rw_timeout ${2}000000" ;;
  esac
}
# Something ffprobe can read (resolves streamlink pages to their stream URL).
probe_target() {
  case "$(src_kind "$1")" in
    streamlink) timeout 25 streamlink --loglevel none --stream-url "$(sl_url "$1")" "$(sl_quality "$1")" 2>/dev/null | head -1 ;;
    ytdlp) ytdlp_url "$1" ;;
    live|vod) hls_pick "$1" ;;
    *) echo "${1#file:}" ;;
  esac
}
probe_src() {
  local t; t="$(probe_target "$1")"; [[ -n "$t" ]] || return 1
  case "$t" in
    /*) [[ -r "$t" ]] ;;
    *)  # shellcheck disable=SC2046
        timeout 12 ffprobe -v error $(net_args "$t" 8) -show_entries stream=codec_type -of csv=p=0 "$t" 2>/dev/null | grep -q video ;;
  esac
}
# Video format of a source -> "W H fps profile" (for the fault screen).
probe_fmt() {
  local t; t="$(probe_target "$1")"; [[ -n "$t" ]] || return 0
  # shellcheck disable=SC2046
  timeout 12 ffprobe -v error $(net_args "$t" 5) -select_streams v:0 \
    -show_entries stream=codec_name,width,height,r_frame_rate,profile,sample_aspect_ratio \
    -of default=nw=1 "$t" 2>/dev/null \
    | awk -F= '{v[$1]=$2} END{p=tolower(v["profile"]); if (p!="main" && p!="high") p="high";
                s=v["sample_aspect_ratio"]; if (s=="" || s=="N/A" || s=="0:1") s="1:1"; sub(":", "/", s);
                if (v["width"]>0) print v["width"], v["height"], v["r_frame_rate"], p, s, v["codec_name"]}'
}


SOURCES=("$SOURCE" $BACKUP_SOURCES)
STATE_FILE="${RUNTIME_DIR}/${CH}_source"
set +e
while true; do
  STARTED=$SECONDS
  ACTIVE=0
  if (( ${#SOURCES[@]} > 1 )); then
    ACTIVE=""
    for i in "${!SOURCES[@]}"; do
      if probe_src "${SOURCES[$i]}"; then ACTIVE=$i; break; fi
    done
    if [[ -n "$ACTIVE" ]]; then
      PREV="$(cat "$STATE_FILE" 2>/dev/null || echo 0)"
      [[ "$PREV" != "$ACTIVE" ]] && /usr/bin/python3 "$BIN_DIR/monitor.py" --switch-event newinput "$PREV" "$ACTIVE" "$CH" &
      echo "$ACTIVE" > "$STATE_FILE"
    else
      ACTIVE=0   # nothing answers: try the main source, the loop retries
    fi
  fi
  SRC="${SOURCES[$ACTIVE]}"
  echo "lulzycast-ts@${CH}: using source $ACTIVE: $SRC" >&2

  # Learn the source format and (re)make the fault screen if needed, in the background.
  # channels.json "source_one_connection": the source line takes one viewer at a time,
  # so never open it beside the player: learn the format only once (the first start,
  # before the player connects) and keep it.
  learn_fmt() {
    local f; f="$(probe_fmt "$SRC")"
    if [[ -n "$f" ]]; then
      mkdir -p "$FILLER_DIR"
      [[ "$(cat "$FMT_FILE" 2>/dev/null)" == "$f" ]] || echo "$f" > "$FMT_FILE"
      m="$(filler_master)" && [[ ! -s "$m" ]] && "$@"
    fi
    return 0
  }
  if [[ "${SOURCE_ONE_CONN:-0}" == 1 ]]; then
    # in the foreground, so the fault screen encode is sent off on its own
    [[ -s "$FMT_FILE" ]] || learn_fmt setsid -f "$BIN_DIR/run_channel.sh" "$CH" make-filler
  else
    learn_fmt "$BIN_DIR/run_channel.sh" "$CH" make-filler &
  fi

  # Open the source (see src_kind). Network sources give up after 10 s without data;
  # files (local or over HTTP) are looped in real time from a random start.
  KIND="$(src_kind "$SRC")"
  IN="$SRC"; SRC_ARGS=(); SL=()
  if [[ "$KIND" == ytdlp ]]; then
    IN="$(ytdlp_url "$SRC")"; KIND=live
    if [[ -z "$IN" ]]; then
      echo "lulzycast-ts@${CH}: yt-dlp found no live stream (offline, or YouTube wants a sign-in: see cookies.txt)" >&2
      sleep 10; continue
    fi
  elif [[ ( "$KIND" == live || "$KIND" == vod ) && "$SRC" == http* ]]; then
    IN="$(hls_pick "$SRC")"
  fi
  if [[ "$KIND" == live && "$IN" == http* && "${SOURCE_ONE_CONN:-0}" != 1 ]]; then
    # a finite file over HTTP (e.g. .ts or HLS VOD) must be paced and looped
    # shellcheck disable=SC2046
    d="$(timeout 15 ffprobe -v error $(net_args "$IN" 8) -show_entries format=duration -of csv=p=0 "$IN" 2>/dev/null | cut -d. -f1)"
    [[ "$d" =~ ^[0-9]+$ && "$d" -gt 0 ]] && KIND=vod
  fi
  echo "lulzycast-ts@${CH}: source type $KIND" >&2
  case "$KIND" in
    live) read -ra SRC_ARGS <<< "$(net_args "$IN" 10)"
          # channels.json "source_realtime": read at the stream's own speed (-re), for
          # sources that send a burst on connect or arrive faster than real time
          [[ "${SOURCE_REALTIME:-0}" == 1 ]] && SRC_ARGS=(-re "${SRC_ARGS[@]}") ;;
    streamlink)
      IN="pipe:0"
      # HLS chunks arrive in bursts (e.g. 6 s of video, then nothing for 6 s): -re reads them
      # at playback speed, or the fault screen and the stall watchdog cut in between chunks
      SRC_ARGS=(-re)
      SL=(streamlink --stdout --loglevel warning --stream-segment-timeout 10 --stream-timeout 20
          --retry-open 2 "$(sl_url "$SRC")" "$(sl_quality "$SRC")") ;;
    vod|file)
      [[ "$KIND" == file ]] && IN="${SRC#file:}"
      # shellcheck disable=SC2046
      DUR="$(timeout 15 ffprobe -v error $(net_args "$IN" 8) -show_entries format=duration -of csv=p=0 "$IN" 2>/dev/null | cut -d. -f1)"
      START=0
      [[ "$DUR" =~ ^[0-9]+$ && "$DUR" -gt 120 ]] && START=$(( (RANDOM * 32768 + RANDOM) % (DUR - 60) ))
      SRC_ARGS=(-re -stream_loop -1 -ss "$START")
      [[ "$KIND" == vod ]] && SRC_ARGS=(-rw_timeout 10000000 "${SRC_ARGS[@]}") ;;
  esac

  ITER_PIDS=()
  # Optional teletext: teletext.py turns the T42 file into a small real-time TS
  # that ffmpeg reads as input 1, so the teletext PES get PTS in step with the
  # video and ffmpeg writes the teletext_descriptor into the PMT.
  TT_INPUT=(); TT=0; CC_OUT=()
  if [[ "$TT_ENABLED" == 1 ]]; then
    TT=1
    TT_FIFO="${RUNTIME_DIR}/${CH}_teletext.fifo"
    rm -f "$TT_FIFO"; mkfifo -m 600 "$TT_FIFO"
    TT_ARGS=(--pid "$TT_PID" --language "$TT_LANG" --output "$TT_FIFO")
    [[ -n "$TT_TZ" ]] && TT_ARGS+=(--timezone "$TT_TZ")
    [[ "$TT_CLOCK" == 1 ]] || TT_ARGS+=(--no-clock)
    # pages from the T42 file, then the daily guide pages rendered by epg_generator.py
    TT_SRC=()
    [[ "${TT_PAGES:-1}" == 1 ]] && TT_SRC=("$TT_FILE" "${RUNTIME_DIR}/teletext_guide.t42")
    # live subtitle page: schedule written by lulzycast-web when the OBS script sends a file
    [[ "${SUBTITLES:-0}" == 1 ]] && TT_ARGS+=(--subtitles "${RUNTIME_DIR}/${CH}_subtitles.json" --subtitle-page "${SUBTITLE_PAGE:-888}")
    # ... or by cc_subs.py, from the closed captions in the source's own video. It gets a
    # copy of the video over UDP (never blocks ffmpeg), see CC_OUT below.
    if [[ "${SUBTITLES:-0}" == 1 && "${SUBTITLES_CC:-0}" == 1 ]]; then
      /usr/bin/python3 "$BIN_DIR/cc_subs.py" --udp "$((CONTROL_PORT + 5))" --output "${RUNTIME_DIR}/${CH}_subtitles.json" &
      ITER_PIDS+=($!)
      CC_OUT=(-map 0:v:0 -c:v copy -f mpegts "udp://127.0.0.1:$((CONTROL_PORT + 5))?pkt_size=1316")
    fi
    # DVB subtitle track: drawn with Pillow; without it teletext.py has no second stream,
    # so ffmpeg must not map one
    if [[ "${SUBTITLES:-0}" == 1 && "${DVBSUB:-0}" == 1 ]]; then
      if /usr/bin/python3 -c "import PIL" 2>/dev/null; then
        TT_ARGS+=(--dvbsub-pid "$DVBSUB_PID" --dvbsub-format "$FMT_FILE")
        # translations ("de:ger pl:pol"): more languages on the same DVB track, each read
        # from its own schedule (<ch>_subtitles.<code>.json, written by lulzycast-web)
        for lp in ${SUBTITLE_LANGS:-}; do
          TT_ARGS+=(--subtitle-lang "${lp#*:}=${RUNTIME_DIR}/${CH}_subtitles.${lp%%:*}.json")
        done
      else
        echo "lulzycast-ts@${CH}: no DVB subtitle track: python3-pil is not installed" >&2; DVBSUB=0
      fi
    fi
    /usr/bin/python3 "$BIN_DIR/teletext.py" "${TT_SRC[@]}" "${TT_ARGS[@]}" &
    ITER_PIDS+=($!)
    TT_INPUT=(-thread_queue_size 1024 -probesize 65536 -analyzeduration 500000 -f mpegts -i "file:$TT_FIFO")
  fi

  PROG_FIFO="${RUNTIME_DIR}/${CH}_progress.fifo"
  rm -f "$PROG_FIFO"; mkfifo -m 600 "$PROG_FIFO"
  # channels.json "aspect_ratio": rewrite the aspect ratio inside the video stream
  # (H.264/HEVC SAR, MPEG-2 DAR) while copying it. MPEG-TS has no container-level
  # aspect ratio: receivers read it from the video, so a source that signals the
  # wrong one (e.g. 720x576 16:9 sent as 16:11 = 4:3) is fixed here. No re-encode.
  VBSF=()
  if [[ -n "$ASPECT_RATIO" ]]; then
    F="$(cat "$FMT_FILE" 2>/dev/null)"; [[ -n "$F" || "${SOURCE_ONE_CONN:-0}" == 1 ]] || F="$(probe_fmt "$SRC")"
    read -r FW FH _ _ _ FCODEC <<< "$F"
    if [[ "${FW:-0}" -gt 0 ]]; then
      case "${FCODEC:-h264}" in
        h264)       VBSF=(-bsf:v "h264_metadata=sample_aspect_ratio=$(sar_for "$FW" "$FH" "$ASPECT_RATIO")") ;;
        hevc)       VBSF=(-bsf:v "hevc_metadata=sample_aspect_ratio=$(sar_for "$FW" "$FH" "$ASPECT_RATIO")") ;;
        mpeg2video) VBSF=(-bsf:v "mpeg2_metadata=display_aspect_ratio=${ASPECT_RATIO/:/\/}") ;;
      esac
      echo "lulzycast-ts@${CH}: aspect ratio ${ASPECT_RATIO} (${VBSF[1]:-unsupported codec ${FCODEC}})" >&2
    fi
  fi
  OUTS=()
  OFFSET="$(ts_offset)"
  for k in "${!OUT_PORT[@]}"; do
    build_out "$k" "$TT"
    OUTS+=("${OA[@]}" -output_ts_offset "$OFFSET" "udp://127.0.0.1:${OUT_PORT[$k]}?pkt_size=1316&buffer_size=4194304")
  done
  OUTS+=("${CC_OUT[@]}")
  # ffmpeg 6.x leaves frame= out of -progress when the video is copied. This extra
  # output (one "0, dts, pts, ..." line per video packet, video only) feeds the stall
  # watchdog below instead; it works on every ffmpeg version.
  OUTS+=(-map 0:v:0 -c:v copy -f framecrc -flush_packets 1 "file:$PROG_FIFO")
  FF=(ffmpeg -nostdin -y -hide_banner -loglevel warning
    -progress "file:$PROG_FIFO" -stats_period 1
    -fflags +discardcorrupt+genpts -thread_queue_size 4096
    "${SRC_ARGS[@]}" -i "$IN" "${TT_INPUT[@]}" "${OUTS[@]}")
  if (( ${#SL[@]} )); then
    ( "${SL[@]}" | "${FF[@]}" ) &   # stopped with its children (pkill -P) like the rest
  else
    "${FF[@]}" &
  fi
  ITER_PIDS+=($!)

  # Stall watchdog: ffmpeg reports its video frame count every second. If it stops
  # rising for 5 s (20 s at start-up), restart the loop (and move to a backup source
  # if there is one). ffmpeg does not exit by itself when the video source dies
  # while the teletext input still runs.
  ( last=-1; t=$SECONDS; grace=20
    while true; do
      if read -r -t 2 line; then
        if [[ "$line" == frame=* || "$line" == "0,"* ]]; then
          f="${line#frame=}"
          if [[ "$f" != "$last" ]]; then last="$f"; t=$SECONDS; grace=5; fi
        fi
      elif (( $? <= 128 )); then
        sleep 1            # EOF (ffmpeg gone): don't spin
      fi
      if (( SECONDS - t > grace )); then
        echo "lulzycast-ts@${CH}: no video from the source for ${grace} s, restarting the input" >&2; exit 0
      fi
    done ) <"$PROG_FIFO" &
  ITER_PIDS+=($!)

  # On a backup source: watch the main source and switch back when it is back.
  if (( ACTIVE > 0 )); then
    # web pages (yt-dlp/streamlink) cost CPU and YouTube dislikes frequent visits: every 2 min
    every=15; case "$(src_kind "${SOURCES[0]}")" in ytdlp|streamlink) every=120 ;; esac
    ( while sleep "$every"; do
        if probe_src "${SOURCES[0]}"; then
          echo "lulzycast-ts@${CH}: main source is back, switching" >&2; exit 0
        fi
      done ) &
    ITER_PIDS+=($!)
  fi

  wait -n "${ITER_PIDS[@]}" "${OUT_PIDS[@]}"
  for p in "${OUT_PIDS[@]}"; do
    if ! kill -0 "$p" 2>/dev/null; then
      echo "lulzycast-ts@${CH}: output stage exited, restarting the channel" >&2; exit 1
    fi
  done
  for p in "${ITER_PIDS[@]}"; do pkill -P "$p" 2>/dev/null; kill "$p" 2>/dev/null; done
  for p in "${ITER_PIDS[@]}"; do wait "$p" 2>/dev/null; done
  (( SECONDS - STARTED < 10 )) && sleep 3   # source refusing: don't hammer it
done
