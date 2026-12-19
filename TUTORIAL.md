# Setting up a new playout server

This takes you from an empty Debian server to broadcast-ready MPEG-TS channels:
SRT feeds for TV operators and HTTP-TS for set-top boxes, IPTV players and
tvheadend, with full DVB service information and EPG.

`README.md` is the full reference for every option. This file covers what to
do, in order, and which numbers to choose.

---

## 0. How it works

```
encoder ──SRT──► MediaMTX ──SRT (read)──► ffmpeg (video COPY) ─┬─ AAC copy ─► tsp ─► SRT for operators (shared port)
                 :8890                                         └─ MP2 encode ► tsp ─► HTTP relay ─► STBs / VLC / tvheadend
```

* **Video is never re-encoded**, so a small server can run many channels. The only
  encode is the audio for the HTTP variant (MP2 by default), which is cheap.
* Each channel becomes its own constant-bitrate (CBR) MPEG-TS with fixed PIDs,
  PAT/PMT/SDT/NIT, time tables (TDT/TOT) and EPG (EIT now/next plus a 14-day
  schedule). Teletext is optional.
* Everything runs as systemd services and restarts by itself. A missing
  source just retries until it comes back.

---

## 1. Plan before you install

Fill this in first. Each item is explained below.

| Item | Your value |
|---|---|
| Server public address / hostname | |
| Network name and provider name (shown on receivers) | |
| `original_network_id` / `network_id` | |
| `ts_id` per multiplex (e.g. HD = 1, SD = 2) | |
| Channels: key, name, service_id, source path, resolution | |
| Source bitrate of each channel → `muxrate` | |
| Audio for HTTP-TS: codec / bitrate | |
| Operators: who, which channels, passphrase? | |
| EPG: XMLTV URL, now-playing URLs (optional) | |

### 1.1 Server sizing

All figures are measured on the production servers and given as a share of one
CPU core:

| What | CPU | Network |
|---|---|---|
| HD channel (1080, ~8 Mb/s source) | ~9–10 % | muxrate in, muxrate × viewers out |
| SD channel (576, ~2.5 Mb/s source) | ~6 % | same |
| Multiplex while someone is watching (on demand) | ~25 % | sum of members per viewer |
| Each operator on the shared SRT port | ~4 % | muxrate per operator |
| MediaMTX (depends on its other work) | 10–60 % | |

Example: 5 HD + 5 SD channels need about 0.75 of a core plus MediaMTX. A 4-core
desktop CPU from 2013 (i5-4570) handles that at about 50 % idle. Plan network
bandwidth as *sum of muxrates × number of viewers/operators*. For example,
20 HTTP viewers of a 10.5 Mb/s channel = 210 Mb/s upload.

RAM: about 60–70 MB per channel. Disk: nothing is recorded.

### 1.2 OS and software

* Debian 13 or Ubuntu 24/25, amd64.
* `install.sh` installs `ffmpeg` (it needs the **libtwolame** encoder, which the
  distro builds have), Python 3 and TSDuck 3.43 (bundled for Debian 13).
* **MediaMTX** (or any SRT source) to receive the encoder feeds. Install it
  separately (https://github.com/bluenviron/mediamtx). Minimal config:

```yaml
srt: yes
srtAddress: :8890
paths:
  all_others:
```

Encoders publish with `srt://<server>:8890?streamid=publish:<path>` and the
playout reads them back with `srt://127.0.0.1:8890?streamid=read:<path>&mode=caller`.

**Naming convention we use:** `<channel>_master` = the finished, encoded
programme feed for broadcast (e.g. 8 Mb/s 1080). `<channel>_576` = its SD
version. `<channel>_stream` = internal studio feeds (~30 Mb/s), which are never
broadcast. Always use `_master` / `_576` as playout sources.

### 1.3 Firewall

| Port | Direction | What |
|---|---|---|
| UDP 8890 | encoders → server | SRT ingest (MediaMTX) |
| UDP 9500 | operators → server | shared SRT output (`srt.shared_port`) |
| TCP 5555 | viewers → server | HTTP-TS relay (direct mode, see 3.4) |
| TCP 443 | viewers → server | HTTP-TS via nginx/TLS (nginx mode) |
| TCP 8088 | your LAN only | settings web page (never forward this port) |

Everything else is loopback only: multicast groups `239.27.x.x` (TTL 1, they
never leave the box) and tsp control ports 10000+.

---

## 2. Prepare the encoders (the sources)

The playout copies video as it is. **What the encoder sends is exactly what
viewers get**, so set it up for broadcast:

| Setting | HD | SD |
|---|---|---|
| Codec | H.264 High, level 4.0–4.2 | H.264 Main, level 3.0 |
| Resolution / rate | 1920×1080, 25/50 fps (Europe) or 30/60 (US) | 720×576, 25/50 fps, 16:9 flag |
| Rate control | **CBR** or capped VBR (maxrate = target, buffer ≤ 1 s) | same |
| Video bitrate | 6–8 Mb/s (sport/high motion: 10) | 1.5–2.5 Mb/s |
| GOP / keyframes | fixed, 1–2 s (e.g. 50 frames at 50p), no scene-cut keyframes | same |
| Audio | AAC-LC, 48 kHz, stereo, 128–192 kb/s | same |
| Transport | SRT to MediaMTX, latency ≥ 200 ms (≥ 4 × RTT) | same |

Why it matters:
* **Uncapped VBR** peaks can exceed the channel's `muxrate`, causing broken
  timing and macroblocking on set-top boxes.
* **Long GOPs** make channel changes slow: viewers wait for a keyframe.
* **48 kHz** is the DVB standard. 44.1 kHz works with AAC but should be avoided.

HEVC/H.265 is copied through as well, but only newer receivers can decode it.
H.264 is the safe choice.

---

## 3. Install

```sh
tar xzf lulzycast-<version>.tar.gz
cd lulzycast-<version>
sudo bash ./install.sh
```

This installs the programs to `/opt/lulzycast` and creates
`/etc/lulzycast/channels.json` with **no channels**. Nothing starts yet.

**The easy way: the settings page.** Set a password and start it:

```sh
sudo lulzycastctl web-password      # choose a password (8+ characters)
sudo lulzycastctl apply             # starts the page (and the monitor)
```

Open `http://<server LAN address>:8088/` and log in. Everything in 3.1–3.7
can be done there: **Settings** for the global values, **Channels → Add a
channel** for each stream (paste the source URL, press **Test** to check it
answers), **Alerts** for Telegram, **Fault screen** to upload your slate. Edits
collect in a draft; **Review & apply** checks them and tells you exactly which
channels would restart before anything happens. Every save is kept on the
**History** page, so a bad change is one click to undo.

The page answers only computers on private LAN ranges and needs the password.
It is plain HTTP: use it on your LAN or over a VPN, don't port-forward it.

The rest of this section does the same with the config file and the command line.

### 3.1 Global settings

Edit `/etc/lulzycast/channels.json`:

| Key | What to put |
|---|---|
| `network_name` | your network, shown in receivers' network list (NIT) |
| `service_provider` | provider name shown with each channel (SDT) |
| `original_network_id`, `network_id` | see below |
| `ts_id` | transport stream ID of your main (HD) multiplex, e.g. `1` |
| `country_code` | 3-letter ISO code (`GBR`, `EST`, `DEU` ...), used for parental rating and local time |
| `parental_age` | default minimum age in the EPG (0 = none) |
| `epg_url` / `epg_xml` | XMLTV guide to download hourly / where to store it (`""` = no download) |
| `http.public_base_url` | how viewers reach this server, e.g. `http://203.0.113.10:5555` |

**DVB network IDs.** Receivers use `original_network_id` (ONID) + `ts_id` +
`service_id` to identify a channel, so the combination must be unique among
everything an operator or receiver carries.
* With a registered ONID (from DVB, https://www.dvbservices.com), use it.
* Otherwise use the private range **65280–65535 (0xFF00–0xFFFF)**. The
  template uses 65281.
* Give every server or network its own ONID if operators may carry channels
  from several of them, so the IDs never clash.

### 3.2 Add channels

```sh
sudo lulzycastctl add news --name "Example News" --service-id 101 --muxrate 10500000
sudo lulzycastctl add news_sd --name "Example News SD" --service-id 201 --muxrate 4000000 \
     --source "srt://127.0.0.1:8890?streamid=read:news_576&mode=caller"
```

* The **key** (`news`) is the channel's short name: lowercase a–z, 0–9 and `_`.
  It is used in URLs, the SRT stream id and systemd unit names.
* **`--source`** defaults to `srt://127.0.0.1:8890?streamid=read:<key>_master&mode=caller`.
  Pass it for anything else, e.g. a remote SRT listener
  `srt://encoder.example.com:9000?mode=caller&latency=200`.
* **`--service-id`** must be unique on the network. From it, `add` derives:
  video PID = id×10, audio PID = id×10+1, PMT PID = id×10+9, and loopback
  multicast groups and ports. Keep service IDs between 4 and 818 so the PIDs
  stay valid (≤ 8190).
* **`--xmltv-id`** = the `channel="..."` id in your XMLTV file (defaults to the key).
* **`--nowplaying FILE --nowplaying-url URL`** (music channels): a text file
  with the current song title. It is downloaded every 10 s and turned into a
  4-minute "<song> on <channel>" EPG event.

Then edit the channel in `channels.json` for anything `add` can't set:

| Per-channel key | When to use it |
|---|---|
| `ts_id` | **SD channels: set e.g. `2`** so the SD multiplex doesn't share the HD `ts_id` |
| `audio_language` | ISO 639-2 code, default `eng` (`est`, `deu`, `fra` ...) |
| `http_audio_codec`, `http_audio_bitrate` | per-channel audio override (see 3.3) |
| `http_muxrate` | if the HTTP variant needs a different rate (e.g. higher-bitrate audio) |
| `srt_passphrase` | encryption for this channel's operators (10–79 characters) |
| `enabled: false` | keep the settings but stop the channel |

### 3.3 Choosing muxrate (bitrate)

`muxrate` is the channel's constant output bitrate. The rest is filled with
null packets ("stuffing"). It must cover the source's **peaks**, not its
average:

```
muxrate ≥ peak video + audio (all tracks: ~0.7 Mb/s for MP2 + AC-3 + AAC) + ~0.3 Mb/s (tables, EPG, teletext) + 10–20 % margin
```

| Source | Typical source rate | muxrate |
|---|---|---|
| 1080 H.264, normal content | 6–8 Mb/s | **10 500 000** (proven with 8 Mb/s sources) |
| 1080 H.264, sport / VBR with high peaks | 10–11 Mb/s peak | 12 000 000 – 13 000 000 |
| 720p H.264 | 4–5 Mb/s | 6 500 000 |
| 576 SD H.264 | 2–2.5 Mb/s | **4 000 000** |
| 576 SD MPEG-2 | 4–5 Mb/s | 6 000 000 |

Check it after starting: `lulzycastctl probe <ch>` shows `Stuffing`. Around
1.5–2 Mb/s for HD (0.8+ for SD) is healthy. If it drops near 0 at busy moments,
raise the muxrate: picture breakup and timing errors on set-top boxes follow
otherwise. Too high only wastes bandwidth.

### 3.3b Aspect ratio (SD widescreen)

720x576 widescreen must say 16:9 *inside the video stream*: an MPEG-TS has no other
place for it, so a 16:9 flag in the encoder's container settings is ignored. Check
what arrives:

```sh
ffprobe -v error -select_streams v:0 -show_entries stream=sample_aspect_ratio,display_aspect_ratio \
  "srt://127.0.0.1:8890?streamid=read:<key>_576&mode=caller"
```

`64:45,16:9` is right. `16:11,20:11` or `1:1,5:4` means receivers will show 4:3 or a squashed picture:
set `"aspect_ratio": "16:9"` on the channel (or pick it on the Channels page). The
playout corrects it while copying, with no re-encode. Setting it on every SD widescreen channel
is harmless and keeps them right if an encoder changes.

### 3.4 Audio tracks and codecs

**Recommended (template default): all three tracks in one feed.**

```json
"audio_tracks": ["mp2", "ac3", "aac"],
"ac3_bitrate": "256k"
```

Every channel then sends one TS, used for both SRT and HTTP, with:

| Order | Track | PID | Made by |
|---|---|---|---|
| 1 (default) | MP2 (MPEG-1 Layer II) 256k | `audio_pid` (id×10+1) | encoded, `http.audio_bitrate` |
| 2 | AC-3 (Dolby Digital) stereo | `ac3_pid` (id×10+3) | encoded, `ac3_bitrate` |
| 3 | AAC | `aac_pid` (id×10+4) | the source AAC, untouched |

* **MP2 comes first**, so set-top boxes and operators that take the first or
  usual audio PID keep working unchanged. Viewers switch tracks with their
  receiver's audio button; operators pick a PID.
* **The tracks stay in sync.** One ffmpeg process makes all of them from the same
  source timestamps (they line up within one audio frame, 21–32 ms, well under the
  ~40 ms at which lip-sync errors become visible).
* **Costs:** about +0.5 Mb/s per channel (fits the muxrates in 3.3), and slightly
  *less* CPU than two separate feeds, because one tsp chain replaces two.
* Change the order or drop tracks per channel with `"audio_tracks"` on the channel,
  e.g. `["mp2", "aac"]`. Receivers list each track by language; many show the AC-3
  one as "Dolby".

**Without `audio_tracks`** (two separate feeds):

| Output | Audio | Why |
|---|---|---|
| **SRT** (operators) | source audio **copied** (AAC) | operators re-encode as they need, no quality loss |
| **HTTP-TS** (STBs, players) | re-encoded, set by `http.audio_codec` | plain DVB set-top boxes often can't decode AAC |

`http.audio_codec` options (always 48 kHz stereo):

| Codec | Value | Bitrate | Use |
|---|---|---|---|
| MPEG-1 Layer II (MP2), best quality | `libtwolame` (default) | **256k** (192k–384k) | standard DVB audio, every receiver decodes it |
| MP2, ffmpeg's own encoder | `mp2` | 256k | if libtwolame isn't available |
| Dolby Digital (AC-3) | `ac3` | 192k–256k | receivers/operators that expect AC-3 |
| AAC (no conversion benefit) | `aac` | 128k–192k | only if all clients are modern players |

`http.audio_bitrate` and `http.audio_samplerate` (keep 48000) apply to all
channels (also to the MP2 track above). Override per channel with
`http_audio_codec` / `http_audio_bitrate`.

### 3.5 HTTP-TS: direct or behind nginx

**Direct** (template default, simplest): the relay listens on all interfaces.

```json
"http": { "nginx": false, "relay_address": "0.0.0.0", "relay_port": 5555,
          "public_base_url": "http://<server>:5555", ... }
```

Viewer URL: `http://<server>:5555/udp/<http_mcast>`, e.g.
`http://203.0.113.10:5555/udp/239.27.6.113:5000`. There is no TLS, no
per-IP limit and no geo blocking.

**Behind nginx** (public CDNs): TLS, geo/permission rule (`deny_if`) and a
per-IP stream limit (`max_streams_per_ip`). Set `"nginx": true`,
`"relay_address": "127.0.0.1"` and `public_base_url` to the https address. Add
`include snippets/lulzycast-ts.conf;` to the HTTPS `server {}` block. Viewer URL:
`https://<server>/ts/<key>.ts`.

`lulzycastctl apply` writes an M3U of all channels to
`/var/lib/lulzycast/playlist.m3u` (served at `/ts/playlist.m3u` in nginx mode).

### 3.6 Multiplexes (optional)

To offer all channels in one stream (an MPTS, as on a real DVB transponder), the
easiest way is the **Multiplexes** tab of the settings web page: give it an id and a
name, tick the channels, then Review & apply. Or on the command line:
`sudo lulzycastctl add-mux example_hd --name "Example HD" --channels news,sport`.
Group, port and `ts_id` are assigned for you. By hand, add to `channels.json`:

```json
"multiplexes": {
  "example_hd": { "name": "Example HD", "channels": ["news", "sport"], "variant": "mp2",
                  "ts_id": 1, "mcast": "239.27.9.1:5000", "control_port": 15900,
                  "on_demand": true, "idle_stop_seconds": 60 }
}
```

Members must all have the same `ts_id` as the multiplex. Each multiplex needs
its own `mcast` group and `control_port`. `variant` is `mp2` (HTTP audio) or
`aac` (SRT audio). With `on_demand` it only runs while someone watches.

### 3.7 Teletext (optional)

Set `teletext.enabled: true` and point `teletext.file` at a T42 file made in a
teletext editor (e.g. wxTED). The shipped `teletext.t42` is only an example
page: replace it. Set `teletext_guide_page` (e.g. 101) on a channel for an
automatic daily programme page. Set `teletext.clock_timezone` (e.g.
`Europe/London`) for the header clock.

Teletext also gets a **7-day schedule** automatically: index on page 200, then
210-216 for the first channel with a guide page, 220-226 for the second, and so on.
Mention page 200 on your own front page (100) so viewers find it.

Sources don't have to be SRT. A channel's `source` (and backups) can be RTSP, RTMP,
UDP, an HLS `.m3u8` URL, a video file on the server or over HTTP (looped), a YouTube
link (yt-dlp) or a Twitch/Dailymotion/... link (streamlink). See "Source types" in the
README; YouTube usually needs a `cookies.txt`. The video is copied as it arrives.

### 3.8 Backups, fault screen, alerts (recommended)

* **Backup sources** per channel: `"backup_sources": ["srt://…", "/srv/loop/jazz.mp4"]`.
  If the source stops, the channel switches to the first backup that answers
  (a file loops from a random point) and back to the source as soon as it
  returns. Backups should have the same resolution and frame rate as the source.
* **Fault screen**: `"fault_screen": "/etc/lulzycast/fault.mp4"` (a short
  video or a png/jpg). When a channel has no picture at all, the output keeps
  running and shows this instead, so operators' players stay connected. Without
  one: black with silence. It is converted once per channel format; no restart.
* **Alerts**: create a Telegram bot with @BotFather and put
  `TELEGRAM_TOKEN=…` and `TELEGRAM_CHAT_ID=…` in `/etc/lulzycast/alerts.conf`
  (mode 600), or use the Alerts page (it finds the chat id for you). The monitor
  checks every channel each minute: off air, stream errors, missing audio track,
  silence, bitrate, backup or fault screen in use.

### 3.9 Start

```sh
sudo lulzycastctl check     # validates IDs, PIDs, ports, groups
sudo lulzycastctl apply     # starts/restarts what changed, stops what was removed
lulzycastctl status
```

---

## 4. Check it works

```sh
lulzycastctl status                 # every channel "active"
lulzycastctl probe news             # 5 s analysis of the HTTP variant
lulzycastctl probe news srt         # same for the SRT variant
journalctl -u lulzycast-ts@news -f  # live log of one channel
```

In `probe`, check:
* **Transport errors 0.**
* **Bitrate = your muxrate** ("Estimated based on PCR's").
* **Stuffing** at a healthy level (see 3.3).
* Video resolution, **MP2 audio** (HTTP) or AAC (SRT).
* **PAT, PMT, SDT, NIT, EIT, TDT/TOT** present.

Then open the HTTP URL in VLC and press the EPG/info button on a set-top box.

---

## 5. Giving a channel to an operator

All operators use the **shared SRT port**. Any number can connect at once, and
each picks a channel by stream id:

```
srt://<server>:9500?mode=caller&latency=200&streamid=news        # the channel (all audio tracks with audio_tracks set)
srt://<server>:9500?mode=caller&latency=200&streamid=news/mp2    # without audio_tracks: the MP2 feed (as HTTP-TS)
srt://<server>:9500?mode=caller&latency=200&streamid=example_hd  # a multiplex
```

* **Latency:** 200 ms for the same region, 500–1000 ms intercontinental or on
  lossy links (≥ 4 × round-trip time). The operator sets it on their side.
* **Encryption:** set `srt_passphrase` on the channel (or `srt.passphrase` for
  all), then give the operator `&passphrase=...`. Passphrases are per channel,
  not per operator.
* **Limits:** `srt.max_clients` (default 50). A full server rejects with
  1402. An unknown stream id rejects with 1404.
* `lulzycastctl clients` shows who is connected, with bitrate, RTT and losses.
* Keep `srt.per_channel_ports: false` (the default here). The older
  one-port-per-channel listeners take only one operator each and cost
  2 processes per channel.

**Handoff sheet** to send the operator (fill in per channel):

```
Channel:            Example News
SRT URL:            srt://<server>:9500?mode=caller&latency=200&streamid=news
Passphrase:         (if set)  AES-128
Transport:          MPEG-TS, CBR 10.5 Mb/s
Video:              H.264 High 1920x1080 25p, ~8 Mb/s, PID 1010
Audio (default):    MP2 256k 48 kHz stereo, PID 1011, language eng
Audio 2:            AC-3 256k 48 kHz stereo, PID 1013, language eng
Audio 3:            AAC-LC 48 kHz stereo (source), PID 1014, language eng
PMT PID / Service:  1019 / service_id 101
TS ID / ONID / NID: 1 / 65281 / 65281
SI included:        PAT, PMT, SDT, NIT, TDT/TOT, EIT p/f + 14-day schedule
Teletext:           (if enabled) PID 1012, initial page 100
```

`lulzycastctl env <key>` prints every one of these values for a channel.

---

## 6. Day-to-day

| Task | Command |
|---|---|
| Anything below, in a browser | `http://<server>:8088/` |
| Add a channel | `sudo lulzycastctl add ... && sudo lulzycastctl apply` |
| Change settings | edit `channels.json`, `sudo lulzycastctl apply` (restarts only changed channels) |
| See what apply would restart | `lulzycastctl plan` |
| Forgot the page password | `sudo lulzycastctl web-password` |
| Remove a channel | `sudo lulzycastctl remove <key> --apply` (or `"enabled": false`) |
| Restart one channel | `sudo systemctl restart lulzycast-ts@<key>` |
| Restart all | `sudo lulzycastctl apply --restart` |
| Everything off | `sudo systemctl stop lulzycast.target` |
| Upgrade | run the newer package's `install.sh` (config is kept) |

A channel restart means about 5–10 seconds off air for that channel only. A
source that drops does **not** take the channel off air: the picture freezes for
a few seconds, then shows a backup or the fault screen until the source returns.

---

## 7. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| Channel keeps restarting | source missing: `journalctl -u lulzycast-ts@<key>`; check the encoder is publishing to MediaMTX (`journalctl -u mediamtx \| grep <path>`) |
| Picture breaks up, STB timing errors | muxrate too low: probe shows stuffing near 0, raise `muxrate` |
| HTTP viewer buffers / falls behind | their link or player: `journalctl -u lulzycast-udphttp \| grep 'TOO LARGE'` |
| No audio on set-top box | it can't decode AAC: use the HTTP (MP2) URL or `/mp2` SRT variant |
| EPG empty | `xmltv_id` doesn't match the XMLTV `channel=`, or the guide has no future programmes; check `epg_url` downloads |
| Now-playing title stale | `nowplaying_url` unreachable; titles older than `nowplaying_fresh_seconds` (30 min) are ignored |
| Two channels mixed up on a receiver | duplicate `service_id`/`ts_id`/ONID with another network: make them unique |
| `lulzycastctl check` error | it names the clash (duplicate PID, port, group or service id); fix that channel |
| Operator rejected 1404 / 1402 | wrong stream id / server full (`srt.max_clients`) |

Never capture a stream to disk without a time limit
(`tsp ... -P until --seconds 10`): a 10 Mb/s stream fills a disk quickly.
