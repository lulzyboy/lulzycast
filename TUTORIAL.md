# Setting up a new server

this takes you from an empty server to proper TV channels: SRT feeds for TV operators,
and HTTP links for set-top boxes, VLC and tvheadend, with channel names, a TV guide and
teletext.

almost everything is done in the **settings page** in your browser. you only touch files
or the command line where there's no other way, and this guide says when.

---

## 1. how it works

```
encoder ──SRT──► MediaMTX ──► lulzycast ─┬─► SRT for TV operators
                                         └─► HTTP links for set-top boxes / VLC / tvheadend
```

- **the video is never re-encoded**, it's copied. so a small server can run loads of
  channels. the only thing it encodes is the audio for set-top boxes (MP2), which is cheap
- each channel becomes a proper broadcast stream with a fixed bitrate, a channel name, the
  time, a TV guide, and teletext if you want it
- it all restarts itself if something falls over. if a stream drops, the channel stays on
  air and shows a backup or your "technical issues" screen until it comes back

---

## 2. before you start

### what server

rough numbers, as a share of one CPU core:

| what | CPU |
|---|---|
| an HD channel (1080) | about 10 % |
| an SD channel (576) | about 6 % |
| a multiplex while someone's watching it | about 25 % |
| each TV operator on the shared SRT port | about 4 % |
| MediaMTX itself | 10-60 %, depends what else it's doing |

so 5 HD + 5 SD channels is under one core, plus MediaMTX. RAM is about 70 MB a channel.
nothing is recorded, so disk doesn't matter.

**bandwidth is the thing to watch**: each viewer or operator gets the full channel. 20
people watching a 10 Mb/s channel is 200 Mb/s going out.

### what you need

- Debian 13 or Ubuntu 24/25, 64-bit, and root
- **MediaMTX** taking your encoder feeds (https://github.com/bluenviron/mediamtx). the
  simplest config that works:

  ```yaml
  srt: yes
  srtAddress: :8890
  paths:
    all_others:
  ```

  encoders send to `srt://<server>:8890?streamid=publish:<name>`
- **nginx with https**, if you want the HTTP links to go through your website (recommended)

### firewall

| port | who connects | what for |
|---|---|---|
| UDP 8890 | your encoders | sending streams in (MediaMTX) |
| UDP 9500 | TV operators | the shared SRT output |
| TCP 443 | viewers | HTTP links through nginx |
| TCP 5555 | viewers | HTTP links without nginx (only if you go that way) |
| TCP 8088 | **your home network only** | the settings page. never open this to the internet |

---

## 3. set up your encoders properly

lulzycast copies the video exactly as it arrives, so **what your encoder sends is what
viewers get**. set them up like this:

| setting | HD | SD |
|---|---|---|
| codec | H.264 High | H.264 Main |
| size / frame rate | 1920x1080, 25 or 50 fps (Europe), 30 or 60 (US) | 720x576, 25 or 50 fps, 16:9 |
| bitrate mode | **CBR**, or VBR with a max rate the same as the target | same |
| video bitrate | 6-8 Mb/s (10 for sport) | 1.5-2.5 Mb/s |
| keyframes | every 1-2 seconds, fixed. turn off scene-cut keyframes | same |
| audio | AAC, 48 kHz, stereo, 128-192 kb/s | same |
| SRT latency | 200 ms or more | same |

why:
- **uncapped VBR** spikes go over the channel's bitrate and set-top boxes break up
- **keyframes far apart** make channel changes slow, people stare at a black screen
- **48 kHz** is the TV standard. 44.1 works but don't

H.265 gets copied too, but only newer TVs can play it. stick with H.264.

---

## 4. install

```sh
git clone https://github.com/lulzyboy/lulzycast.git
cd lulzycast
sudo ./install.sh
sudo lulzycastctl web-password
```

the last one sets a password for the settings page (8 characters or more). then open
`http://<server>:8088` from your home network and log in.

it starts with **no channels**. nothing goes on air until you add some and hit
**Review & apply**.

**how the settings page works**: every change goes into a draft. **Review & apply** checks
it and tells you exactly which channels will restart, before anything happens. every
saved version is kept under **History**, so a bad change is one click to undo.

### 4.1 Settings

the things to fill in first:

- **Network name**: your TV network's name, shown on TVs
- **Provider name**: shown next to each channel (a channel can have its own in
  its "Operator" box; empty = this one)
- **Original network id / Network id**: see below
- **Transport stream id**: just put `1`
- **Country code**: 3 letters, e.g. `GBR`, `DEU`, `USA`
- **XMLTV URL**: where your TV guide lives, if you have one
- **Public base URL**: how viewers reach you, e.g. `https://tv.example.com`

**network ids**: TVs tell channels apart by network id + stream id + channel id, so that
combo has to be unique. if you've got a registered network id (from dvbservices.com) use
it. otherwise pick anything from **65280 to 65535**, those are for private use. if you run
more than one server, give each its own.

### 4.2 add your channels

**Channels → + Add a channel**, once per stream:

- **Id**: a short name, lowercase, like `news` or `music_sd`. it's used in the links
- **Name**: what TVs show, like `Example News`
- **Source**: where the stream comes from. for MediaMTX that's
  `srt://127.0.0.1:8890?streamid=read:<name>&mode=caller`. hit **Test** to check it works

it picks free IDs and numbers for you. then open the channel card to set:

- **Output bitrate**: see 4.3
- **EPG channel id**: the channel's id in your XMLTV guide
- **Now-playing URL**: for music channels, a text file with the current song. it shows up
  in the TV guide as "<song> on <channel>"
- **Teletext guide page**: e.g. 101, for a TV guide page on teletext
- **Backup sources**: tried in order if the main one drops (another stream or a video file)
- **Transport stream ID**: **set SD channels to 2** so they don't clash with the HD ones
- **Aspect ratio**: set SD widescreen channels to 16:9 (see 4.4)

sources don't have to be SRT. RTSP, RTMP, UDP, HLS (.m3u8), a video file (it loops), a
YouTube or Twitch link all work. see "Source types" in the README.

### 4.3 picking the bitrate

the output bitrate is fixed. the gaps get padded, so it has to cover the **peaks** of the
stream, not the average:

| stream | usually | set the output bitrate to |
|---|---|---|
| 1080, normal stuff | 6-8 Mb/s | **10.5** |
| 1080, sport or spiky VBR | up to 11 Mb/s | 12-13 |
| 720p | 4-5 Mb/s | 6.5 |
| 576 SD H.264 | 2-2.5 Mb/s | **4** |
| 576 SD MPEG-2 | 4-5 Mb/s | 6 |

after it's running, check with `lulzycastctl probe <id>` on the server and look at
**Stuffing**. about 1.5-2 Mb/s for HD (0.8+ for SD) is good. if it drops near 0 at busy
moments, raise the bitrate or set-top boxes will break up. too high just wastes bandwidth.

### 4.4 SD widescreen

720x576 widescreen has to say 16:9 inside the video itself, otherwise TVs show it squashed
or 4:3. easiest fix: set **Aspect ratio** to 16:9 on every SD widescreen channel. it's
fixed while copying, no re-encode, and it does no harm if it was already right.

### 4.5 audio

by default every channel carries three audio tracks:

1. **MP2** first, the one every set-top box can play
2. **AC-3** (Dolby Digital)
3. the original **AAC**, untouched

people switch with the audio button on their remote. they stay in sync. it costs about
0.5 Mb/s a channel, which the bitrates above already allow for.

channels from a SAT>IP box or HDHomeRun usually have MP2 or AC-3 audio, not AAC. on those,
set the channel's **Source audio** to match, and the AAC track gets made from it.

in **Settings → Audio defaults** you can change the tracks, the bitrates, and the volume of
the MP2 and AC-3 tracks (e.g. -3 dB if they're louder than you want). each channel can
override them.

### 4.6 HTTP links

**through nginx** (recommended): https, a per-viewer stream limit, and geoblocking if you
want it. this is the one file edit you can't avoid: add this line inside the https
`server { }` block of your nginx site, then reload nginx:

```nginx
include snippets/lulzycast-ts.conf;
```

links: `https://<your site>/ts/<id>.ts`, playlist: `https://<your site>/ts/playlist.m3u`

**without nginx**: viewers connect straight to port 5555. no https, no limits. in
**Settings → HTTP**, set "Relay listens on" to `0.0.0.0` and Public base URL to
`http://<server>:5555`, then in **Raw JSON** add `"nginx": false` under `"http"`.

**geoblocking**: the **Access** tab picks the countries that can watch and the IPs that
always can. it needs a bit of one-off nginx setup first, see "Geoblocking" in the README.

### 4.7 multiplexes (optional)

all your channels in one stream, like a real TV transponder. **Multiplexes → + Add a
multiplex**: give it a name and tick the channels. it only runs while someone's watching.
every channel in it needs the same Transport stream ID.

### 4.8 tuners (optional)

got a SAT>IP box or an HDHomeRun? install [lulzytuner](https://github.com/lulzyboy/lulzytuner) next to lulzycast. it takes
whole multiplexes off the box and splits the channels out, then you add them here as
channels like any other stream (its page shows the link to use for each one).

### 4.9 teletext (optional)

see [TELETEXT.md](TELETEXT.md).

### 4.10 when a stream drops (recommended)

- **Backup sources** on each channel (see 4.2)
- **Fault screen**: upload a short "technical issues" video or picture on the
  **Fault screen** tab. it shows whenever a channel has no picture, so viewers and
  operators stay connected. without one it's black and silent
- **Alerts**: make a Telegram bot with @BotFather, then the **Alerts** tab finds your chat
  id. you get a message when a channel goes off air, breaks, loses audio, goes silent, or
  ends up on a backup or the fault screen

### 4.11 go

hit **Review & apply**. **Status** shows every channel coming up.

---

## 5. check it works

- **Status** tab: every channel running
- open `https://<your site>/ts/playlist.m3u` in VLC
- on a TV or set-top box, check the channel name and press the guide button

for the nerdy check, on the server:

```sh
lulzycastctl probe news          # 5 second check of the HTTP stream
lulzycastctl probe news srt      # same for SRT
```

look for: **transport errors 0**, the bitrate matching what you set, healthy stuffing, and
PAT, PMT, SDT, NIT, EIT and TDT all there.

---

## 6. giving a channel to a TV operator

operators connect to the **shared SRT port** and pick a channel by name. any number can
connect at once:

```
srt://<server>:9500?mode=caller&latency=200&streamid=news          # a channel
srt://<server>:9500?mode=caller&latency=200&streamid=example_hd    # a multiplex
```

- **latency**: 200 ms nearby, 500-1000 ms further away or on dodgy links
- **encryption**: set a passphrase in **Settings → SRT** (or per channel). the operator
  adds `&passphrase=...`
- **who's connected**: `lulzycastctl clients` on the server
- **limit**: 50 at once by default (**Settings → SRT → Max clients**)

the operator will want the details. `lulzycastctl env <id>` on the server prints them all.
a sheet to send them:

```
Channel:            Example News
SRT URL:            srt://<server>:9500?mode=caller&latency=200&streamid=news
Passphrase:         (if set) AES-128
Stream:             MPEG-TS, fixed 10.5 Mb/s
Video:              H.264 1920x1080 25p, ~8 Mb/s, PID 1010
Audio 1 (default):  MP2 256k 48 kHz stereo, PID 1011
Audio 2:            AC-3 256k 48 kHz stereo, PID 1013
Audio 3:            AAC 48 kHz stereo (original), PID 1014
PMT PID / service:  1019 / 101
TS ID / ONID / NID: 1 / 65281 / 65281
Included:           PAT, PMT, SDT, NIT, time, TV guide (now/next + 14 days)
Teletext:           (if on) PID 1012, starts on page 100
```

---

## 7. day to day

everything's in the settings page: add or change channels, see the status and logs,
restart a channel, undo changes in **History**.

a few things are command line only:

| what | how |
|---|---|
| forgot the settings page password | `sudo lulzycastctl web-password` |
| see what would restart before applying | `lulzycastctl plan` |
| restart everything | `sudo lulzycastctl apply --restart` |
| turn it all off | `sudo systemctl stop lulzycast.target` |
| update | `git pull`, then `sudo ./install.sh` (your settings are kept) |

restarting a channel takes it off air for 5-10 seconds, only that channel. a stream that
drops does **not** take the channel off air: the picture freezes for a few seconds, then
shows a backup or the fault screen until it comes back.

---

## 8. when something's wrong

| what you see | probably | fix |
|---|---|---|
| a channel keeps restarting | its stream isn't there | check the encoder is sending to MediaMTX. the channel's log is in **Status** |
| picture breaks up on set-top boxes | bitrate too low | stuffing near 0 in `probe`: raise the output bitrate |
| an HTTP viewer keeps buffering | their connection or player | nothing wrong your end if others are fine |
| no sound on a set-top box | it can't play AAC | make sure MP2 is the first audio track |
| TV guide empty | ids don't match | the channel's EPG channel id must match the one in your XMLTV file, and the guide needs future programmes |
| now-playing stuck on an old song | the now-playing URL isn't answering | titles older than 30 minutes are ignored |
| two channels mixed up on a TV | IDs clash with another network | change the network id (see 4.1) |
| Review & apply complains | two channels share a number | it says which, fix that channel |
| an operator gets error 1404 / 1402 | wrong channel name / server full | check the streamid, or raise Max clients |

never record a stream to disk without a time limit. a 10 Mb/s stream fills a disk fast.
