# Changelog

## Unreleased

- **Closed captions as subtitles**: "Use the closed captions in the source's video instead of
  OBS" on a channel turns an American source's captions (CEA-608) into the DVB subtitle
  track and the teletext subtitle page.
- **Translated subtitles**: "Translated subtitle languages" on a channel (e.g. `de, pl,
  pt`); the OBS script sends `Song.de.srt` etc. with the original, and each goes out as
  another language of the DVB subtitle track and in the web players' CC menu.
- Web subtitles start off: viewers turn them on in the player's CC menu (`show: true`
  for the old behaviour).
- **Channel logos in the playlist**: "Logo URL" on a channel's card (or `"logo"` in
  channels.json) goes into the playlist as `tvg-logo`, which IPTV players show next to
  the channel. No restart.
- Fixed: a channel could fail its first start at boot (systemd then retried it), because
  the EPG generators of channels starting together shared temporary file names.
- Fixed: streamlink sources with long HLS chunks (e.g. 6 s) kept flashing the fault screen
  and restarting their input. They are now always read at playback speed, as "source_realtime"
  already did when switched on.
- Fixed: with ffmpeg 6 every channel restarted its input every 20 s ("no video from the
  source"): that version no longer reports a frame count for copied video, which the stall
  watchdog relied on.

## 1.2.13

- Web subtitles: an empty "Web subtitle delay" is now the channel's subtitle delay minus
  1.5 s (was a flat 1 s), which matches the TV timing on a MediaMTX HLS CDN.

## 1.2.12

- **Subtitles on web players**: tick "Also for web players" on a channel and add
  `lulzycast-subtitles.js` to the HLS page: the OBS subtitles show as a subtitle track,
  timed from the HLS playlist's clock times (in fullscreen too, on/off in the CC menu).
  Served by this server's nginx at `/subtitles/`. No restart.

## 1.2.11

- **Subtitles from another channel**: a channel can show the subtitles another channel's
  OBS script sends (e.g. an SD copy of an HD channel), with its own delay if needed. No
  second OBS script, no key, no restart. In the panel under "Subtitles from OBS", or
  `"subtitles_from": "<id>"` in channels.json. Changing a channel's id updates it.

## 1.2.10

- Fix: the monitor could report continuity errors a channel didn't have when the CPU was
  busy (its capture lost packets in a too-small socket buffer). It now reads with a 4 MB
  buffer, like the playout's own inputs.

## 1.2.9

- **Channel order**: ▲ ▼ on each channel card in the panel, or `lulzycastctl move <id>
  up|down|top|bottom|<position>|<other id>`. Sets the playlist order; restarts nothing.
- **Change a channel's id** ("Change id…" in the panel, or `lulzycastctl rename <id> <new id>`):
  keeps its PIDs, service ID, groups, ports, settings and place in the list; only its
  address and service name change.
- OBS subtitle script: says where it sends each file ("sending 55 line(s) from X.srt to
  https://server/panel/ (channel ...)") and the server's answer for every file, and
  repeats a problem (no .srt, settings missing, no answer) for each new file instead
  of only once, so a quiet log no longer hides what's wrong.

## 1.2.8

- Fix: on SD 16:9 channels the fault screen was letterboxed and stretched sideways
  (it was fitted as if SD pixels were square). It now fills the screen at the right
  shape; existing fault screens are made again automatically.

## 1.2.7

- Fix: with the DVB subtitle track on, the channel could keep dropping to the fault
  screen while a subtitle line was showing. The track now never goes quiet, so the
  output stays steady.

## 1.2.6

- **DVB subtitle track** for subtitles from OBS (`"subtitle_dvb"`, on by default): the
  same lines as a DVB subtitle track (EN 300 743), drawn at the channel's resolution in
  white with a black outline, so TVs' Subtitles button finds them and accents and ♪ show.
  Its own PID (`subtitle_dvb_pid`, default video_pid+6). Needs python3-pil (the
  installer adds it); without it only the teletext page goes out.

## 1.2.5

- Subtitles from OBS: the OBS script now says in its log why it isn't sending (settings
  missing, no such source, no .srt found and where it looked, curl or ffmpeg not starting,
  no answer from the panel).
- Fix: music notes (♪) in subtitles showed as "£"; they're "#" now.
- Fix: the settings page logged an error for malformed requests (e.g. from scanners).

## 1.2.4

- **Subtitles from OBS** (`"subtitles"`, "Subtitles from OBS" in the panel): an OBS script
  (`obs/lulzycast_subtitles.lua`) sends the .srt of the file a Media Source plays, and the
  channel carries it as a teletext subtitle page (888 by default, listed in the PMT, so
  players show it as a subtitle track). Timed on the server with a per-channel delay;
  nothing goes inside the video, so any encoder works.

## 1.2.3

- **BISS per channel** (`"biss_key"`, "BISS key" in the panel): scrambles the channel with
  BISS-1 (DVB-CSA2, fixed key), with tick boxes for the SRT/multicast feed and HTTP. 12-digit
  keys get their checksum digits; tables and the red button stay clear; the SDT marks it
  scrambled; the monitor descrambles to check the sound.

## 1.2.2

- Fix: the settings page failed to load (500 on /api/state), and `lulzycastctl status` and
  `clients` stopped with an error, once the HTTP relay's log held a non-UTF-8 byte (it logs
  viewers' requests). Viewer counts now cope with any bytes, and can't break the page.

## 1.2.1

- **Viewer counts**: the Status page and `lulzycastctl status` show how many are watching
  each channel and multiplex right now, over HTTP and on the shared SRT port;
  `lulzycastctl clients` lists HTTP too. They're connections (one person on two channels
  counts twice), read from the HTTP relay's log; nothing to set up.

- **The playlist only lists what each viewer can watch** when streams have their own
  geoblocking: a UK viewer doesn't see a channel locked to Brazil, a Brazilian one does,
  whitelisted IPs see everything. Viewers outside the Access tab's countries now get the
  open channels instead of a 403. One file per different set of channels, picked by nginx;
  nothing changes while no stream has a geo setting.

## 1.2.0

- **Tuners are their own project now: [lulzytuner](https://github.com/lulzyboy/lulzytuner).** They'd outgrown being a part of
  a playout server (TV guide off the air, Sky/Freeview lineups, BISS, older HDHomeRuns,
  HTTP streams of their own). The Tuners tab and `lulzycast-tuners` are gone from here.
  Updating doesn't stop your tuners: a 1.1 tuner service keeps running until you install
  lulzytuner, which takes your settings over and switches it off. Channels reading tuner
  channels from MediaMTX need no change.
- **Start only when watched** (`on_demand`, per channel): runs only while someone's on its
  HTTP link or connected on the shared SRT port, stops a minute after (like multiplexes).
- **Picky sources:** per-channel tickboxes "Source allows only one connection" (no extra
  format checks from the playout or the panel; only the playout opens it) and "Read the
  source at normal speed" (ffmpeg `-re`).
- **Renaming a channel doesn't restart it any more.** The channel name (SDT) now comes from a
  file the playout re-reads, like the NIT, so a new name is on air within a few seconds; its
  version number goes up so receivers notice (some TVs still only show it after a rescan).
  Multiplexes bump their SDT version on a rename too. A channel still running the old
  playout (before it's been restarted once) restarts on a rename as before.
- **Operator per channel** (`service_provider` on a channel, "Operator" in the panel): the
  provider name receivers show for that channel; empty = the global one. Like renames, it
  goes on air without a restart, in multiplexes too.
- **Geoblocking per stream**, HTTP links and the shared SRT port: each channel and multiplex can
  follow the global setting, be geoblocked or open to everyone, with its own allowed
  countries if wanted (else the Access tab's). The SRT server checks the viewer's country in
  the handshake (new `srt.geoblock` for streams that follow the global setting; needs
  `python3-maxminddb`, which the installer adds). A geoblocked channel's own SRT port is
  served by the SRT server while it's geoblocked, so it's checked too. No restarts; nginx
  output is unchanged until a stream uses it.
- **HbbTV red button** per channel (`"hbbtv": true`): smart TVs show "Press RED for text" and
  open the channel's teletext pages as an app (number keys, coloured links, subpages). The
  stream gets an AIT (`ait_pid`, default video_pid+5); nginx serves the app and the pages,
  which epg_generator.py redraws from the T42 file and the guide pages.
- Sources can force a streamlink protocol, e.g. `streamlink:httpstream://https://...` for a
  plain HTTP stream that needs a buffer.

## 1.1.0

- **Tuners (SAT>IP and HDHomeRun):** a new Tuners tab and `lulzycast-tuners` service. One
  tuner takes a whole multiplex, and the channels you tick are split out (`tsp -P zap`) and
  pushed to MediaMTX over SRT, each as its own stream. Scan lists the channels with their
  codecs and whether they're scrambled. Changes apply live: only changed channels restart.
  See TUNERS.md.
- **Source audio** per channel (`source_audio`): for non-AAC sources (MP2/AC-3 from TV) the
  AAC track is encoded instead of copied.

## 1.0.0

First public release of Lulzycast: MPEG-TS playout with DVB service information, EPG
and teletext, SRT outputs for operators, and HTTP-TS for set-top boxes and IPTV players.

- **Playout:** one constant-bitrate MPEG-TS per channel, with fixed PIDs,
  PAT/PMT/SDT/NIT/TDT/TOT, EIT now/next plus a 14-day schedule from XMLTV, and now-playing
  song events.
  - Video is never re-encoded. Audio for HTTP-TS is MP2 or AC-3, with an adjustable gain
    (`mp2_gain_db`, `ac3_gain_db`, -30 to +12 dB; a limiter is added above 0 dB).
  - A fault screen is played while a source is down (`fault_screen`, `filler_timeout_ms`).
- **Multiplexes:** channels can be combined into multiplexes, started on demand.
- **Outputs:** SRT per channel or on one shared port, and an HTTP-TS relay behind nginx with
  per-IP limits and an M3U playlist (`http.m3u_group`).
- **Teletext** (see TELETEXT.md): your own pages from a T42 file, plus a TV guide page
  per channel and a 7-day schedule, made from the EPG. Timestamps are unwrapped across
  33-bit PTS wraps, and only the first page and subtitle pages are announced.
- **Web settings page:**
  - channels, multiplexes, editable PIDs, source probe with scan type (25i/50p) and source PIDs;
  - audio gain and geoblocking (countries and IP whitelist, written to nginx);
  - a save made from an out-of-date tab is refused instead of overwriting newer settings.
- **`lulzycastctl`:** `plan` and `apply` restart only what a change affects. There are also
  `check`, `add` / `remove` for channels and multiplexes, `probe`, `clients` and `status`.
- **Monitor:** alerts (e.g. Telegram) when a channel falls back to the fault screen or
  stops.
