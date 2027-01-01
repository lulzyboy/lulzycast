#!/usr/bin/env bash
# Install or upgrade the Lulzycast pipeline (MPEG-TS playout, SRT
# operator outputs, HTTP-TS via nginx). Safe to re-run.
#
#   sudo ./install.sh                      # fresh install: then edit config, run `lulzycastctl apply`
#   sudo ./install.sh --config my.json     # install with a prepared channels.json and start
#   sudo ./install.sh --no-apply           # install/upgrade files only, touch no services
set -euo pipefail

SRC="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
PREFIX=/opt/lulzycast
ETC=/etc/lulzycast
CONFIG="$ETC/channels.json"
TSDUCK_VERSION="3.43-4549"
NEW_CONFIG=""
DO_APPLY=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) NEW_CONFIG="$(readlink -f "$2")"; shift 2 ;;
    --no-apply) DO_APPLY=0; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
die() { printf '\033[31mERROR: %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root"
[[ "$(dpkg --print-architecture)" == amd64 ]] || die "only amd64 is supported"
. /etc/os-release
echo "Lulzycast $(cat "$SRC/VERSION") on ${PRETTY_NAME}"
[[ -z "$NEW_CONFIG" || -f "$NEW_CONFIG" ]] || die "config file not found: $NEW_CONFIG"

export DEBIAN_FRONTEND=noninteractive
APT_UPDATED=0
apt_install() {
  if [[ $APT_UPDATED == 0 ]]; then apt-get update -qq; APT_UPDATED=1; fi
  apt-get install -y -qq --no-install-recommends "$@"
}

# ---------------------------------------------------------------- dependencies
say "Dependencies"
need=()
command -v python3 >/dev/null || need+=(python3)
command -v ffmpeg  >/dev/null || need+=(ffmpeg)
# country lookups for geoblocking on the shared SRT port (small; unused until you geoblock)
python3 -c "import maxminddb" 2>/dev/null || need+=(python3-maxminddb)
# DVB subtitle track for subtitles from OBS: text drawn with Pillow in DejaVu Sans
python3 -c "import PIL" 2>/dev/null || need+=(python3-pil)
[[ -f /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf ]] || need+=(fonts-dejavu-core)
[[ ${#need[@]} -eq 0 ]] || apt_install "${need[@]}"
# (outputs captured first: with pipefail, "grep -q" closing the pipe early fails the check)
encoders="$(ffmpeg -hide_banner -encoders 2>/dev/null || true)"
[[ "$encoders" == *libtwolame* ]] \
  || die "this ffmpeg has no libtwolame encoder (needed for MP2 audio on HTTP-TS); install a distro ffmpeg build"

# Any TSDuck >= $TSDUCK_VERSION is accepted (packaged or built from source);
# the bundled .deb is only used when it is missing or older.
tsp_version() { tsp --version 2>&1 | grep -oE 'version [0-9]+\.[0-9]+(-[0-9]+)?' | cut -d' ' -f2 || true; }
have_tsp="$(command -v tsp >/dev/null && tsp_version || true)"
if [[ -z "$have_tsp" ]] || ! dpkg --compare-versions "$have_tsp" ge "$TSDUCK_VERSION"; then
  if [[ -n "$have_tsp" ]]; then
    echo "found TSDuck $have_tsp ($(command -v tsp)), need >= $TSDUCK_VERSION"
  elif command -v tsp >/dev/null; then
    die "tsp found at $(command -v tsp) but 'tsp --version' gave no version: $(tsp --version 2>&1 | head -1)"
  fi
  case "${ID}${VERSION_ID%%.*}" in
    debian13) deb="tsduck_${TSDUCK_VERSION}.debian13_amd64.deb" ;;
    ubuntu24) deb="tsduck_${TSDUCK_VERSION}.ubuntu24_amd64.deb" ;;
    ubuntu25) deb="tsduck_${TSDUCK_VERSION}.ubuntu25_amd64.deb" ;;
    *) die "no TSDuck ${TSDUCK_VERSION} package for ${PRETTY_NAME}; install TSDuck >= ${TSDUCK_VERSION} manually (https://tsduck.io), make sure 'tsp' is on root's PATH, and re-run" ;;
  esac
  if [[ ! -f "$SRC/debs/$deb" ]]; then
    echo "downloading $deb"
    mkdir -p "$SRC/debs"
    curl -fsSL -o "$SRC/debs/$deb" "https://github.com/tsduck/tsduck/releases/download/v${TSDUCK_VERSION}/$deb" \
      || die "could not download $deb"
  fi
  if [[ $APT_UPDATED == 0 ]]; then apt-get update -qq; APT_UPDATED=1; fi
  apt-get install -y -qq "$SRC/debs/$deb"
fi
echo "tsduck $(tsp_version), $(ffmpeg -version | head -1 | cut -d' ' -f1-3), python $(python3 -V | cut -d' ' -f2)"

# ---------------------------------------------------------------- files
say "Installing to $PREFIX"
# Fingerprints of what each service runs, to restart only what an upgrade changed.
B="$PREFIX/bin"; U=/etc/systemd/system
fp() { (cat "$@" 2>/dev/null || true) | sha256sum; }
fingerprints() {
  echo "playout=$(fp "$B/run_channel.sh" "$B/run_srt.sh" "$B/teletext.py" "$B/cc_subs.py" "$U/lulzycast-ts@.service" "$U/lulzycast-srt@.service")"
  echo "epg=$(fp "$B/epg_generator.py" "$B/redbutton.py" "$B"/web/redbutton/* "$U/lulzycast-epg.service")"
  echo "fetch=$(fp "$B/fetcher.py" "$U/lulzycast-fetch.service")"
  echo "relay=$(fp "$B/UdpServer" "$B/run_udphttp.sh" "$U/lulzycast-udphttp.service")"
  echo "srtshared=$(fp "$B/srt_server.py" "$U/lulzycast-srt-shared.service")"
  echo "mux=$(fp "$B/run_mux.sh" "$U/lulzycast-mux@.service")"
  echo "muxd=$(fp "$B/muxd.py" "$U/lulzycast-muxd.service")"
  echo "monitor=$(fp "$B/monitor.py" "$U/lulzycast-monitor.service")"
  echo "web=$(fp "$B/webui.py" "$B/viewers.py" "$B/lulzycastctl" "$B/web/index.html" "$B/web/app.js" "$B/web/app.css" "$U/lulzycast-web.service")"
}
declare -A before after
while IFS='=' read -r k v; do before[$k]="$v"; done < <(fingerprints)
install -d -m 755 "$PREFIX/bin" "$ETC" /var/lib/lulzycast /etc/nginx/snippets
install -m 755 "$SRC"/bin/run_channel.sh "$SRC"/bin/run_srt.sh "$SRC"/bin/run_udphttp.sh "$SRC"/bin/run_mux.sh \
               "$SRC"/bin/epg_generator.py "$SRC"/bin/redbutton.py "$SRC"/bin/viewers.py "$SRC"/bin/fetcher.py "$SRC"/bin/teletext.py "$SRC"/bin/cc_subs.py "$SRC"/bin/srt_server.py \
               "$SRC"/bin/muxd.py "$SRC"/bin/monitor.py "$SRC"/bin/webui.py \
               "$SRC"/bin/lulzycastctl "$PREFIX/bin/"
install -d -m 755 "$PREFIX/bin/web"
install -m 644 "$SRC"/bin/web/index.html "$SRC"/bin/web/app.js "$SRC"/bin/web/app.css "$PREFIX/bin/web/"
install -d -m 755 "$PREFIX/bin/web/subtitles"
install -m 644 "$SRC"/bin/web/subtitles/lulzycast-subtitles.js "$PREFIX/bin/web/subtitles/"
install -d -m 755 "$PREFIX/bin/web/redbutton"
install -m 644 "$SRC"/bin/web/redbutton/index.html "$SRC"/bin/web/redbutton/app.js "$SRC"/bin/web/redbutton/app.css \
               "$PREFIX/bin/web/redbutton/"
install -m 644 "$SRC/README.md" "$SRC/TELETEXT.md" "$SRC/VERSION" "$PREFIX/"
[[ -f "$SRC/TUTORIAL.md" ]] && install -m 644 "$SRC/TUTORIAL.md" "$PREFIX/"
install -d -m 755 "$PREFIX/obs"
install -m 644 "$SRC/obs/lulzycast_subtitles.lua" "$PREFIX/obs/"
install -m 644 "$SRC/config/channels.json.example" "$ETC/channels.json.example"
# Teletext page(s): installed once, then yours to edit (re-read live, no restart needed)
[[ -f "$ETC/teletext.t42" ]] || install -m 644 "$SRC/config/teletext.example.t42" "$ETC/teletext.t42"
ln -sf "$PREFIX/bin/lulzycastctl" /usr/local/bin/lulzycastctl

# UdpServer (multicast -> HTTP relay): prebuilt binary if it runs here, else build.
tmpbin="$(mktemp)"
cp "$SRC/udpserver/UdpServer.debian13-amd64" "$tmpbin"; chmod 755 "$tmpbin"
udp_ok() { local h; h="$("$tmpbin" --help 2>&1 || true)"; [[ "$h" == *mcast-iface* ]]; }  # --help exits 1
if ! udp_ok; then
  apt_install libboost-program-options1.83.0 >/dev/null 2>&1 || true
fi
if udp_ok; then
  install -m 755 "$tmpbin" "$PREFIX/bin/UdpServer"
  echo "UdpServer: prebuilt binary"
else
  echo "UdpServer: building from source"
  apt_install g++ libboost-dev libboost-system-dev libboost-program-options-dev
  g++ -std=c++17 -O2 -o "$PREFIX/bin/UdpServer" "$SRC/udpserver/main.cpp" \
      -lboost_system -lboost_program_options -lpthread
fi
rm -f "$tmpbin"
install -m 644 "$SRC/sysctl/90-lulzycast-udp.conf" /etc/sysctl.d/
sysctl -q -p /etc/sysctl.d/90-lulzycast-udp.conf

install -m 644 "$SRC"/systemd/* /etc/systemd/system/
systemctl daemon-reload
systemctl enable --quiet lulzycast.target
# Tuners moved to lulzytuner (https://github.com/lulzyboy/lulzytuner) after 1.1. A 1.1
# tuner service is left running until lulzytuner is installed (it takes the tuners over
# and switches this one off), so nobody's tuner channels stop on an update.
if [[ -f "$U/lulzycast-tuners.service" ]]; then
  if [[ -d /opt/lulzytuner ]]; then
    systemctl disable --now --quiet lulzycast-tuners.service 2>/dev/null || true
    rm -f "$U/lulzycast-tuners.service" "$B/tuners.py" "$B/dvb_epg.py" "$B/hdhr_legacy.py" "$PREFIX/TUNERS.md"
    systemctl daemon-reload
    echo "removed Lulzycast's old tuner service (lulzytuner does it now)"
  elif systemctl is-enabled --quiet lulzycast-tuners.service 2>/dev/null; then
    TUNERS_NOTICE=1
  fi
fi
while IFS='=' read -r k v; do after[$k]="$v"; done < <(fingerprints)
changed() { [[ "${before[$1]}" != "${after[$1]}" ]]; }

# ---------------------------------------------------------------- config
if [[ -n "$NEW_CONFIG" ]]; then
  [[ -f "$CONFIG" ]] && cp -p "$CONFIG" "$CONFIG.$(date +%Y%m%d%H%M%S).bak"
  install -m 644 "$NEW_CONFIG" "$CONFIG"
  echo "config: installed $NEW_CONFIG -> $CONFIG"
elif [[ ! -f "$CONFIG" ]]; then
  # the example's settings, but no channels: you add yours in the settings page
  python3 -c 'import json, sys
c = json.load(open(sys.argv[1]))
c["channels"], c["multiplexes"] = {}, {}
json.dump(c, open(sys.argv[2], "w"), indent=2, ensure_ascii=False)' "$SRC/config/channels.json.example" "$CONFIG"
  chmod 644 "$CONFIG"
  systemctl start lulzycast-web.service
  say "Fresh install done"
  cat <<EOF
  Next:
    1. sudo lulzycastctl web-password      (pick a password for the settings page)
    2. open http://<this server>:8088/ from your home network
    3. Settings: your network name and public URL. Channels: add your streams.
       Then "Review & apply" starts them.
  The settings page only answers on your local network. Don't open it to the internet.
EOF
  exit 0
fi

# ---------------------------------------------------------------- start
if [[ $DO_APPLY == 1 ]]; then
  say "Applying configuration"
  # EPG/fetcher first, so restarted channels never read files from the old generator.
  changed epg   && { echo "restarting lulzycast-epg (updated)"; systemctl try-restart lulzycast-epg.service; }
  changed fetch && { echo "restarting lulzycast-fetch (updated)"; systemctl try-restart lulzycast-fetch.service; }
  changed relay && { echo "restarting lulzycast-udphttp (updated)"; systemctl try-restart lulzycast-udphttp.service; }
  changed srtshared && { echo "restarting lulzycast-srt-shared (updated)"; systemctl try-restart lulzycast-srt-shared.service; }
  changed mux && { echo "restarting running multiplexes (updated)"; systemctl try-restart 'lulzycast-mux@*.service'; }
  changed muxd && { echo "restarting lulzycast-muxd (updated)"; systemctl try-restart lulzycast-muxd.service; }
  changed monitor && { echo "restarting lulzycast-monitor (updated)"; systemctl try-restart lulzycast-monitor.service; }
  changed web && { echo "restarting lulzycast-web (updated)"; systemctl try-restart lulzycast-web.service; }
  if changed playout; then
    echo "(playout scripts changed: restarting all channels)"
    lulzycastctl apply --restart
  else
    lulzycastctl apply
  fi
  echo
  lulzycastctl status
else
  echo "--no-apply: services untouched. Run 'lulzycastctl apply --restart' to use the new files."
fi

if [[ "${TUNERS_NOTICE:-0}" == 1 ]]; then
  say "Your tuners"
  cat <<'TXT'
  Tuners (SAT>IP / HDHomeRun) are their own project now: lulzytuner.
  Your tuners keep running as they are for now, but they won't get updates here.
  To move them over (it takes your settings, nothing to redo):
    git clone https://github.com/lulzyboy/lulzytuner.git && cd lulzytuner && sudo ./install.sh
TXT
fi
