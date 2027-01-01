# Lulzycast

turns your live streams into proper TV channels. the kind a set-top box, DVBViewer,
VLC, tvheadend or a TV operator can pick up with a channel name, a TV guide and
teletext, same as real telly.

## tl;dr

### what it does

- you've already got streams going into MediaMTX (or anything that does SRT or RTSP)
- lulzycast turns each one into a proper broadcast channel. it doesn't re-encode the
  video so it barely uses any CPU, a small VPS runs 10+ channels fine
- you get:
  - **SRT feeds** for TV operators
  - **an HTTP link per channel** for set-top boxes, VLC, tvheadend etc, plus an m3u playlist
  - **a TV guide (EPG)** from your XMLTV file, plus the current song as "now playing" if you've got that
  - **teletext**, the old-school kind. a TV guide on teletext, plus whatever pages you make
  - **a technical issues screen** that kicks in by itself if a stream drops
  - **a settings page** in your browser, so you set it all up there and not in config files
- got a SAT>IP box or an HDHomeRun? that's [lulzytuner](https://github.com/lulzyboy/lulzytuner) now, its sister project:
  it splits whole multiplexes into channels, and lulzycast takes them like any other stream
- if something falls over it restarts itself, and it can ping you on Telegram

### what you need

- Debian 13 or Ubuntu 24/25, 64-bit, and root
- your streams already in MediaMTX (H.264 video + AAC audio), or a SAT>IP box / HDHomeRun
- nginx with https, if you want the HTTP links (you probably do)

### install

```sh
git clone https://github.com/lulzyboy/lulzycast.git
cd lulzycast
sudo ./install.sh
sudo lulzycastctl web-password
```

the last one sets the password for the settings page. then:

1. open `http://<your server>:8088` from your home network and log in
2. **Settings**: put in your network name and your site's address (Public base URL)
3. **Channels**: add your streams, one per channel. the **Test** button checks a stream
   works before you add it
4. hit **Review & apply**. it shows you what's going to happen, then starts everything
5. **Status** shows if it's all running

for the HTTP links there's one thing the settings page can't do: add this line inside the
https `server { }` bit of your nginx site, then reload nginx:

```nginx
include snippets/lulzycast-ts.conf;
```

your channels are then at `https://your-site/ts/<channel>.ts` and the playlist's at
`https://your-site/ts/playlist.m3u`. chuck that in VLC and you're watching.

the settings page only works from your home network. don't open it up to the internet,
use a VPN if you need it when you're out.

### updating

```sh
cd lulzycast
git pull
sudo ./install.sh
```

your settings stay as they are. if the program files changed the channels restart, which
is a few seconds of blip.

### more

- [TUTORIAL.md](TUTORIAL.md): setting up a new server step by step
- [TELETEXT.md](TELETEXT.md): making your own teletext pages
- [lulzytuner](https://github.com/lulzyboy/lulzytuner): channels from a SAT>IP box or an HDHomeRun (its own project since 1.2)

---

## the nerdy stuff

everything below is the full reference: how it works inside, every setting, and the
operator and multiplex details.

### How it fits together

Broadcast-grade MPEG-TS for each channel, built next to an existing MediaMTX
HLS CDN (which it does not touch):

```
MediaMTX rtsp://127.0.0.1:8554/<ch>_stream
   │
   ▼  ffmpeg (video copy, fixed PIDs, CBR) ── two outputs ──┐
   │                                                        │
   │ AAC copy                                               │ MP2 / libtwolame 256k
   ▼                                                        ▼
 tsp: PAT/SDT/PMT + NIT + TDT/TOT + EIT, CBR regulate     tsp: same SI chain
   │  udp_mcast  239.27.5.x (loopback)                      │  http_mcast 239.27.6.x (loopback)
   ▼                                                        ▼
 tsp SRT listener :<srt_port>  ──► TV operators           UdpServer 127.0.0.1:5555
                                                            ▼
                                                          nginx https://<host>/ts/<ch>.ts ──► STBs / IPTV players
```

* **SRT** carries the original AAC audio (operators re-encode as they like).
  Two ways in: one shared port for any number of operators, channel chosen by
  `streamid` (see "SRT for operators"), and/or one dedicated port per channel.
* **HTTP-TS** carries MPEG-1 Layer II 256 kb/s 48 kHz stereo so plain DVB
  set-top boxes can decode it. Same PIDs, SI and EPG as the SRT feed.
* **Several audio tracks in one feed** (`"audio_tracks": ["mp2", "ac3", "aac"]`,
  global or per channel): one TS with MP2 first (on `audio_pid`, so set-top boxes
  and operators keep the same default), AC-3 on `ac3_pid` (default video_pid+3) and
  the source AAC untouched on `aac_pid` (video_pid+4). It is used for both SRT and
  HTTP, so a channel runs one ffmpeg output and one tsp chain instead of two:
  slightly less CPU than the two-feed mode, about +0.5 Mb/s of bitrate. All
  tracks come from one ffmpeg process and share timestamps (in sync within one
  audio frame). Without `audio_tracks`, the two separate feeds described above.
* HD channels are CBR 12 Mb/s: the sources are VBR and peak at ~11 Mb/s on
  fast motion; the rest is null-packet stuffing. SD channels (`<ch>_sd`, from
  MediaMTX `<ch>_576`, 720x576p50 16:9) are CBR 4 Mb/s (peaks ~2.5 Mb/s) and
  use their own transport_stream_id (28) so the SD multiplex doesn't clash
  with the HD one (27).
* Multiplexes: all HD (`lulzycast_hd`) or all SD (`lulzycast_sd`) services in one
  MPTS, for clients who want the whole lot (see "Multiplexes").
* EPG: `lulzycast-fetch` downloads the XMLTV guide (hourly) and each channel's
  now-playing title (every 10 s, the file is only rewritten when the song
  changes). `lulzycast-epg` turns them into DVB EIT:
  * **schedule** (14 days, programmes from XMLTV) via TSDuck `eitinject`;
  * **present/following**, built by `epg_generator.py` itself: when the title
    changes, "present" becomes a 4-minute event "`<song> on <channel>`"
    starting at the change (like the old `update_eit_*.py` scripts), then
    falls back to the scheduled programme; "following" is the next programme.
  Non-ASCII text is sent as UTF-8 (0x15).
* Teletext (optional): a T42 file (e.g. from wxTED) is turned into a DVB
  teletext stream (EN 300 472) by `teletext.py`, with a live clock in the
  header row, and announced in the PMT (initial page = first page in the file).
* The HTTP body is a raw, close-delimited TS (no chunked encoding): players such as
  DVBViewer choke on chunked framing and fall behind the live stream.

## Install (Debian 13 or Ubuntu 24/25, amd64)

```sh
git clone https://github.com/lulzyboy/lulzycast.git    # or unpack a release tarball
cd lulzycast
sudo ./install.sh              # installs everything, creates /etc/lulzycast/channels.json with no channels
sudo lulzycastctl web-password # password for the settings page
```

Then set up the network and add channels in the settings page
(`http://<server>:8088`, see "Settings web page"). **Review & apply** starts them.

Add one line inside the **HTTPS `server {}` block** of the CDN's nginx site
(e.g. next to its other `location` blocks):

```nginx
include snippets/lulzycast-ts.conf;
```

Check with `lulzycastctl status`, or the Status tab.

If a site has a geo "slate" rewrite for blocked viewers, make sure it skips
`/ts/` (the snippet already returns `403` itself via `http.deny_if`). For
example: `if ($uri ~* "^/(region_lock|ts/)") { set $should_lock ""; }`.

Already have a finished config? `sudo ./install.sh --config my-channels.json`
installs it and starts the channels in one step.

**Prerequisites**: MediaMTX (or any RTSP source) providing H.264 + AAC, and
nginx with TLS for the HTTP-TS part. The installer installs `ffmpeg`
(needs `libtwolame`), `python3` and TSDuck 3.43 (the .deb is downloaded from
TSDuck's GitHub releases). The relay `UdpServer` (by Rajko Stojadinovic,
github.com/rajkosto/UdpServer, with multicast support added) is shipped prebuilt and is
compiled from `udpserver/main.cpp` automatically if the binary can't run.

**Upgrade**: run the newer package's `./install.sh` (no options). The config
is kept. If program files changed, all channels are restarted (a few seconds
of interruption on SRT and HTTP-TS; HLS is unaffected).

## Adding a stream

The stream must first exist in MediaMTX (or be reachable as SRT/RTSP). Easiest:
**Channels → + Add a channel** in the settings page, then **Review & apply**. Free IDs,
PIDs and ports are picked for you.

From the command line instead, `lulzycastctl` picks free IDs the same way:

```sh
sudo lulzycastctl add jazz --name "Example Jazz" --rtsp rtsp://127.0.0.1:8554/jazz_stream \
     --nowplaying /var/lib/lulzycast/nowplaying/jazz.txt \
     --nowplaying-url https://nowplaying.example.com/jazz/nowplaying.txt
sudo lulzycastctl apply
```

`add` auto-assigns, from the next free service ID N:
service_id N, video/audio/PMT PIDs N×10 / N×10+1 / N×10+9, SRT port 9000+N,
control ports 10000+N×10 (+1), multicast 239.27.5.(N−500) and
239.27.6.(N−500) (next free if taken). Override with `--service-id`, `--muxrate`, `--xmltv-id`,
`--nowplaying`, or edit the JSON afterwards.

Or edit `/etc/lulzycast/channels.json` by hand (copy an existing
channel block and change every number) and run `sudo lulzycastctl apply`.

`apply` validates the file (unique service IDs, PIDs, ports and groups),
regenerates the nginx map/locations and the M3U playlist, runs `nginx -t`
(rolls back on failure) and reloads nginx. It enables and starts new channels,
restarts only channels whose settings changed, and stops removed or
`"enabled": false` channels. The new channel is then at
`srt://<host>:<srt_port>` and `https://<host>/ts/<key>.ts`, and listed in
`/ts/playlist.m3u`. Add its programmes to the XMLTV file under its `xmltv_id`
for EPG.

Remove a stream: `sudo lulzycastctl remove jazz --apply`, or set
`"enabled": false` to keep its settings.

Order: channels are listed (in the panel and the playlist) in the order they are in
channels.json, and a new one goes to the end. Move one with ▲ ▼ on its card in the
panel, or `sudo lulzycastctl move jazz up` (also `down`, `top`, `bottom`, a position
like `3`, or another channel's id to take its place). Moving restarts nothing.

Change a channel's id (its `/ts/<id>.ts` address): "Change id…" on its card, or
`sudo lulzycastctl rename jazz smooth_jazz --apply`. Its PIDs, service ID, groups,
ports, settings and place in the list stay the same; applying stops the old id and
starts the new one (a few seconds off air). Viewers need the new playlist, as the old
address stops working.

## Where things are

| Path | What |
|------|------|
| `/etc/lulzycast/channels.json` | **The only file you edit.** All channels and settings |
| `/etc/lulzycast/channels.json.example` | Reference config shipped with the package |
| `/etc/lulzycast/teletext.t42` | Teletext page(s), 42-byte T42 packets; edit/replace any time, re-read within 2 s |
| `/opt/lulzycast/bin/` | `lulzycastctl`, `run_channel.sh`, `run_srt.sh`, `run_udphttp.sh`, `epg_generator.py`, `fetcher.py`, `teletext.py`, `cc_subs.py`, `UdpServer` |
| `/usr/local/bin/lulzycastctl` | symlink to the above |
| `/etc/systemd/system/lulzycast-*.service`, `lulzycast.target` | units (`lulzycast-ts@<ch>`, `lulzycast-srt@<ch>`, `lulzycast-mux@<name>`, `lulzycast-muxd`, `lulzycast-srt-shared`, `lulzycast-epg`, `lulzycast-fetch`, `lulzycast-udphttp`) |
| `/etc/sysctl.d/90-lulzycast-udp.conf` | larger UDP receive buffers |
| **Generated** (overwritten by `lulzycastctl apply`) | |
| `/etc/nginx/conf.d/lulzycast-ts.conf` | `/ts/<ch>.ts` → multicast group map, per-IP limit zone |
| `/etc/nginx/snippets/lulzycast-ts.conf` | `/ts/` and `/ts/playlist.m3u` locations (included from the site) |
| `/var/lib/lulzycast/playlist.m3u` | M3U served at `/ts/playlist.m3u` |
| `/var/lib/lulzycast/applied.json` | what `apply` last deployed (decides which channels to restart) |
| `/run/lulzycast-ts/` | live SI tables from `epg_generator.py`: `<ch>_nit.xml`, `tdt_tot.xml`, `eit_<ch>/schedule.xml` (EIT schedule), `<ch>_pf.bin` (EIT present/following, view with `tstabcomp -d`), `pf_versions.json`, `teletext_guide.t42` (rendered guide pages), `srt_clients.json` (shared-port operators); plus `<ch>_http.fifo`, `<ch>_teletext.fifo` |
| **Inputs** (paths set in channels.json) | |
| `epg_xml` (default `/var/lib/lulzycast/epg.xml`) | XMLTV guide, downloaded from `epg_url` by lulzycast-fetch; changes picked up within ~2 s |
| `nowplaying_file` per channel | current song title, downloaded from `nowplaying_url` by lulzycast-fetch |
| **Logs** | |
| `journalctl -u lulzycast-ts@<ch>` / `-u lulzycast-srt@<ch>` / `-u lulzycast-epg` / `-u lulzycast-fetch` / `-u lulzycast-udphttp` | |
| `/var/log/nginx/lulzycast-ts.access.log` | HTTP-TS viewers |

## channels.json reference

Global keys:

| Key | Meaning |
|-----|---------|
| `network_id`, `original_network_id`, `ts_id` | DVB IDs written to NIT/SDT/PAT |
| `network_name`, `service_provider`, `country_code`, `parental_age` | SI/EIT text |
| `epg_xml`, `epg_url`, `epg_poll_seconds` | XMLTV file, where to download it from, how often (default 3600) |
| `nowplaying_poll_seconds`, `nowplaying_duration_seconds`, `nowplaying_fresh_seconds` | title poll interval (10), length of the "now playing" EIT event (240), max age of a title (1800) |
| `teletext.enabled`, `teletext.file`, `teletext.language` | teletext on/off, T42 file, language in the PMT descriptor |
| `teletext.clock`, `teletext.clock_timezone` | live HH:MM:SS in the header row, its time zone (e.g. `Europe/London`) |
| `runtime_dir` | SI/EIT output dir |
| `srt.enabled`, `srt.latency_ms`, `srt.passphrase` | SRT outputs; passphrase (10-79 chars) enables AES-128 |
| `multiplexes.<name>.*` | see "Multiplexes" |
| `srt.shared_port`, `srt.max_clients`, `srt.per_channel_ports` | shared multi-client port (0 = off), its client limit (50), keep the dedicated per-channel ports (true) |
| `http.enabled` | HTTP-TS variant, relay and nginx part |
| `http.public_base_url` | e.g. `https://cdn.example.com` (used in the M3U) |
| `http.m3u_group` | `group-title` in the M3U playlist (default: `network_name`) |
| `http.audio_codec`, `http.audio_bitrate`, `http.audio_samplerate` | HTTP audio, default `libtwolame` / `256k` / `48000` |
| `http.deny_if` | nginx condition that returns 403, e.g. `$viewer_route != yes`; `""` = open to everyone |
| `http.max_streams_per_ip`, `http.relay_port` | per-IP stream limit (429 above), UdpServer port |
| `audio_tracks`, `ac3_bitrate` | default audio tracks of every channel's single combined feed (e.g. `["mp2", "ac3", "aac"]`), AC-3 bitrate (`256k`); unset = two separate feeds |
| `http.relay_address` | address UdpServer listens on (default `127.0.0.1`; `0.0.0.0` without nginx) |
| `http.nginx` | `false` = don't touch nginx; viewers use `<public_base_url>/udp/<http_mcast>` on the relay directly (no TLS/limits/geo) |

Per channel (key = URL name and systemd instance; a-z 0-9 _):
`source` (input: see Source types below, e.g. `srt://127.0.0.1:8890?streamid=read:music_master&mode=caller`;
the older key `rtsp_source` is still accepted), `service_id`, `service_name`, `pmt_pid`, `video_pid`, `audio_pid`,
`muxrate` (CBR bits/s, default 12000000; must stay ~1 Mb/s above the source's peak), `udp_mcast`
(SRT/AAC variant), `http_mcast` (HTTP/MP2 variant), `srt_port`, `control_port`
(tsp control; +1 is used by the HTTP chain), `xmltv_id`. Optional:
`nowplaying_file`, `nowplaying_url`, `logo` (image URL for the playlist's `tvg-logo`), `audio_language` (default `eng`), `enabled`, `ts_id`,
`service_provider` (operator shown for this channel; default the global one),
`teletext` (true/false), `teletext_file` (own T42 for this channel), `teletext_pid`
(default video_pid+2), `teletext_language`, `teletext_guide_page` (100-899),
`subtitles`, `subtitles_cc`, `subtitle_page`, `subtitle_delay`, `subtitle_key`, `subtitles_from`, `subtitle_languages` (list of two-letter codes), `web_subtitles`, `web_subtitle_delay`, `subtitle_dvb`,
`subtitle_dvb_pid` (default video_pid+6) (see "Subtitles from OBS"),
`srt_latency_ms`, `srt_passphrase`, `http_audio_bitrate`, `http_audio_codec`,
`http_muxrate`, `audio_tracks` (list of `mp2`, `ac3`, `aac` in PMT order; overrides the
global key), `ac3_pid` (default video_pid+3), `aac_pid` (default video_pid+4),
`ac3_bitrate` (default `256k`). With `audio_tracks`, `muxrate` applies to the single
combined feed and the MP2 track uses the channel's `http_audio_bitrate` (else `http.audio_bitrate`) and `http.audio_samplerate`.

**Per-channel EPG source.** `epg_url` on a channel fetches another XMLTV feed (plain or
`.gz`) for it, cached in `epg_cache_dir` (default `/var/lib/lulzycast/epg`);
its `xmltv_id` is looked up in that feed instead of the global one. A new or changed URL is fetched at once; the Status page of the web UI lists each feed and its last error. So a multiplex can
carry channels from different providers, each with its own guide. `xmltv_id`,
`epg_url`, `nowplaying_url`/`_file`, `teletext_guide_page`, `service_name` and
`service_provider` are re-read live: changing them restarts nothing. Per-channel audio bitrates: `http_audio_bitrate` (MP2, 32k-384k)
and `ac3_bitrate` (32k-640k); AAC is copied from the source. If the source's audio isn't
AAC (TV channels from a tuner: MP2 or AC-3), set `"source_audio"` to `"mp2"`, `"ac3"`,
`"eac3"` or `"other"` and the AAC track is encoded instead (192k stereo); default `"aac"`.

**Aspect ratio** (`"aspect_ratio": "16:9"` or `"4:3"`, per channel or global). MPEG-TS
has no container-level aspect ratio: receivers read it from the video stream
(H.264/HEVC sample aspect ratio, MPEG-2 display aspect ratio). If an encoder signals the
wrong one, e.g. 720x576 widescreen sent with SAR 16:11 (shown as 4:3), set it here: the
playout rewrites it while copying (ffmpeg `h264_metadata`/`hevc_metadata`/`mpeg2_metadata`,
no re-encode, no measurable CPU). 720x576 16:9 becomes SAR 64:45. The fault screen gets
the same aspect. Empty = pass the source's through. SD widescreen channels: set `16:9`.

## Multiplexes

Easiest: the **Multiplexes** tab of the settings web page (add, remove, tick channels), or
`lulzycastctl add-mux lulzycast_hd --name "Example HD" --channels music,dance,rock` /
`lulzycastctl remove-mux <id>`. Group, control port and TS ID are assigned automatically; a
member with another TS ID is moved to the multiplex's (it restarts once), and a channel
can't be in two multiplexes with different TS IDs. `lulzycastctl remove <ch>` also takes the
channel out of its multiplexes.

`multiplexes` in channels.json combine channels into one MPTS with all their
services (PAT, SDT, NIT listing every service, EIT now/next + schedule for
each, teletext, one time reference):

```
https://cdn.example.com/ts/lulzycast_hd.ts                       # HTTP (MP2 audio variant)
srt://cdn.example.com:9500?mode=caller&streamid=lulzycast_hd     # shared SRT port
```

| Key | Meaning |
|-----|---------|
| `channels` | member channel keys (distinct PIDs/service ids, same `ts_id` - checked) |
| `variant` | `mp2` (the HTTP-TS feeds, default) or `aac` (the SRT feeds) |
| `ts_id`, `mcast`, `control_port` | multiplex TS id, its loopback group, tsp control port |
| `muxrate` | CBR bits/s (default: sum of the members' rates, always fits) |
| `on_demand`, `idle_stop_seconds` | run only while watched (default true), stop after N s idle (60) |
| `srt_passphrase`, `name`, `enabled` | optional |

* Example: `lulzycast_hd` = the 5 HD channels, 60 Mb/s; `lulzycast_sd` = the 5 SD
  channels, 20 Mb/s. Each viewer of a multiplex is a full unicast stream of
  that size.
* A running HD multiplex costs ~25 % of a CPU core, so by default it is
  **on demand**: `lulzycast-muxd` sees the HTTP relay or the shared SRT server
  join the multiplex's multicast group, starts `lulzycast-mux@<name>` (picture
  after ~3 s) and stops it after `idle_stop_seconds` without viewers.
  `"on_demand": false` keeps it running permanently.
* Built by `run_mux.sh`: TSDuck `merge` inserts the members' packets (no
  PSI/SI merging, which would cost ~4x more CPU); PAT/SDT/NIT come from
  `epg_generator.py` (`/run/lulzycast-ts/mux_<name>_*.xml`).

## SRT for operators

**Shared port** (`srt.shared_port`, e.g. 9500): any number of operators
connect at the same time and pick the channel by stream id:

```
srt://cdn.example.com:9500?mode=caller&latency=200&streamid=music       # AAC (same as the per-channel ports)
srt://cdn.example.com:9500?mode=caller&latency=200&streamid=music/mp2   # MP2 audio variant (as HTTP-TS)
```

* Stream id = channel key (`music`, `dance`, ...). Also accepted:
  `#!::r=music` (SRT access-control syntax used by MediaMTX, Haivision,
  vMix, ...), `read:music`, `live/music`; `.mp2` / `:mp2` suffixes.
* Unknown ids are refused in the handshake (SRT reject 1404 "not found"),
  more than `srt.max_clients` (default 50) with 1402 "overload".
* Encryption: the channel's `srt_passphrase` (or global `srt.passphrase`) is
  applied per connection, so channels can have different keys on one port.
* Each channel's feed is fanned out to all its clients; a slow or lossy client
  only loses its own packets. Multicast groups are joined only while watched.
* `lulzycastctl clients` lists connected operators with bitrate, RTT,
  retransmissions and drops (from `/run/lulzycast-ts/srt_clients.json`).
* Served by `lulzycast-srt-shared` (`srt_server.py`, libsrt via ctypes, no extra
  packages). Roughly 4 % of a CPU core per connected operator.
* New channels and passphrase changes are picked up without a restart;
  changing the port, latency or max_clients restarts it (`lulzycastctl apply`).

**Per-channel ports** (`srt_port` per channel, `srt.per_channel_ports`, on by
default): the original dedicated listeners, one operator per port at a time.
Set `"per_channel_ports": false` to run the shared port only.

## Teletext

See **TELETEXT.md** for making your own pages.

Each channel carries the pages of `teletext.file` (or its own `teletext_file`)
on PID video_pid+2, e.g. 1012 for music in the example config, in both the SRT and HTTP feeds.
The first page in the file is announced as the initial page (P100 for the
example file), so set-top boxes open it with the TEXT button.
A channel with `"teletext": false` (web page: channel card, Teletext: off) has no teletext PID at all, also in its slot of a multiplex: the other members keep theirs.

**Daily guide pages**: every channel with `"teletext_guide_page"` (101 Music,
102 Rock, 103 Chill in the example config) gets a page listing
today's programmes from the XMLTV guide, in `teletext.clock_timezone` time,
with the programme on air highlighted (or "Coming up" when nothing is
scheduled today). All guide pages are broadcast on every channel. Row 24 shows
coloured Fastext keys linked (X/27) to the first four guide pages; further
ones are listed by number. `epg_generator.py` re-renders them into
`/run/lulzycast-ts/teletext_guide.t42` when the guide or the hour changes;
`lulzycastctl add` assigns the next free page.

* Edit pages with any T42-capable teletext editor (e.g. wxTED) and save over
  `/etc/lulzycast/teletext.t42`; it is re-read within 2 s, no restart.
* Several pages in one file are all broadcast (cycled in file order).
* Check: `lulzycastctl status` (ttx column) and
  `tsp -I ip --local-address 127.0.0.1 <http_mcast> -P until --seconds 5 -O file /tmp/t.ts && ffmpeg -txt_page 100 -txt_format text -c:s libzvbi_teletextdec -i /tmp/t.ts -map 0:s -f ass -`
* TSDuck alone can't do this: it has no T42 input; `teletext.py` is the packetiser.

**Schedule pages.** With `teletext.schedule` (default on: `{"enabled": true, "page": 200,
"days": 7}`) every channel that has a `teletext_guide_page` also gets one page per day:
index on 200, first channel 210 (today) to 216, second channel 220-226, and so on (up to
9 channels). Day pages show the full day; the coloured keys go to the previous/next day,
the next channel and the index, and each daily guide page points to its channel's
schedule on row 23. `teletext.header` sets the name in the header row (default: the
network name). These keys only affect the pages, so changing them restarts nothing.
Your own pages (e.g. 100) stay in the T42 file: link to 200 from there.

## HbbTV red button

Tick **"HbbTV red button"** on a channel and smart TVs with HbbTV (most European sets,
Freeview Play and Freesat ones included) show "Press RED for text" when they tune to it.
RED opens the channel's teletext pages as an app: the same pages as the teletext (its T42
file plus the guide pages), full screen. Number keys pick a page, up/down go to the
next/previous one, left/right flip subpages, the coloured keys follow the page's links,
OK reveals hidden text and BACK closes it.

How it works: the channel's stream carries an AIT (the table that tells a TV "this channel
has an app, it's at this address", on `ait_pid`, default video_pid+5) and nginx serves the
app and the pages at `<public_base_url>/redbutton/`. epg_generator.py redraws the pages
whenever the teletext or the guide changes, so they stay current. Turning it on or off
restarts that channel once (its PMT changes); the address and the pages need no restart.

* The TV needs internet: the app comes from your server, not from the broadcast.
* It's for viewers who get your stream as DVB (e.g. an operator puts it on cable or
  satellite). HTTP-TS and IPTV players (VLC, enigma2 ...) ignore it; they keep the
  normal teletext.
* `"hbbtv": {"base_url": "https://.../redbutton/"}` if the app is served from somewhere
  else (then copy `/var/lib/lulzycast/redbutton/` there), `"app_name"` (default "Text"),
  `"org_id"` (default 1), `"web_dir"` (default `/var/lib/lulzycast/redbutton`).

## BISS (scrambling a channel)

Put a key in a channel's **"BISS key"** and its outputs are scrambled with BISS-1
(DVB-CSA2 with a fixed key), the way operators protect satellite and contribution feeds.
Receivers that take BISS keys (most satellite boxes, enigma2, professional IRDs) play it
once the key is entered; nobody without it can.

* The key is 12 or 16 hex digits. With 12, the two checksum digits are added: give
  receivers the 16-digit version (`lulzycastctl env <channel>` shows it as `BISS_CW`).
* Two tick boxes pick what's scrambled: **"Scramble SRT / multicast feed"** and **"Scramble
  HTTP"**, both on by default. Untick HTTP to keep the HTTP links watchable in VLC and
  browsers, which can't enter a key. With `audio_tracks` there's only one feed, so both
  go together.
* Video, audio and teletext are scrambled; the tables (PAT, PMT, SDT, EIT ...) and the red
  button stay clear, as BISS expects. The SDT marks the channel scrambled on the scrambled
  feeds, in multiplexes too.
* Setting, changing or removing the key restarts that channel once.
* The monitor descrambles its sample before checking the sound, so alerts still work.
* BISS-1 only: no BISS-E (encrypted keys) and no other CA systems.

## Subtitles from OBS

If the channel's video comes from OBS playing files, the subtitles of those files go out
twice:

* as a **DVB subtitle track**: what most TVs and boxes show with their Subtitles button,
  and what VLC, Kodi, tvheadend and enigma2 list as a subtitle track. White text with a
  black outline at the bottom, drawn at the channel's resolution, so accents and music
  notes show too. Needs `python3-pil` (the installer adds it). Untick "Also as a DVB
  subtitle track" to leave it out.
* as a **teletext subtitle page** (888 by default), for receivers that only do teletext
  subtitles. Players list it as a second subtitle track.

1. On the channel's card in the panel, tick **"Subtitles from OBS"**, press **New key**,
   and Review & apply (the channel restarts once).
2. On the PC with OBS: Tools -> Scripts -> + and pick `obs/lulzycast_subtitles.lua`
   (from this repo, or `/opt/lulzycast/obs/` on the server). Fill in:
   * **Media Source**: the source playing the files.
   * **Panel address**: how the PC reaches the settings page, e.g.
     `http://your-server:8088/`. Behind a reverse proxy with a password, put it in the
     address: `https://user:pass@your-server/panel/`. The PC's address has to be in
     the panel's `web.allow` list, like any other client.
   * **Channel id** and **Subtitle key** from the channel's card.
3. For each file it finds `film.srt` (or `film.en.srt`, `film.eng.srt`) next to
   `film.mkv`, or in the subtitles folder if you set one. No .srt? With "Extract" ticked
   it takes the first text subtitle track out of the video with ffmpeg (ffmpeg has to be
   installed on the PC). Picture subtitles (PGS from Blu-rays, VobSub from DVDs) need
   turning into .srt first, e.g. with Subtitle Edit's OCR.

How it works: when a file starts, and every 30 s while it plays, the script sends the
whole .srt and how far into the file OBS is. The server works out when each line is due
and puts it on the page; nothing goes inside the video, so it works with any encoder
(QuickSync too). Captions sent from OBS's own caption feature aren't used.

* **"Subtitle delay"**: the picture takes a moment to get from OBS to the viewers, the
  subtitles don't. Watch the channel: subtitles too early, raise it; too late, lower it.
  Default 1 s. Changing it (or the key) restarts nothing.
* Teletext lines are boxed, double height, at the bottom, up to 34 characters wide
  (longer ones wrap), in teletext's English character set: accents are dropped (é -> e)
  and ♪ becomes #. The DVB track has no such limits.
* When OBS stops playing, the page clears. If the script goes quiet for 2 minutes
  (OBS closed), the page stops too.
* Pausing clears the page and playing again sends at once; after a seek forwards the
  lines catch up at the next send (up to 30 s).
* Works with the channel's teletext on or off: off, the teletext PID only carries the
  subtitle page.
* **A copy of a channel** (say an SD version of an HD one, from the same OBS): tick
  "Subtitles from OBS" on the copy and pick the other channel in **"Subtitles from
  another channel"**. It then shows whatever that channel's script sends, so it needs no
  script or key of its own. If the copy runs a bit behind or ahead, give it its own
  "Subtitle delay"; empty, it uses the other channel's. Picking or changing it restarts
  nothing (ticking "Subtitles from OBS" restarts the copy once, as always).

### Translated subtitles (more languages)

The same lines in other languages, as more languages of the DVB subtitle track (TVs list
them under their Subtitles button, VLC and Kodi as separate subtitle tracks) and in the
web players' CC menu. Lulzycast doesn't translate: make the files however you like (a
translation tool or service on the PC with the videos, after the .srt is made).

1. On the channel's card, **"Translated subtitle languages"**: two-letter codes, e.g.
   `de, pl, pt` (up to 7). Saving restarts the channel once.
2. Next to `Song.srt` (or in the subtitles folder): `Song.de.srt`, `Song.pl.srt`,
   `Song.pt.srt`. The OBS script sends each one it finds right after the original; a
   missing one is skipped (the script's log says which once per file).
3. They're timed with the original, so every language changes line together, and a
   translation only shows while the original plays the same file.

Teletext stays the original language (page 888): its character sets can't show most
other languages properly. A channel with "Subtitles from another channel" (an SD copy)
gets the translations it also lists on its own card.

### Closed captions in the source (American streams)

Many American streams carry captions inside the video itself (CEA-608). Lulzycast can turn
them into the same two subtitle tracks as above: on the channel's card tick "Subtitles from
OBS", then **"Use the closed captions in the source's video instead of OBS"**
(`"subtitles": true, "subtitles_cc": true`). No OBS script or key is needed.

* H.264, HEVC and MPEG-2 sources; the first caption channel (CC1).
* Live (roll-up) captions show two lines at a time, about a second after the source's own.
  Live captions trail the voice anyway: somebody is typing them.
* No text from the source (music, a countdown) means no subtitles; the track stays there.
* To see whether a recording has captions: `cc_subs.py --file recording.ts` prints them.
* It uses UDP port `control_port` + 5 on 127.0.0.1.
* Not for web players, and not together with "Subtitles from another channel".

### Subtitles on a web player (HLS)

HLS from MediaMTX can't carry subtitles, so the web page draws them instead, timed from
the clock times in the HLS playlist. The lines then show in fullscreen, and in the
browser's CC menu, however far behind live the viewer is.

1. On the channel's card, tick **"Also for web players"**. Its lines are then public at
   `https://<this server>/subtitles/<id>.json` (no key, no file names), and
   `lulzycastctl apply` adds that to the nginx locations (restarts no channel).
2. On the web page that plays the channel with hls.js, load the script from this server:

   ```html
   <script src="https://<this server>/subtitles/lulzycast-subtitles.js"></script>
   ```

   and right after `hls.attachMedia(video)`:

   ```js
   if (window.LulzycastSubtitles) LulzycastSubtitles.attach(video, hls);
   ```

   The channel id comes from the stream URL: the folder name without its last `_part`
   (`.../music_1080/index.m3u8` -> `music`). Different names? Pass it:
   `LulzycastSubtitles.attach(video, hls, { channel: "music" })`. They start off:
   viewers turn them on in the player's CC menu (`show: true` to start with them on).
   Other options: `label`, `language`, `delay`.
   Changing channel on the same `<video>`: call `attach` again.
3. **"Web subtitle delay"**: empty, it's the channel's subtitle delay minus 1.5 s. The
   HLS clock is stamped where the stream enters the HLS server, a bit before this
   server sends the same picture out, so that matches the TV timing on a MediaMTX CDN.
   Early on the web page: raise it; late: lower it. How far behind live a viewer is
   doesn't matter (the lines follow the picture on screen). No restart.

Needs `#EXT-X-PROGRAM-DATE-TIME` in the playlists (MediaMTX writes it) and the HLS
server's clock right (NTP). Safari playing HLS itself (no hls.js): pass `null` for
`hls`. Apps and players opening the .m3u8 directly don't get them.

## Settings web page

`lulzycast-web` (port 8088, started by `lulzycastctl apply`) edits channels.json from a browser:
paste source and backup URLs and test them, names, bitrates, audio tracks, global
settings, add/remove channels. **Review & apply** validates the draft and shows which
channels would restart before anything happens (source changes restart that channel only;
renames, EPG, alerts, fault screen and other global extras restart nothing: a new name is on
air within a few seconds, though some TVs only show it after a rescan). It also
shows live status and logs, restarts a channel, sets up Telegram alerts (with a
"find chat id" button), uploads the fault screen, and restores any earlier config
(every save keeps the previous one, last 50, in `/var/lib/lulzycast/config-history/`).

* Password: `lulzycastctl web-password` (or `--random`). Until one is set, nobody can log in.
* Only clients from `web.allow` get an answer (default: loopback + private LAN
  ranges, so also not through a port forward). Failed logins are rate limited; sessions
  last 12 h; every change needs the session's CSRF token.
* It is plain HTTP: use it on the LAN or over a VPN. Do not port-forward it to the internet.
* `"web": {"enabled": true, "bind": "0.0.0.0", "port": 8088, "allow": ["192.168.1.0/24"]}`

## Geoblocking (Access tab)

The **Access** tab picks the countries allowed to watch the HTTP links, plus IPs or
ranges that are always let in (handy for yourself abroad). Saving it writes
`/etc/nginx/lulzycast-access.conf`, tests nginx and reloads it.

It needs three things set up once, by hand:

1. **The GeoIP2 module for nginx and a country database.** On Debian/Ubuntu:
   `apt install libnginx-mod-http-geoip2`, plus `GeoLite2-Country.mmdb` from MaxMind
   (free account) in `/usr/share/GeoIP/`.
2. **In the `http { }` context** (e.g. a file in `/etc/nginx/conf.d/`):

   ```nginx
   geoip2 /usr/share/GeoIP/GeoLite2-Country.mmdb {
       $allowed_country country iso_code;
   }
   include /etc/nginx/lulzycast-access.conf;
   ```

   Save the Access tab once before reloading nginx, so the included file exists.
3. **Turn it on for the HTTP links**: in **Raw JSON**, set `"deny_if": "$viewer_route != yes"`
   under `"http"`, then **Review & apply**. Viewers from other countries get
   "403 Not available in your region".

**Per stream.** Each channel and multiplex has a "Geoblocking" choice: *follow the global
setting* (the default), *geoblocked* or *open to everyone*, plus "Allowed countries when
geoblocked" (e.g. `GB, IE`; empty = the Access tab's list). So you can open one channel to
the world while the rest stay geoblocked, or lock just one channel to one country.
Whitelisted IPs always get in. In JSON: `"geoblock": true/false` (left out = follow) and
`"geo_countries": ["GB", "IE"]`. Changing them restarts nothing (nginx is reloaded).
Without the Access-tab setup (step 2), `apply` stops at `nginx -t` and puts the old nginx
files back, so the links keep working as they were.

**The playlist** (`/ts/playlist.m3u`) only lists what each viewer can watch: someone in the
UK doesn't see a channel locked to Brazil, a Brazilian viewer sees that one plus the open
ones, and whitelisted IPs see everything. Viewers who can't watch anything get the 403 as
before. `apply` writes one playlist per different set of channels (`playlist-v*.m3u` next to
`playlist.m3u`, which stays the full list) and nginx picks the right one per viewer. That's
only the list: the links are checked on their own either way.

**SRT.** The shared SRT port checks the same per-stream settings during the handshake and
refuses with code 1403. For streams on *follow the global setting*, the global switch
is "Geoblock SRT (shared port)" in Settings → SRT (`"srt": {"geoblock": true}`), off by
default. It needs `python3-maxminddb` (the installer adds it) and the country database
(`"geoip_db"`, default `/usr/share/GeoIP/GeoLite2-Country.mmdb`); without them geoblocked
streams refuse everyone but whitelisted IPs. A geoblocked channel's own SRT port
(`srt_port`) is checked too: while it's geoblocked for SRT, `apply` stops its own listener
and the SRT server serves that port instead (any streamid; viewers on it drop once at the
switch), and hands it back when it isn't. `lulzycastctl status` shows `geo:active` for those.

## Monitoring and alerts

`lulzycast-monitor` (started by `lulzycastctl apply`; `"monitor": {"enabled": false}` turns it off)
samples every channel's output for 3 s each minute and checks: output present and
playout service running, transport/continuity errors, PCR jumps, bitrate equal to the
muxrate, stuffing above 3 % of it, every expected video/audio PID present, and the first
audio track not silent (decoded, audio only). Problems alert after 2 bad samples in a
row (silence: 3) and send a "resolved" message after 2 good ones, so planned restarts stay quiet.
Cost: about 7 % of one core for 10 channels.

* Alerts: Telegram, from `/etc/lulzycast/alerts.conf` (mode 600):
  `TELEGRAM_TOKEN=<bot token from @BotFather>` and `TELEGRAM_CHAT_ID=<id>` (send the bot a
  message, then read the id from `https://api.telegram.org/bot<token>/getUpdates`).
  Without them alerts are only logged: `journalctl -u lulzycast-monitor`.
* `lulzycastctl status` shows the last result; details in `<runtime_dir>/monitor.json`.
* `monitor` keys: `interval_seconds` (60), `sample_seconds` (3), `alert_after` (2),
  `min_stuffing_ratio` (0.03), `bitrate_tolerance` (0.03).

### Source types

`source` and `backup_sources` take anything ffmpeg (or a helper) can open. Video is always
copied as it arrives: the channel's resolution, frame rate and codec are the source's.

| Source | Example | Notes |
|---|---|---|
| SRT | `srt://127.0.0.1:8890?streamid=read:music_master&mode=caller` | local MediaMTX or a remote encoder |
| RTSP / RTSPS | `rtsp://127.0.0.1:8554/music` | read over TCP |
| RTMP / RTMPS | `rtmp://server/live/key` | |
| UDP / RTP | `udp://239.1.2.3:1234` | multicast or unicast MPEG-TS |
| HLS | `https://cdn.example.com/live/index.m3u8` | best quality is picked (needs streamlink); `#720p` picks another |
| HTTP file / TS | `https://example.com/loop.mp4` | a fixed-length file is looped in real time |
| Local file | `/srv/video/loop.mp4` | looped in real time from a random point |
| YouTube | `https://www.youtube.com/@channel/live` (or `ytdlp:<url>`) | via yt-dlp + quickjs; `#720` limits the height |
| Twitch, Dailymotion, Kick, ... | `https://www.twitch.tv/name` (or `streamlink:<url>`) | via streamlink; `#720p` picks a quality |
| Plain HTTP stream via streamlink | `streamlink:httpstream://https://example.com/stream` | streamlink fetches it and buffers it for ffmpeg |
| A tuner channel | `http://<lulzytuner>:8091/tv/one_hd.ts` | from [lulzytuner](https://github.com/lulzyboy/lulzytuner); its guide is `/guide.xml` there, EPG channel id = the stream name |

**Start only when watched** (`on_demand`, a tickbox on the channel): the channel only runs
while someone's watching its HTTP link or is connected to it on the shared SRT port, and
stops a minute after the last one leaves (like multiplexes). its own SRT port isn't used.
with a lulzytuner channel set to "Only when watched" as the source, that also frees the tuner.

**Picky sources** (two tickboxes on the channel in the panel). *Source allows only one
connection* (`source_one_connection`): normally the playout and the panel also open the
source briefly to check its picture format, and a provider that limits connections may
stall or cut off the real stream because of it. Ticked, only the playout ever opens it; the
format is checked once, the very first time, and kept. *Read the source at normal speed*
(`source_realtime`): adds ffmpeg `-re`, for sources that send a big burst when you
connect.

YouTube often refuses servers ("Sign in to confirm you're not a bot"). Export the cookies of a
browser signed in to YouTube (any "cookies.txt" extension, Netscape format) to
`/etc/lulzycast/cookies.txt` (mode 600). Use a spare account: the cookies give
access to it. YouTube's stream URLs expire after some hours; the channel then restarts its
input (a few seconds of fault screen) and fetches a new one. Keep yt-dlp up to date, as
YouTube changes often. While a channel is on a backup, web-page main sources are checked
every 2 minutes (other sources every 15 s).

## Failover (backup sources)

`"backup_sources": ["srt://...", "/path/loop.mp4"]` on a channel: the playout starts on
the first source that answers (main source first). If the source in use stops, the
playout ends after 10 s without data and its restart moves to the next source that
answers. While on a backup, the main source is checked every 15 s (web pages such as
YouTube every 2 min) and the playout
restarts onto it as soon as it is back. Each switch costs about 15 s of picture and is
alerted ("switched from live to backup 1 (...)" / "back on live"). Files loop at
real-time speed from a random start, so repeated outages don't all show the same
minutes. Backups should match the main source's format (codec, resolution, frame
rate, 48 kHz audio). No extra CPU while on the main source (no hot standby).

## Keeping the output up (fault screen)

Each channel's output stage (TSDuck `tsswitch` + the SI/CBR chain) runs for the
life of the service; only the input side (source, ffmpeg, teletext, watchdogs)
restarts. When ffmpeg sends nothing for `filler_timeout_ms` (1000) the output
switches to a looped fault screen with the same PIDs and PMT, and back the moment
ffmpeg sends again. Relays and receivers keep their connection and keep decoding;
the stream stays CBR. A source that dies freezes the picture for ~5 s (watchdog),
then the fault screen shows until the input is back (or a backup source is up).

* `"fault_screen": "/etc/lulzycast/fault.mp4"` (global or per channel): a
  video (its audio is used, else silence) or an image (png/jpg). Without it: black +
  silence. It is encoded once per channel format (resolution, frame rate) into
  `/var/lib/lulzycast/filler/` (a few seconds, low priority); looping it costs
  no video encoding.
* The monitor alerts when a channel stays on the fault screen ("showing the fault screen").
* Cost: about 1.3 % of a core per channel for the output stage.

## Operations

```sh
lulzycastctl status                       # all channels, unit states, viewers (HTTP/SRT), URLs
lulzycastctl clients                      # who's watching: HTTP per stream, SRT clients in detail
lulzycastctl probe rock                  # 5 s analysis of the HTTP (MP2) variant, nothing written to disk
lulzycastctl probe rock srt              # same for the SRT (AAC) variant
sudo systemctl restart lulzycast-ts@rock # restart one channel's playout (both variants)
sudo systemctl stop lulzycast.target    # everything off
sudo lulzycastctl apply --restart         # restart all channels
journalctl -u lulzycast-udphttp -f | grep 'TOO LARGE'   # HTTP client falling behind (see below)
```

Notes:

* The dedicated per-channel SRT ports serve **one operator at a time**; give
  further operators the shared port (`streamid=<channel>`) instead.
* **HTTP clients that fall behind**: UdpServer queues ~5.7 s per client, then
  drops the oldest half. Repeating `send buffer TOO LARGE` lines mean a client
  can't keep up. Check `ss -tni dst <client-ip>`: `rwnd_limited` = the player
  isn't reading, otherwise it's the network.
* **Capacity**: each HTTP-TS viewer is a full ~10 Mb/s unicast stream over TLS
  (100 viewers ≈ 1 Gb/s). HLS stays the scalable path for the web.
* CPU per channel: ~9 % of a core for HD, ~5 % for SD (ffmpeg with MP2
  encode, two tsp chains, teletext). A running HD multiplex ~25 %, each
  shared-port SRT operator ~4 %. A 2 vCPU server running MediaMTX (~55 %) has ~25 %
  idle with 10 channels: move operators to the shared port and set
  `"per_channel_ports": false` to save 10 processes, and plan a bigger box
  before adding more channels.
* `lulzycastctl probe` reporting stuffing near 0 Mb/s at times = muxrate too low for
  the source's peaks (PCR/timing errors on STBs follow): raise `muxrate`.
* **Never** capture a TS to disk without a bound (`tsp -P until --seconds N`).
* MediaMTX can't be used for operators: it re-muxes and drops NIT/SDT/EIT,
  fixed PIDs and CBR stuffing.
* `-copyinkf:a` in `run_channel.sh` is required: MediaMTX's RTSP AAC packets
  lack the keyframe flag and ffmpeg would otherwise drop all AAC audio.

## Uninstall

```sh
sudo systemctl disable --now lulzycast.target 'lulzycast-ts@*' 'lulzycast-srt@*' lulzycast-srt-shared lulzycast-epg lulzycast-fetch lulzycast-udphttp lulzycast-web lulzycast-monitor lulzycast-muxd 'lulzycast-mux@*'
# remove the `include snippets/lulzycast-ts.conf;` line from the nginx site, then:
sudo rm -rf /opt/lulzycast /var/lib/lulzycast /usr/local/bin/lulzycastctl \
  /etc/nginx/conf.d/lulzycast-ts.conf /etc/nginx/snippets/lulzycast-ts.conf \
  /etc/systemd/system/lulzycast-* /etc/sysctl.d/90-lulzycast-udp.conf
sudo systemctl daemon-reload && sudo nginx -t && sudo systemctl reload nginx
# /etc/lulzycast is left in place (your config)
```

## Licence

MIT: see `LICENSE`. The relay in `udpserver/` is by Rajko Stojadinovic, also MIT
(`udpserver/LICENSE`). TSDuck, downloaded by the installer, is BSD-2-Clause.
