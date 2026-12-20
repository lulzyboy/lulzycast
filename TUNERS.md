# Tuners (SAT>IP and HDHomeRun)

got a SAT>IP box or an HDHomeRun on your network? lulzycast can tune a whole multiplex on
it and split the channels out, each one as its own stream into MediaMTX. then you use them
like any other stream.

why bother: a tuner picks up a whole multiplex (a satellite transponder, or one DVB-T/C
frequency) anyway, and that's usually 5 to 20 channels. normally you'd waste a tuner per
channel. this way one tuner gives you every channel on that multiplex, and you just tick
the ones you want.

## what you need

- a **SAT>IP box** (satellite, or the DVB-T/C ones), or an **HDHomeRun** (DVB-T/T2/C).
  older HDHomeRuns (like the HDHR3 "Dual") work too, they just need one extra package,
  see below
- the lulzycast server on the same network as it. it pulls the whole multiplex, so that's
  30 to 60 Mb/s per tuner. fine on a home network, not over the internet
- MediaMTX on the same server (or tell it where yours is, see below)
- channels that aren't **scrambled**, or feeds scrambled with **BISS** that you've got the
  key for (see below). there's no decoder card support, so pay TV won't play. the scan
  tells you which ones are scrambled

## setting one up

everything's in the settings page, **Tuners** tab.

1. **Add a tuner**: give it a name like `astra_11494h` or `bbc_mux`. one tuner = one multiplex
2. pick the **Type** and fill in the box's address and the multiplex's details:
   - **SAT>IP, satellite**: frequency in MHz (e.g. 11494), polarisation, symbol rate (e.g. 22000),
     DVB-S or DVB-S2. "Satellite input" is which dish the box should use, usually 1.
     look the transponder up on a site like lyngsat or kingofsat
   - **SAT>IP, DVB-T/C**: frequency in MHz (e.g. 474), bandwidth (DVB-T, usually 8) or symbol
     rate and modulation (DVB-C, ask your cable company or look in your TV's channel list)
   - **HDHomeRun**: the frequency in Hz (e.g. 474000000 for 474 MHz)
   - **HDHomeRun (older)**: for boxes that can't stream over the web (if
     `http://<box>/discover.json` gives you "404 not found", it's one of these). the box's
     address or device id (`hdhomerun_config discover` tells you), the frequency in Hz,
     and which tuner (leave it on "any free one"). it needs `hdhomerun_config` on the
     lulzycast server: `sudo apt install hdhomerun-config`
   - **Other (URL)**: any address that gives you the whole multiplex as raw MPEG-TS
3. hit **Scan**. after about 10 seconds you get the list of channels on that multiplex, with
   their video and audio
4. tick the channels you want. each gets a **stream name** (made from the channel name, change
   it if you like). it has to be unique
5. hit **Save**. within a few seconds the tuner tunes and the channels start going into
   MediaMTX

### BISS (scrambled feeds you've got a key for)

lots of feeds on satellite (news, sport, events) are scrambled with BISS, and whoever's
feed it is gives the key to the people allowed to take it. if you've got one:

1. **Scan** the tuner. the channel shows **scrambled**, with a box for the key under it
2. type the key in: 12 hex digits (e.g. `A1B2C3D4E5F6`), or the 16-digit version.
   spaces are fine
3. tick the channel and **Save**

it then comes out unscrambled like any other channel. if the picture's still garbage, the
key's wrong (or it's changed: feeds often get a new key per event). this is BISS-1 (one
fixed key). BISS-E (the key plus an ID) and pay TV cards aren't supported.

the keys are kept in tuners.json (only root can read it) and never put on a command line.

you can tick and untick channels whenever. only the ones you changed start or stop, the
rest carry on. untick every channel on a tuner and it lets go of the tuner on the box.

## using them as channels

next to every ticked channel is the address to use, something like:

```
srt://127.0.0.1:8890?streamid=read:one_hd&mode=caller
```

go to **Channels → + Add a channel** and put that in as the **Source**, same as any
other stream.

one thing: TV channels usually have **MP2 or AC-3** audio, not AAC like your encoders. the
Tuners tab shows which (e.g. "Source audio: mp2"). set the channel's **Source audio**
to match. then lulzycast makes the AAC track instead of copying it. if you
forget, the AAC track won't play.

the video is still copied as it is, so it's whatever the broadcaster sends: often MPEG-2 for
SD and H.264 for HD on satellite. set the channel's bitrate to fit (the **Test** button tells
you what it's sending).

## the TV guide off the tuner

the channels on a multiplex come with their own TV guide, and lulzycast reads it while the
tuner's on (every 15 minutes). to use it on a channel, in **Channels**:

- **EPG source**: `tuner://<the tuner's name>`, e.g. `tuner://bbc_mux`
- **EPG channel id**: the channel's stream name, e.g. `bbc_one_hd`

the Tuners tab shows both next to each ticked channel, plus how many programmes it's got.
the guide then shows up on the channel like any other: on the receiver's EPG and on the
teletext guide pages.

pick which guide in the tuner's **TV guide** setting:

- **standard**: the normal DVB guide. Freeview (8 days), most satellite channels and
  cable. some only send now/next, some a week or more
- **Sky UK 7-day (28.2°E)**: Sky's own guide, the full 7 days with descriptions, plus
  the standard now/next on top. it's only on some Sky transponders (11778V has it), so
  most of the time you want it from a guide tuner, see below
- **Freesat 7-day (28.2°E)**: Freesat's guide, 7 days for the free channels on 28.2°E.
  only on Freesat's own transponders (11426H has it), so same again, see below
- **off**

the first read is about 15 seconds after the tuner starts, and takes 2 to 4 minutes.

### a guide tuner (Sky and Freesat)

on 28.2°E most transponders only send now/next for their own channels. the week-long
guides are on one transponder each. so:

1. **Add a tuner** on the guide transponder, e.g. `astra_guide` on 11778V (DVB-S, 27500,
   2/3) with **TV guide** set to **Sky UK 7-day**. for Freesat: 11426H, **Freesat 7-day**.
   don't tick any channels on it
2. on your other tuners set **Guide from another tuner** to `astra_guide`
3. **Save**

the guide tuner doesn't keep a tuner for itself. about once an hour it borrows a free
tuner on the box for under a minute, reads the guide and lets it go. if every tuner's in
use at that moment it says so on the Tuners tab and tries again 10 minutes later. if you
do tick channels on it, it just reads the guide while it's on anyway.

your channels keep `tuner://<their own tuner>` as the EPG source, nothing to change
there. they get the week from the guide tuner, with their own transponder's now/next on
top (that's always the most up to date).

Freeview HD and Sky squash their guide text, and the tables to unsquash it come from
another project (tvheadend, GPL licence), so they're not in lulzycast itself. install.sh
downloads them onto your server. if that failed (no internet at the time) the Tuners tab
says so, just run install.sh again.

## where the channels go

by default they go to MediaMTX on the same server, `srt://127.0.0.1:8890?streamid=publish:{name}`.
if your MediaMTX is on another machine, or you've got a password on publishing, change
**Where the channels go** at the top of the Tuners tab, e.g.

```
srt://192.168.1.10:8890?streamid=publish:{name}:myuser:mypass
```

`{name}` turns into each channel's stream name.

## if it doesn't work

- **the scan says nothing received**: check the address, and that the box isn't using
  all its tuners already (each tuner here takes one). on a SAT>IP box, try
  **Connection: TCP**, some networks block the UDP it normally uses
- **the scan finds nothing / not what you expected**: wrong frequency, polarisation or symbol
  rate. try the same settings on a TV or in VLC first
- **HDHomeRun gives just one channel**: some models only send one channel, not the whole
  multiplex. use **Other (URL)** with `http://<box>:5004/auto/ch474000000` and if that
  doesn't do it, your model can't
- **a channel stutters**: the signal's too weak or your network's too busy. check the signal
  strength on the box's own web page
- the logs: `journalctl -u lulzycast-tuners -f`

## the nerdy bit

the settings live in `/etc/lulzycast/tuners.json` and the `lulzycast-tuners` service runs
them. it picks up changes by itself.

- each tuner reads its multiplex once: SAT>IP through ffmpeg (`satip://`, RTP passed
  through untouched), HDHomeRun and URLs over HTTP. it goes onto a local multicast group,
  `239.27.8.N:5000`, only on this machine (TTL 1)
- each ticked channel is cut out of that with TSDuck (`tsp -P zap <service id> --eit`):
  its video, all its audio, subtitles and teletext and its own EPG, with a rewritten PAT/SDT.
  then it's pushed to the output over SRT
- if anything falls over it restarts, waiting 2, 4, 8 up to 30 seconds between tries
- status is in `/run/lulzycast-ts/tuners_status.json`

from the command line:

```sh
python3 /opt/lulzycast/bin/tuners.py scan astra_11494h     # list the channels on a tuner
python3 /opt/lulzycast/bin/tuners.py check                  # check tuners.json
python3 /opt/lulzycast/bin/tuners.py capture-guide bbc_mux  # save 5 minutes of its guide data to a file
python3 /opt/lulzycast/bin/dvb_epg.py guide-bbc_mux-*.ts    # what's in it (--provider sky_uk / freesat for those)
```

the guide: each tuner's is kept in `/var/lib/lulzycast/tuner_epg/<tuner>.json` (so it
survives restarts) and written as XMLTV where `tuner://<tuner>` points, in the EPG cache
folder.

- **standard** reads DVB EIT (PID 0x12, present/following and schedule, actual and other):
  every DVB character table, Huffman-compressed text (EN 300 468 encodings 1 and 2, as on
  Freeview HD and Freesat), short and extended descriptions, genre and age rating
- **sky_uk** reads OpenTV: the channel map from the BAT (PID 0x11, descriptor 0xB1),
  titles from PIDs 0x30-0x37 and summaries from 0x40-0x47, plus EIT for now/next.
  start times are 17 bits from the table's midnight, wrapping below zero for programmes
  that began the day before
- **BISS**: `"biss": "<12 or 16 hex digits>"` on a service. after the zap, tsp's
  `descrambler` plugin descrambles it (DVB-CSA2, fixed control word from a 0600 file in
  `/run/lulzycast-ts/biss/`, with the BISS checksum bytes added for 12-digit keys)
- **HDHomeRun (older)**: `"type": "hdhomerun_legacy"`, `"host"`, `"channel"` (Hz, or
  hdhomerun_config's own `auto:474000000`), `"tuner"` (`auto` or a number).
  `bin/hdhr_legacy.py` picks a free tuner (channel and target both `none`), tunes it,
  waits for a lock, runs `hdhomerun_config <box> save /tunerN -` into tsp, and sets the
  channel back to `none` when it stops
- **freesat** reads standard EIT tables on Freesat's PIDs 3002/3003 (plus 0x12). the
  Huffman-compressed text decodes to UTF-8
- `"epg_from": "<tuner>"`: the source tuner also reads the guide for those tuners'
  channels and keeps it in `tuner_epg/<source>.shared.json`; each one merges it with its
  own EIT (last own read kept in `tuner_epg/<tuner>.own.json`) and rewrites its XMLTV as
  soon as the shared file changes. a source with no ticked channels captures straight off
  the box (`-I fork ffmpeg` / `-I http`), 45-60 s every hour
- the decoding tables are in `/opt/lulzycast/share/epg` (`dvb_epg.py fetch-tables <dir>`
  downloads them, `SOURCE.txt` says from where)
- more OpenTV providers (Sky Italia, Sky NZ, ...) are an entry in `OPENTV` in
  `dvb_epg.py` plus their tables; other systems would be another reader next to it

`"epg": "dvb"`, `"sky_uk"`, `"freesat"` or `"off"` on a tuner in tuners.json, and
`"epg_from": "<tuner>"` to take the week from another one.

a scan of a tuner that's already running reads what's already coming in, so it doesn't
take a second tuner on the box.

example `tuners.json`:

```json
{
  "output": "srt://127.0.0.1:8890?streamid=publish:{name}",
  "tuners": {
    "astra_11494h": {
      "type": "satip", "host": "192.168.1.50",
      "tuning": {"src": 1, "freq": 11494, "pol": "h", "msys": "dvbs2", "sr": 22000},
      "services": {
        "17501": {"name": "news_hd", "enabled": true},
        "17502": {"name": "music_hd", "enabled": false}
      }
    },
    "dvbt_474": {
      "type": "hdhomerun", "host": "192.168.1.60", "channel": "474000000",
      "services": {"4164": {"name": "local_one", "enabled": true}}
    }
  }
}
```

the SAT>IP `tuning` bits are the standard SAT>IP URL ones (`src`, `freq`, `pol`, `msys`,
`sr`, `mtype`, `fec`, `ro`, `plts`, `bw`, `plp`...), so anything your box understands
works. `"transport": "tcp"` on a tuner switches SAT>IP to RTP over TCP. `"port"` changes
the box's port (554 SAT>IP, 5004 HDHomeRun). `"enabled": false` on a tuner turns it off
without deleting it.
