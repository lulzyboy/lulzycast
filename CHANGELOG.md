# Changelog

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
- **Teletext** (see TELETEXT.md):
  - your own pages from a T42 file;
  - generated pages: daily guide, 7-day schedule, recently played (NOW/NEW tags), weather
    (EU capitals, MET Norway), Pop Quiz, now-playing subtitles;
  - an optional block-graphics logo;
  - timestamps unwrapped across 33-bit PTS wraps.
- **Web settings page:**
  - channels, multiplexes, editable PIDs, source probe with scan type (25i/50p) and source PIDs;
  - audio gain and geoblocking (countries and IP whitelist, written to nginx);
  - a save made from an out-of-date tab is refused instead of overwriting newer settings.
- **`lulzycastctl`:** `plan` and `apply` restart only what a change affects. There are also
  `check`, `add` / `remove` for channels and multiplexes, `probe`, `clients` and `status`.
- **Monitor:** alerts (e.g. Telegram) when a channel falls back to the fault screen or
  stops.
