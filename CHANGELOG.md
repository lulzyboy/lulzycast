# Changelog

## 1.2.0

- **TV guide off the tuner:** while a tuner runs its DVB EIT is read every 15 minutes and
  written as XMLTV; a channel uses it with `"epg_url": "tuner://<tuner>"`.
  `tuners.py capture-guide` saves a sample.
- Reads standard DVB EIT, including Freeview HD/Freesat compressed text, and Sky UK's
  OpenTV 7-day guide (`"epg": "sky_uk"`). The decoding tables are downloaded at install
  from tvheadend (GPL, pinned version), not shipped in this repo.
- **BISS:** scrambled feeds you've got a BISS-1 key for: type the key next to the channel in
  the Tuners tab and it comes out descrambled (TSDuck descrambler, key kept in a private
  file, never on a command line).
- **Older HDHomeRuns** (e.g. HDHR3, no HTTP streaming) as a tuner type, driven with
  `hdhomerun_config` (package hdhomerun-config); picks a free tuner and releases it after.
- **Freesat 7-day guide** (`"epg": "freesat"`, PIDs 3002/3003).
- **Guide tuners:** "Guide from another tuner" (`epg_from`). On 28.2°E the week-long guides
  are on one transponder each (Sky: 11778V, Freesat: 11426H); a guide tuner with no
  channels borrows a free tuner on the box for under a minute every hour, and the other
  tuners' channels get the week with their own now/next on top.
- Checked against real 28.2°E broadcasts: Sky (100k+ programmes, 510 channels) and Freesat
  (34k, 180 channels). Fixed Sky programmes that began the day before landing 30 hours
  late, and compressed Freesat/Freeview HD text now decodes as UTF-8 (’, £, accents).
- **Picky sources:** per-channel tickboxes "Source allows only one connection" (no extra
  format checks from the playout or the panel; only the playout opens it) and "Read the
  source at normal speed" (ffmpeg `-re`).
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
