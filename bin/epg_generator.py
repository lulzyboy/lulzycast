#!/usr/bin/env python3
"""Generate TSDuck NIT, TDT/TOT, and EIT XML files from channels.json and XMLTV."""

import argparse
import datetime
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape

DEFAULT_CONFIG = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")

_WARNED: set = set()



def warn_once(msg: str) -> None:
    """Log a data warning once per process (the watch loop runs every 30 s)."""
    if msg not in _WARNED:
        _WARNED.add(msg)
        print(f"EPG warning: {msg}", file=sys.stderr, flush=True)


def atomic_write(path: str, content: str) -> None:
    """Write content atomically so TSDuck never observes partial XML files."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Skip unchanged content: tsp polls these files and reloads on every
    # modification, so rewriting identical tables would only cause churn.
    try:
        with open(path, "r", encoding="utf-8") as f:
            if f.read() == content:
                return
    except OSError:
        pass
    tmp_path = f"{path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp_path, path)


def parse_xmltv_time(value: str) -> datetime.datetime:
    """Parse XMLTV timestamp (YYYYMMDDHHMMSS [+-HHMM]) into naive UTC datetime."""
    parts = value.strip().split()
    dt = datetime.datetime.strptime(parts[0][:14], "%Y%m%d%H%M%S")
    if len(parts) > 1 and len(parts[1]) == 5 and parts[1][0] in "+-":
        sign = 1 if parts[1][0] == "+" else -1
        hours = int(parts[1][1:3])
        mins = int(parts[1][3:5])
        offset = datetime.timedelta(hours=hours, minutes=mins) * sign
        dt = dt - offset
    return dt


def format_duration_hms(seconds: int) -> str:
    """Format duration seconds as HH:MM:SS clamped to DVB EIT range."""
    seconds = max(1, min(seconds, 23 * 3600 + 59 * 60 + 59))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def stable_event_id(start_utc: datetime.datetime) -> int:
    """Derive a 16-bit event_id from the start minute.

    IDs stay identical across regenerations (receivers key reminders/recordings
    on event_id) and are unique within a service for ~45 days, far beyond the
    14-day EIT window. Values 0-15 are reserved for standalone now-playing events.
    """
    minutes = int((start_utc - datetime.datetime(2000, 1, 1)).total_seconds() // 60)
    return 16 + minutes % (65536 - 16)


def dst_transition_utc(year: int, month: int, hour_utc: int) -> datetime.datetime:
    """Return last Sunday of month at hour_utc (EU DST transition rule)."""
    if month == 12:
        last_day = datetime.date(year, 12, 31)
    else:
        last_day = datetime.date(year, month + 1, 1) - datetime.timedelta(days=1)
    offset = (last_day.weekday() - 6) % 7
    sunday = last_day - datetime.timedelta(days=offset)
    return datetime.datetime(sunday.year, sunday.month, sunday.day, hour_utc, 0, 0)


def build_tdt_tot_xml(country_code: str) -> str:
    """Build TDT + TOT XML; tsp -P timeref --system-synchronous updates UTC_time live."""
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    march_dst = dst_transition_utc(now.year, 3, 1)
    oct_dst = dst_transition_utc(now.year, 10, 1)
    if now < march_dst:
        cur_off, next_off, change_dt = 120, 180, march_dst
    elif now < oct_dst:
        cur_off, next_off, change_dt = 180, 120, oct_dst
    else:
        cur_off, next_off = 120, 180
        change_dt = dst_transition_utc(now.year + 1, 3, 1)

    # UTC_time is a placeholder: tsp -P timeref rewrites it live. Using midnight
    # keeps the file content stable so tsp only reloads it once a day.
    now_s = now.strftime("%Y-%m-%d 00:00:00")
    chg_s = change_dt.strftime("%Y-%m-%d %H:%M:%S")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<tsduck>\n"
        f'  <TDT UTC_time="{now_s}"/>\n'
        f'  <TOT UTC_time="{now_s}">\n'
        "    <local_time_offset_descriptor>\n"
        f'      <region country_code="{escape(country_code)}" country_region_id="0" '
        f'local_time_offset="{cur_off}" time_of_change="{chg_s}" next_time_offset="{next_off}"/>\n'
        "    </local_time_offset_descriptor>\n"
        "  </TOT>\n"
        "</tsduck>\n"
    )


def ch_ts_id(cfg: dict, ch_cfg: dict) -> int:
    return int(ch_cfg.get("ts_id", cfg["ts_id"]))


def build_nit_xml(cfg: dict, ch_cfg: dict, services=None, ts_id=None) -> str:
    """NIT actual for one TS: a channel (one service) or a multiplex (services=[ch_cfg...])."""
    net_id = cfg["network_id"]
    ts_id = ch_ts_id(cfg, ch_cfg) if ts_id is None else ts_id
    on_id = cfg["original_network_id"]
    net_name = escape(cfg["network_name"])
    svc_lines = "".join(f'        <service service_id="{c["service_id"]}" service_type="0x01"/>\n'
                        for c in (services or [ch_cfg]))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<tsduck>\n"
        f'  <NIT version="0" current="true" network_id="{net_id}" actual="true">\n'
        f'    <network_name_descriptor network_name="{net_name}"/>\n'
        f'    <transport_stream transport_stream_id="{ts_id}" original_network_id="{on_id}">\n'
        "      <service_list_descriptor>\n"
        + svc_lines +
        "      </service_list_descriptor>\n"
        "    </transport_stream>\n"
        "  </NIT>\n"
        "</tsduck>\n"
    )


def parse_programmes(ch_cfg: dict, programmes: list, now_utc: datetime.datetime) -> list:
    """XMLTV programmes -> sorted, non-overlapping [event_id, start, seconds, title, desc]."""
    window_start = now_utc - datetime.timedelta(hours=12)
    window_end = now_utc + datetime.timedelta(days=14)
    events = []
    for prog in programmes:
        try:
            s_dt = parse_xmltv_time(prog.get("start", ""))
            e_dt = parse_xmltv_time(prog.get("stop", ""))
        except Exception:
            continue
        if e_dt < window_start or s_dt > window_end:
            continue
        dur = int((e_dt - s_dt).total_seconds())
        if dur <= 0:
            continue
        t_el = prog.find("title")
        d_el = prog.find("desc")
        title = (t_el.text or "").strip() if t_el is not None else ch_cfg["service_name"]
        desc = (d_el.text or "").strip() if d_el is not None else ""
        if not title:
            title = ch_cfg["service_name"]
        events.append([stable_event_id(s_dt), s_dt, dur, title, desc])

    # DVB forbids overlapping events in one service.
    events.sort(key=lambda e: e[1])  # stable: XMLTV order kept for equal starts
    clean = []
    for ev in events:
        if clean:
            prev = clean[-1]
            if ev[1] == prev[1]:
                warn_once(f"{ch_cfg['service_name']}: duplicate start {ev[1]} "
                          f"('{prev[3]}' kept, '{ev[3]}' dropped)")
                continue
            prev_end = prev[1] + datetime.timedelta(seconds=prev[2])
            if ev[1] < prev_end:
                prev[2] = int((ev[1] - prev[1]).total_seconds())
                warn_once(f"{ch_cfg['service_name']}: '{prev[3]}' trimmed to end at "
                          f"{ev[1]} (overlaps '{ev[3]}')")
        clean.append(ev)
    return clean


def event_xml(cfg: dict, eid: int, s_dt, dur: int, title: str, desc: str, running: bool) -> list:
    country = escape(cfg.get("country_code", "EST"))
    rating = max(0, int(cfg.get("parental_age", 16)) - 3)
    return [
        f'    <event event_id="{eid}" start_time="{s_dt:%Y-%m-%d %H:%M:%S}" duration="{format_duration_hms(dur)}" '
        f'running_status="{"running" if running else "not-running"}" CA_mode="false">',
        '      <short_event_descriptor language_code="eng">',
        f"        <event_name>{escape(title[:250])}</event_name>",
        f"        <text>{escape(desc[:250])}</text>",
        "      </short_event_descriptor>",
        "      <content_descriptor>",
        '        <content content_nibble_level_1="6" content_nibble_level_2="1" user_byte="0"/>',
        "      </content_descriptor>",
        "      <parental_rating_descriptor>",
        f'        <country country_code="{country}" rating="{rating}"/>',
        "      </parental_rating_descriptor>",
        "    </event>",
    ]


def eit_open(cfg: dict, ch_cfg: dict, version: int) -> str:
    return (f'  <EIT type="pf" version="{version}" current="true" actual="true" '
            f'service_id="{ch_cfg["service_id"]}" transport_stream_id="{ch_ts_id(cfg, ch_cfg)}" '
            f'original_network_id="{cfg["original_network_id"]}">')


def build_schedule_xml(cfg: dict, ch_cfg: dict, events: list, now_utc: datetime.datetime) -> str:
    """EIT schedule (programmes only) for `tsp -P eitinject --actual-schedule`."""
    # eitinject keeps its EPG in 3-hour segments starting at today's 00:00 UTC
    # and purges anything that started earlier on its next regeneration, even
    # an event still on air. Clamp such events to start at midnight; event_id
    # stays derived from the real start time.
    midnight = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<tsduck>", eit_open(cfg, ch_cfg, 0)]
    for eid, s_dt, dur, title, desc in events:
        end = s_dt + datetime.timedelta(seconds=dur)
        if s_dt < midnight < end:
            s_dt, dur = midnight, int((end - midnight).total_seconds())
        lines += event_xml(cfg, eid, s_dt, dur, title, desc, s_dt <= now_utc < end)
    lines += ["  </EIT>", "</tsduck>", ""]
    return "\n".join(lines)


def song_identity(cfg: dict, ch_key: str, song: str, now_utc: datetime.datetime):
    """(event_id, start) of the now-playing song, stable until the song TEXT changes.

    Keyed on the title, not the file mtime: a feed that rewrites nowplaying.txt
    with the same title must not start a new EIT event every poll.
    """
    path = os.path.join(cfg["runtime_dir"], "nowplaying_state.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    cur = state.get(ch_key)
    if cur and cur.get("song") == song:
        return cur["eid"], datetime.datetime.fromisoformat(cur["start"])
    eid = (cur["eid"] % 15) + 1 if cur else 1     # 1-15 are reserved for songs
    start = now_utc.replace(microsecond=0)
    state[ch_key] = {"song": song, "eid": eid, "start": start.isoformat()}
    atomic_write(path, json.dumps(state))
    return eid, start



def build_pf(cfg: dict, ch_key: str, ch_cfg: dict, events: list, now_utc: datetime.datetime):
    """EIT present/following events and the next time they must be recomputed.

    Present is the current song for nowplaying_duration_seconds (default 240)
    after the now-playing file changes - "<song> on <channel>", as the old
    update_eit_*.py scripts did - otherwise the scheduled programme. Following
    is the next scheduled programme.
    """
    name = ch_cfg["service_name"]
    boundaries = []
    current = None
    nxt = None
    for ev in events:
        end = ev[1] + datetime.timedelta(seconds=ev[2])
        if ev[1] <= now_utc < end:
            current = ev
        elif ev[1] > now_utc:
            nxt = ev
            break
    if current is not None:
        boundaries.append(current[1] + datetime.timedelta(seconds=current[2]))
    if nxt is not None:
        boundaries.append(nxt[1])

    present = None
    np_file = ch_cfg.get("nowplaying_file", "")
    np_dur = int(cfg.get("nowplaying_duration_seconds", 240))
    fresh_sec = int(cfg.get("nowplaying_fresh_seconds", 1800))
    if np_file and os.path.exists(np_file):
        with open(np_file, "r", encoding="utf-8", errors="replace") as f:
            song = f.read().strip()
        if song:
            eid, song_start = song_identity(cfg, ch_key, song, now_utc)
            song_end = song_start + datetime.timedelta(seconds=np_dur)
            if current is not None:   # the programme change ends the song event early
                song_end = min(song_end, current[1] + datetime.timedelta(seconds=current[2]))
            elif nxt is not None:
                song_end = min(song_end, nxt[1])
            if song_start <= now_utc < song_end and (now_utc - song_start).total_seconds() <= fresh_sec:
                present = [eid, song_start, int((song_end - song_start).total_seconds()),
                           f"{song} on {name}", name]
                boundaries.append(song_end)

    if present is None and current is not None:
        present = current
    if present is None:   # nothing scheduled right now: a placeholder with the channel name
        p_start = now_utc.replace(minute=0, second=0, microsecond=0)
        p_end = nxt[1] if nxt is not None and nxt[1] > now_utc else p_start + datetime.timedelta(hours=1)
        present = [15, p_start, int((p_end - p_start).total_seconds()), name, ""]
        boundaries.append(p_end)
    future = [b for b in boundaries if b > now_utc]
    return present, nxt, (min(future) if future else None)


def crc32_mpeg(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def dvb_string(text: str, limit: int) -> bytes:
    """DVB text: plain bytes when printable ASCII, else 0x15 + UTF-8 (EN 300 468 annex A)."""
    if all(0x20 <= ord(c) < 0x7F for c in text):
        return text.encode("ascii")[:limit]
    raw = b"\x15" + text.encode("utf-8")
    while len(raw) > limit:  # cut on a character boundary
        text = text[:-1]
        raw = b"\x15" + text.encode("utf-8")
    return raw


def bcd(v: int) -> int:
    return ((v // 10) << 4) | (v % 10)


def event_bytes(cfg: dict, ev, running: bool) -> bytes:
    eid, s_dt, dur, title, desc = ev
    mjd = (s_dt.date() - datetime.date(1858, 11, 17)).days
    dur = max(0, min(dur, 99 * 3600 + 59 * 60 + 59))
    h, rem = divmod(dur, 3600)
    name = dvb_string(title, 120)
    text = dvb_string(desc, 255 - 5 - len(name))
    short = b"eng" + bytes([len(name)]) + name + bytes([len(text)]) + text
    rating = max(0, int(cfg.get("parental_age", 16)) - 3)
    descs = (bytes([0x4D, len(short)]) + short
             + bytes([0x54, 2, 0x61, 0x00])
             + bytes([0x55, 4]) + cfg.get("country_code", "EST").encode()[:3] + bytes([rating]))
    status = 4 if running else 1
    return (eid.to_bytes(2, "big") + mjd.to_bytes(2, "big")
            + bytes([bcd(s_dt.hour), bcd(s_dt.minute), bcd(s_dt.second),
                     bcd(h), bcd(rem // 60), bcd(rem % 60)])
            + ((status << 13) | len(descs)).to_bytes(2, "big") + descs)


def build_pf_sections(cfg: dict, ch_cfg: dict, present, following, version: int) -> bytes:
    """EIT p/f actual as two sections: #0 present, #1 following (EN 300 468 5.2.4)."""
    out = b""
    for num, (ev, running) in enumerate(((present, True), (following, False))):
        body = (int(ch_cfg["service_id"]).to_bytes(2, "big")
                + bytes([0xC1 | ((version & 0x1F) << 1), num, 1])
                + ch_ts_id(cfg, ch_cfg).to_bytes(2, "big") + int(cfg["original_network_id"]).to_bytes(2, "big")
                + bytes([1, 0x4E])
                + (event_bytes(cfg, ev, running) if ev is not None else b""))
        head = bytes([0x4E, 0xF0 | ((len(body) + 4) >> 8), (len(body) + 4) & 0xFF])
        sec = head + body
        out += sec + crc32_mpeg(sec).to_bytes(4, "big")
    return out


def write_pf(cfg: dict, ch_key: str, ch_cfg: dict, present, following, now_utc) -> None:
    """Write <ch>_pf.bin, bumping the EIT version only when the content changes."""
    runtime_dir = cfg["runtime_dir"]
    state_path = os.path.join(runtime_dir, "pf_versions.json")
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    body = build_pf_sections(cfg, ch_cfg, present, following, 0).hex()
    prev = state.get(ch_key, {})
    version = prev.get("version", 0)
    if prev.get("body") != body:
        version = (version + 1) % 32 if "body" in prev else 0
        state[ch_key] = {"version": version, "body": body}
        atomic_write(state_path, json.dumps(state))
    data = build_pf_sections(cfg, ch_cfg, present, following, version)
    path = os.path.join(runtime_dir, f"{ch_key}_pf.bin")
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return
    except OSError:
        pass
    os.makedirs(runtime_dir, exist_ok=True)
    tmp_path = f"{path}.tmp.{os.getpid()}"   # own name per process: units start at once
    with open(tmp_path, "wb") as f:
        f.write(data)
    os.replace(tmp_path, path)


# --------------------------------------------------------------------------- teletext guide

TTX_HAM = [0x15, 0x02, 0x49, 0x5E, 0x64, 0x73, 0x38, 0x2F,   # ETS 300 706 Hamming 8/4
           0xD0, 0xC7, 0x8C, 0x9B, 0xA1, 0xB6, 0xFD, 0xEA]
RED, GREEN, YELLOW, BLUE, MAGENTA, CYAN, WHITE = 1, 2, 3, 4, 5, 6, 7
DOUBLE, BLACK_BG, NEW_BG = 0x0D, 0x1C, 0x1D
# English G0 set differs from ASCII: 0x23 is "£", 0x5F is "#", [ \ ] ^ ` { | } ~ are symbols.
TTX_MAP = {"£": "#", "#": "_", "_": "-", "[": "(", "]": ")", "\\": "/", "^": " ", "`": "'",
           "{": "(", "}": ")", "|": "!", "~": "-", "\u2013": "-", "\u2014": "-", "\u2018": "'",
           "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "..."}


def ttx_text(text: str) -> bytes:
    import unicodedata
    out = []
    for ch in text:
        ch = TTX_MAP.get(ch, ch)
        if len(ch) == 1 and not 0x20 <= ord(ch) < 0x7F:
            ch = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode() or "?"
        out.append(ch)
    return "".join(out).encode("ascii", "replace")


def ttx_parity(data: bytes) -> bytes:
    return bytes(c | (0x80 if bin(c & 0x7F).count("1") % 2 == 0 else 0) for c in data)


def ttx_mrag(mag: int, row: int) -> bytes:
    return bytes([TTX_HAM[(mag & 7) | ((row & 1) << 3)], TTX_HAM[row >> 1]])


def ttx_row(mag: int, row: int, *parts) -> bytes:
    """parts: ints are control codes, str/bytes are text. Padded/cut to 40 columns."""
    raw = b"".join(bytes([p]) if isinstance(p, int) else (p if isinstance(p, bytes) else ttx_text(p))
                   for p in parts)
    return ttx_mrag(mag, row) + ttx_parity(raw[:40].ljust(40, b" "))


def ttx_page_number(n) -> tuple:
    s = str(n)
    if not (len(s) == 3 and s[0] in "12345678" and s[1:].isdigit()):
        raise ValueError(f"teletext page must be 100-899, got {n}")
    return int(s[0]) & 7, int(s[1:], 16)


def ttx_header(mag: int, page: int, *parts) -> bytes:
    # page units/tens, subcode 3F7F (no subpages), control bits clear (parallel, English)
    ctrl = bytes([TTX_HAM[page & 0xF], TTX_HAM[page >> 4], TTX_HAM[0xF], TTX_HAM[0x7],
                  TTX_HAM[0xF], TTX_HAM[0x3], TTX_HAM[0], TTX_HAM[0]])
    raw = b"".join(bytes([p]) if isinstance(p, int) else ttx_text(p) for p in parts)
    return ttx_mrag(mag, 0) + ctrl + ttx_parity(raw[:32].ljust(32, b" "))


def ttx_links(mag: int, pages: list) -> bytes:
    """Packet X/27/0: Fastext links (red, green, yellow, cyan, index, -) for the coloured keys."""
    data = bytes([TTX_HAM[0]])  # designation code 0
    for i in range(6):
        lmag, lpage = pages[i] if i < len(pages) else (mag, 0xFF)
        m = (lmag ^ mag) & 7      # magazine bits are relative to the current magazine
        data += bytes([TTX_HAM[lpage & 0xF], TTX_HAM[lpage >> 4], TTX_HAM[0xF],
                       TTX_HAM[0x7 | ((m & 1) << 3)], TTX_HAM[0xF], TTX_HAM[0x3 | ((m >> 1) << 2)]])
    data += bytes([TTX_HAM[0xF]]) + b"\x00\x00"  # link control: show row 24; page CRC unused
    return ttx_mrag(mag, 27) + data


def guide_tz(cfg: dict):
    tzname = cfg.get("teletext", {}).get("clock_timezone", "")
    if tzname:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(tzname)
        except Exception:
            pass
    return datetime.datetime.now().astimezone().tzinfo


def build_guide_page(cfg: dict, ch_cfg: dict, events: list, now_utc, nav: list) -> list:
    mag, page = ttx_page_number(ch_cfg["teletext_guide_page"])
    tz = guide_tz(cfg)
    utc = datetime.timezone.utc
    now_local = now_utc.replace(tzinfo=utc).astimezone(tz)
    today = now_local.date()
    name = ch_cfg["service_name"]

    def local(dt):
        return dt.replace(tzinfo=utc).astimezone(tz)

    rows = [ttx_header(mag, page, CYAN, ttx_brand(cfg), WHITE, "Guide", " " * 6, WHITE, "00:00:00"),  # clock overwritten live
            ttx_row(mag, 1, BLUE, NEW_BG, WHITE, DOUBLE, " " + name.upper()),
            ttx_row(mag, 2, BLUE, NEW_BG),
            ttx_row(mag, 3, YELLOW, "Today", WHITE, now_local.strftime("%A %d %B")),
            ttx_row(mag, 4, BLUE, "-" * 38)]

    todays = [e for e in events
              if local(e[1] + datetime.timedelta(seconds=e[2])) > now_local and local(e[1]).date() <= today]
    row, last_row = 5, 21
    if todays:
        shown = todays if len(todays) <= last_row - row + 1 else todays[:last_row - row]
        for eid, s_dt, dur, title, desc in shown:
            t = local(s_dt).strftime("%H:%M")
            if s_dt <= now_utc < s_dt + datetime.timedelta(seconds=dur):
                rows.append(ttx_row(mag, row, BLUE, NEW_BG, YELLOW, t + " " + title))
            else:
                rows.append(ttx_row(mag, row, " ", " ", CYAN, t, WHITE, title))
            row += 1
        if len(shown) < len(todays):
            rows.append(ttx_row(mag, row, " ", CYAN, f"...and {len(todays) - len(shown)} more later today"))
            row += 1
    else:
        rows.append(ttx_row(mag, row, WHITE, "No programmes scheduled today."))
        row += 2
        upcoming = [e for e in events if e[1] > now_utc][:6]
        if upcoming:
            rows.append(ttx_row(mag, row, YELLOW, "Coming up"))
            row += 1
            for eid, s_dt, dur, title, desc in upcoming:
                rows.append(ttx_row(mag, row, CYAN, local(s_dt).strftime("%a %d %b %H:%M"), WHITE, title))
                row += 1
    sched = ch_cfg.get("_schedule_page")
    while row <= 23:
        if row == 23 and sched:
            rows.append(ttx_row(mag, row, CYAN, f"Next {schedule_settings(cfg)['days']} days: page {sched}"))
        else:
            rows.append(ttx_row(mag, row))
        row += 1

    # Row 24: coloured Fastext prompts; the first four guide pages get the keys.
    parts, links = [], []
    for i, (pnum, label) in enumerate(nav):
        if i < 4:
            parts += [[RED, GREEN, YELLOW, CYAN][i], label]
            links.append(ttx_page_number(pnum))
        else:
            parts += [WHITE, f"{pnum} {label}"]
    rows.append(ttx_row(mag, 24, *parts))
    links = links[:4] + [ttx_page_number(100)]
    rows.append(ttx_links(mag, links))
    return rows


def ttx_brand(cfg: dict) -> str:
    """Name in the teletext header row: teletext.header, else network_name (max 12 chars)."""
    t = cfg.get("teletext", {})
    return (t.get("header") or cfg.get("network_name") or "Teletext")[:12]


def schedule_settings(cfg: dict) -> dict:
    s = cfg.get("teletext", {}).get("schedule", {})
    return {"enabled": s.get("enabled", True), "page": int(s.get("page", 200)),
            "days": max(1, min(9, int(s.get("days", 7))))}


def ttx_num(n: int) -> tuple:
    return ttx_page_number(n)


def build_schedule_pages(cfg: dict, chans: list, events_by_channel: dict, now_utc) -> list:
    """7-day schedule: index on <page> (200), channel i on <page>+10*(i+1)+day
    (210 = first channel today, 211 tomorrow ...). Returns a list of page byte strings."""
    st = schedule_settings(cfg)
    base, days = st["page"], st["days"]
    tz = guide_tz(cfg)
    utc = datetime.timezone.utc
    now_local = now_utc.replace(tzinfo=utc).astimezone(tz)
    today = now_local.date()
    brand = ttx_brand(cfg)

    def local(dt):
        return dt.replace(tzinfo=utc).astimezone(tz)

    def ch_page(i, d):
        return base + 10 * (i + 1) + d

    pages = []
    names = [c["service_name"] for _, c in chans]
    short = [n.split()[-1] for n in names]   # "Example Rock" -> "Rock", as on the daily guide keys

    # --- index page
    mag, pg = ttx_num(base)
    day_labels = [(today + datetime.timedelta(days=d)).strftime("%a") for d in range(days)]
    rows = [ttx_header(mag, pg, CYAN, brand, WHITE, "Schedule", " " * 3, WHITE, "00:00:00"),
            ttx_row(mag, 1, BLUE, NEW_BG, WHITE, DOUBLE, f" {days} DAY SCHEDULE"),
            ttx_row(mag, 2, BLUE, NEW_BG),
            ttx_row(mag, 3, WHITE, "Enter a page number to see a day."),
            ttx_row(mag, 4),
            ttx_row(mag, 5, " " * 9, YELLOW, " ".join(f"{x:<3}" for x in day_labels))]
    row = 6
    for i, n in enumerate(short):
        if row > 20:
            break
        rows.append(ttx_row(mag, row, WHITE, f"{n[:9]:<9}", CYAN, " ".join(str(ch_page(i, d)) for d in range(days))))
        row += 1
    guide = sorted(int(c["teletext_guide_page"]) for _, c in chans)
    rows.append(ttx_row(mag, row))
    row += 1
    if guide:
        rng = f"{guide[0]}-{guide[-1]}" if len(guide) > 1 else str(guide[0])
        rows.append(ttx_row(mag, row, WHITE, "What's on now:", CYAN, f"pages {rng}"))
        row += 1
    rows.append(ttx_row(mag, row, WHITE, "On a day page the coloured keys go to"))
    rows.append(ttx_row(mag, row + 1, WHITE, "the", RED, "previous", WHITE, "/", GREEN, "next day,", YELLOW, "next channel"))
    row += 2
    while row <= 23:
        rows.append(ttx_row(mag, row))
        row += 1
    parts, links = [], []
    for i, n in enumerate(short[:4]):
        parts += [[RED, GREEN, YELLOW, CYAN][i], n[:8]]
        links.append(ttx_num(ch_page(i, 0)))
    rows.append(ttx_row(mag, 24, *parts))
    rows.append(ttx_links(mag, links + [ttx_num(100)] * (4 - len(links)) + [ttx_num(100)]))
    pages.append(b"".join(rows))

    # --- one page per channel and day
    for i, (k, c) in enumerate(chans):
        evs = events_by_channel.get(k, [])
        for d in range(days):
            pnum = ch_page(i, d)
            if pnum > 899 or str(pnum)[1] > "9":
                warn_once(f"teletext schedule: page {pnum} out of range, skipped")
                continue
            mag, pg = ttx_num(pnum)
            day = today + datetime.timedelta(days=d)
            label = "Today" if d == 0 else "Tomorrow" if d == 1 else day.strftime("%A")
            rows = [ttx_header(mag, pg, CYAN, brand, WHITE, "Schedule", " " * 3, WHITE, "00:00:00"),
                    ttx_row(mag, 1, BLUE, NEW_BG, WHITE, DOUBLE, " " + c["service_name"].upper()[:36]),
                    ttx_row(mag, 2, BLUE, NEW_BG),
                    ttx_row(mag, 3, YELLOW, label, WHITE, day.strftime("%a %d %B" if d < 2 else "%d %B"))]
            if d == 0:   # today: what is still to come (and what is on now)
                todays = [e for e in evs if local(e[1]).date() <= day
                          and local(e[1] + datetime.timedelta(seconds=e[2])) > now_local]
            else:
                todays = [e for e in evs if local(e[1]).date() == day]
            row, last = 4, 22
            if not todays:
                rows.append(ttx_row(mag, row, WHITE, "No programmes listed for this day." if d else "Nothing more today."))
                row += 1
            shown = todays if len(todays) <= last - row + 1 else todays[:last - row]
            for eid, s_dt, dur, title, desc in shown:
                t = local(s_dt).strftime("%H:%M")
                if d == 0 and s_dt <= now_utc < s_dt + datetime.timedelta(seconds=dur):
                    rows.append(ttx_row(mag, row, BLUE, NEW_BG, YELLOW, t + " " + title))
                else:
                    rows.append(ttx_row(mag, row, " ", " ", CYAN, t, WHITE, title))
                row += 1
            if len(shown) < len(todays):
                rows.append(ttx_row(mag, row, " ", CYAN, f"...and {len(todays) - len(shown)} more"))
                row += 1
            while row <= 23:
                rows.append(ttx_row(mag, row))
                row += 1
            prev_p = ch_page(i, d - 1) if d > 0 else base
            next_p = ch_page(i, d + 1) if d < days - 1 else base
            next_c = ch_page((i + 1) % len(chans), d)
            nxt = short[(i + 1) % len(chans)][:8]
            rows.append(ttx_row(mag, 24, RED, "Prev day", GREEN, "Next day", YELLOW, nxt, CYAN, "Index"))
            rows.append(ttx_links(mag, [ttx_num(prev_p), ttx_num(next_p), ttx_num(next_c), ttx_num(base), ttx_num(100)]))
            pages.append(b"".join(rows))
    return pages


def write_teletext_guide(cfg: dict, events_by_channel: dict, now_utc) -> None:
    """Render teletext_guide_page for every channel that has one into <runtime>/teletext_guide.t42."""
    chans = [(k, c) for k, c in cfg["channels"].items()
             if c.get("teletext_guide_page") and c.get("enabled", True)]
    path = os.path.join(cfg["runtime_dir"], "teletext_guide.t42")
    if not chans:
        if os.path.exists(path):
            os.remove(path)
        return
    chans.sort(key=lambda kc: int(kc[1]["teletext_guide_page"]))
    nav = [(c["teletext_guide_page"], c["service_name"].split()[-1]) for _, c in chans]
    st = schedule_settings(cfg)
    data = b""
    for i, (k, c) in enumerate(chans):
        try:
            cc = dict(c)
            if st["enabled"]:
                cc["_schedule_page"] = st["page"] + 10 * (i + 1)
            data += b"".join(build_guide_page(cfg, cc, events_by_channel.get(k, []), now_utc, nav))
        except ValueError as exc:
            warn_once(f"{c['service_name']}: {exc}")
    if st["enabled"]:
        try:
            data += b"".join(build_schedule_pages(cfg, chans, events_by_channel, now_utc))
        except ValueError as exc:
            warn_once(f"teletext schedule: {exc}")
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return
    except OSError:
        pass
    tmp_path = f"{path}.tmp.{os.getpid()}"   # own name per process: units start at once
    with open(tmp_path, "wb") as f:
        f.write(data)
    os.replace(tmp_path, path)


def generate_all(cfg: dict):
    """Generate SI and EIT XML files for all channels; return the next p/f boundary (UTC)."""
    runtime_dir = cfg["runtime_dir"]
    # XMLTV files: the global epg_xml, plus each channel's own epg_url (fetched by
    # fetcher.py). Each file is parsed once; programmes are looked up per file + id.
    progs_by_file: dict[str, dict] = {}
    for path in {channel_epg_path(cfg, c) for c in cfg["channels"].values()}:
        progs: dict[str, list] = {}
        if os.path.exists(path):
            try:
                for prog in ET.parse(path).getroot().findall("programme"):
                    cid = prog.get("channel")
                    if cid:
                        progs.setdefault(cid, []).append(prog)
            except ET.ParseError as exc:
                warn_once(f"cannot read XMLTV {path}: {exc}")
        progs_by_file[path] = progs

    now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    tdt_xml = build_tdt_tot_xml(cfg.get("country_code", "EST"))
    atomic_write(os.path.join(runtime_dir, "tdt_tot.xml"), tdt_xml)

    next_boundary = None
    events_by_channel = {}
    for ch_key, ch_cfg in cfg["channels"].items():
        nit_xml = build_nit_xml(cfg, ch_cfg)
        atomic_write(os.path.join(runtime_dir, f"{ch_key}_nit.xml"), nit_xml)
        write_versioned(os.path.join(runtime_dir, f"{ch_key}_sdt.xml"),
                        lambda v, c=ch_cfg: build_sdt_xml(cfg, [c], ch_ts_id(cfg, c), v, eit=False))
        if biss_on(ch_cfg, "http") or biss_on(ch_cfg, "srt"):   # SDT of the scrambled outputs
            write_versioned(os.path.join(runtime_dir, f"{ch_key}_sdt_ca.xml"),
                            lambda v, c=ch_cfg: build_sdt_xml(cfg, [c], ch_ts_id(cfg, c), v, eit=False,
                                                              ca={c["service_id"]}))
        if ch_cfg.get("hbbtv"):
            write_versioned(os.path.join(runtime_dir, f"{ch_key}_ait.xml"),
                            lambda v, k=ch_key, c=ch_cfg: build_ait_xml(cfg, k, c, v))

        events = parse_programmes(ch_cfg, progs_by_file.get(channel_epg_path(cfg, ch_cfg), {}).get(ch_cfg["xmltv_id"], []), now_utc)
        events_by_channel[ch_key] = events
        schedule = build_schedule_xml(cfg, ch_cfg, events, now_utc)
        atomic_write(os.path.join(runtime_dir, f"eit_{ch_key}", "schedule.xml"), schedule)
        # eitinject takes one --files wildcard: multiplexes get a folder with all members' schedules
        for name, m in cfg.get("multiplexes", {}).items():
            if ch_key in m.get("channels", []):
                atomic_write(os.path.join(runtime_dir, f"mux_{name}_eit", f"{ch_key}.xml"), schedule)
        present, following, boundary = build_pf(cfg, ch_key, ch_cfg, events, now_utc)
        write_pf(cfg, ch_key, ch_cfg, present, following, now_utc)
        if boundary is not None and (next_boundary is None or boundary < next_boundary):
            next_boundary = boundary
    write_teletext_guide(cfg, events_by_channel, now_utc)

    # Per multiplex: NIT, PAT and SDT listing all of its services (run_mux.sh
    # injects these; the members' own PSI/SI is not merged, which is far cheaper).
    for name, m in cfg.get("multiplexes", {}).items():
        members = [cfg["channels"][k] for k in m.get("channels", []) if k in cfg["channels"]]
        if members:
            ts_id = int(m["ts_id"])
            atomic_write(os.path.join(runtime_dir, f"mux_{name}_nit.xml"),
                         build_nit_xml(cfg, members[0], services=members, ts_id=ts_id))
            atomic_write(os.path.join(runtime_dir, f"mux_{name}_pat.xml"), build_mux_pat_xml(members, ts_id))
            write_versioned(os.path.join(runtime_dir, f"mux_{name}_sdt.xml"),
                            lambda v, members=members, ts_id=ts_id, var="http" if m.get("variant", "mp2") == "mp2" else "srt":
                            build_sdt_xml(cfg, members, ts_id, v,
                                          ca={c["service_id"] for c in members if biss_on(c, var)}))
    try:
        build_redbutton(cfg)
    except Exception as exc:   # never let the red button stop the SI/EIT
        warn_once(f"red button: {exc}")
    return next_boundary


def build_mux_pat_xml(members: list, ts_id: int) -> str:
    progs = "".join(f'    <service service_id="{c["service_id"]}" program_map_PID="{c["pmt_pid"]}"/>\n'
                    for c in members)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<tsduck>\n'
            f'  <PAT version="0" current="true" transport_stream_id="{ts_id}" network_PID="16">\n'
            + progs + "  </PAT>\n</tsduck>\n")


def biss_on(c: dict, variant: str) -> bool:
    """Is the channel's feed for this variant ('http' = MP2 / 'srt' = AAC) BISS-scrambled?"""
    return bool(str(c.get("biss_key", "")).strip()) and c.get("biss_http" if variant == "http" else "biss_srt", True)


def build_sdt_xml(cfg: dict, members: list, ts_id: int, version: int = 0, eit: bool = True, ca=()) -> str:
    """SDT actual for one TS: a channel (one service, eit=False as ffmpeg/tsp sdt made it
    before) or a multiplex. Written to a file tsp re-reads, so a rename goes on air live.
    Each service's provider is its own service_provider, else the global one."""
    q = {'"': "&quot;"}
    flags = "true" if eit else "false"
    svcs = "".join(
        f'    <service service_id="{c["service_id"]}" EIT_schedule="{flags}" EIT_present_following="{flags}" '
        f'running_status="running" CA_mode="{"true" if c["service_id"] in ca else "false"}">\n'
        f'      <service_descriptor service_type="0x01" '
        f'service_provider_name="{escape(c.get("service_provider") or cfg.get("service_provider", ""), q)}" '
        f'service_name="{escape(c["service_name"], q)}"/>\n'
        "    </service>\n" for c in members)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<tsduck>\n'
            f'  <SDT version="{version}" current="true" transport_stream_id="{ts_id}" '
            f'original_network_id="{cfg["original_network_id"]}" actual="true">\n'
            + svcs + "  </SDT>\n</tsduck>\n")


def build_ait_xml(cfg: dict, ch_key: str, ch_cfg: dict, version: int = 0) -> str:
    """HbbTV AIT for a channel with "hbbtv": true: one autostart app, the red button page
    on this server (<public_base_url>/redbutton/, or hbbtv.base_url)."""
    h = cfg.get("hbbtv", {})
    base = h.get("base_url") or cfg.get("http", {}).get("public_base_url", "").rstrip("/") + "/redbutton/"
    q = {'"': "&quot;"}
    org, app = int(h.get("org_id", 1)), int(ch_cfg["service_id"])
    name = escape(h.get("app_name", "Text"), q)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<tsduck>\n'
            f'  <AIT version="{version}" current="true" application_type="0x0010" test_application_flag="false">\n'
            '    <application control_code="0x01">\n'
            f'      <application_identifier organization_id="{org}" application_id="{app}"/>\n'
            '      <transport_protocol_descriptor transport_protocol_label="1">\n'
            f'        <http><url base="{escape(base, q)}"/></http>\n'
            '      </transport_protocol_descriptor>\n'
            '      <application_descriptor service_bound="true" visibility="3" application_priority="1">\n'
            '        <profile application_profile="0x0000" version="1.1.1"/>\n'
            '        <transport_protocol label="1"/>\n'
            '      </application_descriptor>\n'
            f'      <application_name_descriptor><language code="eng" application_name="{name}"/></application_name_descriptor>\n'
            f'      <simple_application_location_descriptor initial_path="index.html?ch={ch_key}"/>\n'
            '    </application>\n  </AIT>\n</tsduck>\n')


def build_redbutton(cfg: dict) -> None:
    """Red button web files (app + each hbbtv channel's pages) for nginx to serve."""
    chans = {k: c for k, c in cfg["channels"].items() if c.get("hbbtv") and c.get("enabled", True)}
    web = cfg.get("hbbtv", {}).get("web_dir", "/var/lib/lulzycast/redbutton")
    if not chans and not os.path.isdir(web):
        return
    import redbutton
    redbutton.install_app(web)
    t = cfg.get("teletext", {})
    guide = os.path.join(cfg["runtime_dir"], "teletext_guide.t42")
    for k, c in chans.items():
        files = [f for f in (c.get("teletext_file", t.get("file", "")), guide) if f]
        redbutton.build_channel(web, k, files, t.get("header") or cfg.get("network_name", ""))
    for name in os.listdir(web):
        if os.path.isdir(os.path.join(web, name)) and name not in chans:
            redbutton.remove_channel(web, name)


def write_versioned(path: str, make) -> None:
    """Write make(version) to path. The version only goes up (mod 32) when the table
    really changes: receivers only re-read a table whose version number changed."""
    version = 0
    try:
        with open(path, "r", encoding="utf-8") as f:
            old = f.read()
        m = re.search(r'<(?:SDT|AIT)\b[^>]*? version="(\d+)"', old)
        if m:
            version = int(m.group(1))
            if old == make(version):
                return
            version = (version + 1) % 32
    except OSError:
        pass
    atomic_write(path, make(version))


def channel_epg_path(cfg: dict, ch_cfg: dict) -> str:
    """XMLTV file of a channel: its own epg_url's cached copy, else the global epg_xml."""
    url = ch_cfg.get("epg_url")
    if not url:
        return cfg["epg_xml"]
    import hashlib
    d = cfg.get("epg_cache_dir", "/var/lib/lulzycast/epg")
    return os.path.join(d, hashlib.sha1(url.encode()).hexdigest()[:16] + ".xml")


def watched_mtimes(cfg: dict) -> dict[str, float]:
    """Return mtimes for XMLTV and all channel nowplaying files."""
    paths = [cfg["epg_xml"]] + [channel_epg_path(cfg, c) for c in cfg["channels"].values()]
    for ch_cfg in cfg["channels"].values():
        np = ch_cfg.get("nowplaying_file")
        if np:
            paths.append(np)
    return {p: (os.path.getmtime(p) if os.path.exists(p) else -1.0) for p in paths}


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate TSDuck SI/EIT XML tables")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--watch", action="store_true", help="Poll for XMLTV/nowplaying changes")
    parser.add_argument("--interval", type=float, default=2.0, help="Poll interval seconds")
    args = parser.parse_args()

    with open(args.config, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    boundary = generate_all(cfg)
    if not args.watch:
        return 0

    # channels.json itself too, so a rename reaches the SDT within seconds
    def mtimes(cfg):
        return watched_mtimes(cfg) | {args.config: os.path.getmtime(args.config)}

    last_mtimes = mtimes(cfg)
    last_refresh = time.monotonic()
    while True:
        time.sleep(args.interval)
        try:
            cur_mtimes = mtimes(cfg)
        except OSError:   # channels.json being replaced: next round
            continue
        now_utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
        # Regenerate on input changes, at the next present/following boundary
        # (song event or programme ending) and every 30 s (schedule running
        # status, old events pruned, TOT DST state). Files are only rewritten
        # when their content actually changes.
        if (cur_mtimes != last_mtimes or (boundary is not None and now_utc >= boundary)
                or (time.monotonic() - last_refresh) >= 30):
            try:
                with open(args.config, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                boundary = generate_all(cfg)
                last_mtimes = cur_mtimes
                last_refresh = time.monotonic()
            except Exception as exc:
                print(f"EPG regeneration error: {exc}", file=sys.stderr, flush=True)


if __name__ == "__main__":
    sys.exit(main())
