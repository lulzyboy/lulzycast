#!/usr/bin/env python3
"""Read the TV guide off a broadcast multiplex and write it as XMLTV.

Used by tuners.py: it captures the guide PIDs of a running tuner into a small .ts file,
then this module turns them into events.

  - DVB EIT (PID 0x12, table ids 0x4E-0x6F): the standard guide, used by Freeview,
    most satellite channels and cable. Present/following and schedule, actual and other.
  - Text in every DVB character table (EN 300 468 annex A). Compressed text (0x1F, as
    used by Freeview HD and Freesat) needs decoding tables: see `decoders`.

  - OpenTV (Sky UK): the 7-day guide on PIDs 0x30-0x37 (titles) and 0x40-0x47
    (summaries), mapped to services through the BAT (PID 0x11). See OPENTV.

The decoding tables for compressed text are not ours to publish: `fetch-tables`
downloads them (from tvheadend, GPL, pinned to one commit) onto the server at install.

  dvb_epg.py <capture.ts> [--provider sky_uk] [--json]   print what's in a capture
  dvb_epg.py fetch-tables <dir>                          download the decoding tables
"""
import codecs, datetime, json, os, re, sys, unicodedata
from xml.sax.saxutils import escape, quoteattr

EIT_PID = 0x12
FREESAT_PIDS = (3002, 3003)   # Freesat's own EIT (now/next, schedule): standard tables, own PIDs

# ------------------------------------------------------------------ TS -> sections

def sections(path, pids):
    """Yield (pid, section bytes) for every complete, CRC-valid section on `pids`."""
    bufs = {}
    with open(path, "rb") as f:
        data = f.read()
    for i in range(0, len(data) - 187, 188):
        p = data[i:i + 188]
        if p[0] != 0x47:
            continue
        pid = ((p[1] & 0x1F) << 8) | p[2]
        if pid not in pids or p[1] & 0x80:               # transport error
            continue
        afc = (p[3] >> 4) & 3
        if not afc & 1:
            continue
        off = 4 + (1 + p[4] if afc & 2 else 0)
        if off >= 188:
            continue
        payload = p[off:]
        pusi = p[1] & 0x40
        cc = p[3] & 0x0F
        st = bufs.get(pid)
        if st and st["cc"] is not None and cc != (st["cc"] + 1) & 0x0F:
            if cc == st["cc"]:
                continue                                 # duplicate packet
            st["buf"] = None                             # lost one: drop the half section
        if pusi:
            ptr = payload[0]
            rest = payload[1:]
            if st and st["buf"] is not None:
                st["buf"] += rest[:ptr]
                yield from _drain(pid, st)
            st = bufs[pid] = {"buf": bytearray(rest[ptr:]), "cc": cc}
            yield from _drain(pid, st)
        elif st and st["buf"] is not None:
            st["buf"] += payload
            st["cc"] = cc
            yield from _drain(pid, st)
        if pid in bufs:
            bufs[pid]["cc"] = cc


def _drain(pid, st):
    buf = st["buf"]
    while len(buf) >= 3 and buf[0] != 0xFF:
        n = 3 + (((buf[1] & 0x0F) << 8) | buf[2])
        if len(buf) < n:
            return
        sec = bytes(buf[:n])
        del buf[:n]
        if not (sec[1] & 0x80) or crc32(sec) == 0:      # long sections carry a CRC
            yield pid, sec
    if buf and buf[0] == 0xFF:
        st["buf"] = None                                 # stuffing: rest of packet unused


_CRC = []
for _i in range(256):
    _c = _i << 24
    for _ in range(8):
        _c = ((_c << 1) ^ 0x04C11DB7) if _c & 0x80000000 else (_c << 1)
    _CRC.append(_c & 0xFFFFFFFF)


def crc32(b):
    c = 0xFFFFFFFF
    for x in b:
        c = ((c << 8) & 0xFFFFFFFF) ^ _CRC[((c >> 24) ^ x) & 0xFF]
    return c


# ------------------------------------------------------------------ text (EN 300 468 annex A)

# Table 00: ISO/IEC 6937 (+ euro). 0xC1-0xCF are accents that come *before* the letter.
_6937 = {
    0xA0: "\u00a0", 0xA1: "¡", 0xA2: "¢", 0xA3: "£", 0xA4: "€", 0xA5: "¥", 0xA6: "#", 0xA7: "§",
    0xA8: "¤", 0xA9: "‘", 0xAA: "“", 0xAB: "«", 0xAC: "←", 0xAD: "↑", 0xAE: "→", 0xAF: "↓",
    0xB0: "°", 0xB1: "±", 0xB2: "²", 0xB3: "³", 0xB4: "×", 0xB5: "µ", 0xB6: "¶", 0xB7: "·",
    0xB8: "÷", 0xB9: "’", 0xBA: "”", 0xBB: "»", 0xBC: "¼", 0xBD: "½", 0xBE: "¾", 0xBF: "¿",
    0xD0: "―", 0xD1: "¹", 0xD2: "®", 0xD3: "©", 0xD4: "™", 0xD5: "♪", 0xD6: "¬", 0xD7: "¦",
    0xDC: "⅛", 0xDD: "⅜", 0xDE: "⅝", 0xDF: "⅞",
    0xE0: "Ω", 0xE1: "Æ", 0xE2: "Đ", 0xE3: "ª", 0xE4: "Ħ", 0xE6: "Ĳ", 0xE7: "Ŀ", 0xE8: "Ł",
    0xE9: "Ø", 0xEA: "Œ", 0xEB: "º", 0xEC: "Þ", 0xED: "Ŧ", 0xEE: "Ŋ", 0xEF: "ŉ",
    0xF0: "ĸ", 0xF1: "æ", 0xF2: "đ", 0xF3: "ð", 0xF4: "ħ", 0xF5: "ı", 0xF6: "ĳ", 0xF7: "ŀ",
    0xF8: "ł", 0xF9: "ø", 0xFA: "œ", 0xFB: "ß", 0xFC: "þ", 0xFD: "ŧ", 0xFE: "ŋ", 0xFF: "\u00ad",
}
_ACCENT = {0xC1: "\u0300", 0xC2: "\u0301", 0xC3: "\u0302", 0xC4: "\u0303", 0xC5: "\u0304",
           0xC6: "\u0306", 0xC7: "\u0307", 0xC8: "\u0308", 0xCA: "\u030a", 0xCB: "\u0327",
           0xCD: "\u030b", 0xCE: "\u0328", 0xCF: "\u030c"}


def _iso6937(b):
    out, i = [], 0
    while i < len(b):
        x = b[i]
        if x in _ACCENT and i + 1 < len(b):
            out.append(unicodedata.normalize("NFC", chr(b[i + 1]) + _ACCENT[x]))
            i += 2
            continue
        out.append(chr(x) if x < 0x80 else _6937.get(x, ""))
        i += 1
    return "".join(out)


# Compressed text (first byte 0x1F, then an encoding id). Decoders register here:
# encoding id -> function(bytes after the id) -> str. Freeview HD and Freesat use
# ids 1 and 2 (Huffman, published decoding tables); see tuner_epg_tables in tuners.py.
decoders = {}
TABLES_DIR = os.environ.get("LULZYCAST_EPG_TABLES", "/opt/lulzycast/share/epg")


def _freesat_decoder(table):
    """Freesat/Freeview Huffman (EN 300 468 A.2, encoding ids 1 and 2). Each character's
    code depends on the one before it: `table[prev]` lists (value, bits, next), and the
    first entry whose top `bits` bits match the stream wins (the order matters: each list
    ends with 1-bit catch-alls meaning "escape"). Next 0 ends the string; next 1 is an
    escape: raw 8-bit bytes follow, up to and including the first ASCII one. Returns the
    plain bytes, which are then an ordinary DVB string."""
    ctxs = [[(((0xFFFFFFFF << (32 - b)) & 0xFFFFFFFF), v, b, n) for v, b, n in entries] for entries in table]

    def decode(data):
        buf = bytes(data) + b"\0" * 8                 # the encoder pads with zeros
        total = len(data) * 8 + 32
        pos, prev, out = 0, 0, bytearray()

        def window(p, n=32):
            q = p >> 3
            w = int.from_bytes(buf[q:q + 5], "big") >> (8 - (p & 7))
            return (w & 0xFFFFFFFF) >> (32 - n)

        while pos < total:
            if prev == 1:                                # escaped: literal bytes
                ch = window(pos, 8)
                pos += 8
                if ch & 0x80:
                    out.append(ch)
                    continue
                if ch == 0:
                    break
                if ch >= 0x20 or ch == 0x0A:
                    out.append(ch)
                prev = ch
                continue
            if prev >= len(ctxs):
                break
            w = window(pos)
            for mask, v, b, n in ctxs[prev]:
                if w & mask == v:
                    break
            else:
                break                                    # broken stream: keep what we have
            pos += b
            if n == 0:
                break
            if n != 1:
                out.append(n)
            prev = n
        return bytes(out)
    return decode


def load_tables(d=TABLES_DIR):
    """Register the Freesat/Freeview decoders if their tables are installed."""
    try:
        with open(os.path.join(d, "freesat_huffman.json"), encoding="utf-8") as f:
            t = json.load(f)
        for k in ("1", "2"):
            decoders[int(k)] = _freesat_decoder(t[k])
        return True
    except (OSError, ValueError, KeyError):
        return False


def text(b):
    """Decode a DVB string to str. Control codes: 0x8A is a line break; 0x86/0x87
    (emphasis on/off) and the rest of 0x80-0x9F are dropped."""
    if not b:
        return ""
    x = b[0]
    try:
        if x >= 0x20:
            s = _iso6937(b)
        elif 0x01 <= x <= 0x0B:
            s = b[1:].decode(f"iso8859-{x + 4}", "replace")
        elif x == 0x10 and len(b) >= 3:
            s = b[3:].decode(f"iso8859-{b[2]}", "replace")
        elif x == 0x11:
            s = b[1:].decode("utf-16-be", "replace")
        elif x == 0x13:
            s = b[1:].decode("gb2312", "replace")
        elif x == 0x14:
            s = b[1:].decode("big5", "replace")
        elif x == 0x15:
            s = b[1:].decode("utf-8", "replace")
        elif x == 0x1F and len(b) >= 2:
            d = decoders.get(b[1])
            if not d:
                return ""                                 # can't read it: leave it out
            raw = d(b[2:])
            if not raw or raw[0] == 0x1F:
                return ""
            if raw[0] < 0x20:
                return text(raw)                          # names its own character set
            try:
                s = bytes(raw).decode("utf-8")            # Freesat/Freeview HD send UTF-8 here
            except UnicodeDecodeError:
                return text(raw)
        else:
            s = _iso6937(b[1:])
    except (LookupError, ValueError):
        s = b[1:].decode("latin-1", "replace")
    s = s.replace("\x8a", "\n").replace("\ue08a", "\n")
    s = re.sub("[\x00-\x09\x0b-\x1f\x7f-\x9f\ue080-\ue09f]", "", s)
    return s.strip()


# ------------------------------------------------------------------ EIT

GENRES = {1: "Movie / Drama", 2: "News / Current affairs", 3: "Show / Game show", 4: "Sports",
          5: "Children's / Youth", 6: "Music / Ballet / Dance", 7: "Arts / Culture",
          8: "Social / Political issues / Economics", 9: "Education / Science / Factual",
          10: "Leisure hobbies"}


def _bcd(x):
    return (x >> 4) * 10 + (x & 0x0F)


def mjd_utc(b):
    """5-byte MJD + BCD hh:mm:ss -> aware UTC datetime (None if undefined)."""
    if b == b"\xff" * 5:
        return None
    mjd = (b[0] << 8) | b[1]
    d = datetime.datetime(1858, 11, 17, tzinfo=datetime.timezone.utc) + datetime.timedelta(days=mjd)
    return d + datetime.timedelta(hours=_bcd(b[2]), minutes=_bcd(b[3]), seconds=_bcd(b[4]))


def eit_header(sec):
    """(onid, tsid, sid) of an EIT section, without decoding its events."""
    return (sec[10] << 8) | sec[11], (sec[8] << 8) | sec[9], (sec[3] << 8) | sec[4]


def parse_eit(sec):
    """One EIT section -> (onid, tsid, sid, table_id, [events])."""
    tid = sec[0]
    sid = (sec[3] << 8) | sec[4]
    tsid = (sec[8] << 8) | sec[9]
    onid = (sec[10] << 8) | sec[11]
    end = len(sec) - 4
    i = 14
    events = []
    while i + 12 <= end:
        eid = (sec[i] << 8) | sec[i + 1]
        start = mjd_utc(sec[i + 2:i + 7])
        dur = sec[i + 7:i + 10]
        secs = _bcd(dur[0]) * 3600 + _bcd(dur[1]) * 60 + _bcd(dur[2])
        dl = ((sec[i + 10] & 0x0F) << 8) | sec[i + 11]
        d = sec[i + 12:i + 12 + dl]
        i += 12 + dl
        if not start or not secs:
            continue
        ev = {"id": eid, "start": start, "stop": start + datetime.timedelta(seconds=secs)}
        ext = {}
        j = 0
        while j + 2 <= len(d):
            tag, ln = d[j], d[j + 1]
            body = d[j + 2:j + 2 + ln]
            j += 2 + ln
            if tag == 0x4D and len(body) >= 5:            # short event
                ev["lang"] = body[0:3].decode("latin-1", "replace").lower()
                n = body[3]
                ev["title"] = text(body[4:4 + n])
                m = body[4 + n] if 4 + n < len(body) else 0
                ev["desc"] = text(body[5 + n:5 + n + m])
            elif tag == 0x4E and len(body) >= 6:          # extended event, numbered parts
                num = body[0] >> 4
                il = body[4]
                k = 5 + il
                tl = body[k] if k < len(body) else 0
                ext[num] = body[k + 1:k + 1 + tl]
            elif tag == 0x54 and body:                    # content (genre)
                g = GENRES.get(body[0] >> 4)
                if g:
                    ev.setdefault("genres", [])
                    if g not in ev["genres"]:
                        ev["genres"].append(g)
            elif tag == 0x55 and len(body) >= 4:           # parental rating
                r = body[3]
                if 0x01 <= r <= 0x0F:
                    ev["rating"] = r + 3
        if ext:
            # the parts are one string split up: join the raw bytes, then decode once.
            # Every part repeats the character table byte(s): keep only the first.
            # If they all use the same table, strip the repeats and decode the joined bytes
            # (a character may be split between parts); else decode each part on its own.
            parts = [ext[n] for n in sorted(ext)]
            leads = {_charset_lead(x) for x in parts}
            if len(leads) == 1:
                lead = leads.pop()
                long = text(lead + b"".join(x[len(lead):] for x in parts))
            else:
                long = "".join(text(x) if x[:1] and x[0] < 0x20 else _iso6937(x) for x in parts)
            if long and len(long) > len(ev.get("desc", "")):
                ev["desc"] = long
        events.append(ev)
    return onid, tsid, sid, tid, events


def _charset_lead(b):
    if not b or b[0] >= 0x20:
        return b""
    if b[0] == 0x10:
        return b[:3]
    if b[0] == 0x1F:
        return b""                                       # compressed: parts aren't split this way
    return b[:1]


def read_eit(path, want=None, pids=None):
    """All events in a capture: {(onid, tsid, sid): {event_id: event}}, the services
    that sent a schedule (table 0x50+, not just now/next), and the (onid, tsid) of
    this multiplex itself (from the "actual" tables)."""
    out, sched, actual = {}, set(), set()
    for _, sec in sections(path, set(pids or (EIT_PID,))):
        if not 0x4E <= sec[0] <= 0x6F or len(sec) < 18:
            continue
        tid = sec[0]
        onid, tsid, sid = eit_header(sec)
        if tid == 0x4E or 0x50 <= tid <= 0x5F:
            actual.add((onid, tsid))
        if want is not None and sid not in want:
            continue                                     # not a channel we use: don't decode
        onid, tsid, sid, tid, events = parse_eit(sec)
        key = (onid, tsid, sid)
        if tid >= 0x50:
            sched.add(key)
        svc = out.setdefault(key, {})
        for ev in events:
            if ev.get("title"):
                svc[ev["id"]] = ev
    return out, sched, actual


def for_service(found, actual, sid):
    """The events of service `sid` on this multiplex. EIT "other" tables can carry the
    same service id from another multiplex: the one on this multiplex wins."""
    keys = [k for k in found if k[2] == sid]
    keys.sort(key=lambda k: ((k[0], k[1]) not in actual, -len(found[k])))
    return sorted(found[keys[0]].values(), key=lambda e: e["start"]) if keys else []


# ------------------------------------------------------------------ OpenTV (Sky)

# Guide providers that use OpenTV. Adding one: its dictionary and genre map in
# TABLE_FILES, its PIDs here.
OPENTV = {
    "sky_uk": {"name": "Sky UK (28.2°E)", "dict": "skyeng", "genre": "skyuk", "lang": "eng",
               "titles": list(range(0x30, 0x38)), "summaries": list(range(0x40, 0x48))},
}
BAT_PID = 0x11


def _huffman_tree(entries):
    root = {}
    for e in entries:
        code, data = e.get("code"), e.get("data")
        if not code or data is None:
            continue
        node = root
        for c in code[:-1]:
            node = node.setdefault(c, {})
        node[code[-1]] = data
    return root


def _opentv_text(tree, b):
    """Sky's Huffman text. The first byte's top two bits aren't part of the string."""
    out, node, mask, i = [], tree, 0x20, 0
    while i < len(b):
        while mask:
            node = node.get("1" if b[i] & mask else "0")
            mask >>= 1
            if node is None:
                return "".join(out).strip()
            if isinstance(node, str):
                out.append(node)
                node = tree
        mask = 0x80
        i += 1
    return "".join(out).strip()


def opentv_channels(path):
    """Service id -> OpenTV channel id, from the BAT's 0xB1 descriptors (every bouquet:
    a service has the same channel id in all of them)."""
    out = {}
    for _, sec in sections(path, {BAT_PID}):
        if sec[0] != 0x4A or len(sec) < 16:
            continue
        bdl = ((sec[8] & 0x0F) << 8) | sec[9]
        i = 10 + bdl
        tsl = ((sec[i] & 0x0F) << 8) | sec[i + 1]
        i += 2
        end = min(i + tsl, len(sec) - 4)
        while i + 6 <= end:
            dl = ((sec[i + 4] & 0x0F) << 8) | sec[i + 5]
            d = sec[i + 6:i + 6 + dl]
            i += 6 + dl
            j = 0
            while j + 2 <= len(d):
                tag, ln = d[j], d[j + 1]
                body = d[j + 2:j + 2 + ln]
                j += 2 + ln
                if tag != 0xB1:
                    continue
                for k in range(2, len(body) - 8, 9):      # 2 bytes (region), then 9 per service
                    sid = (body[k] << 8) | body[k + 1]
                    cid = (body[k + 3] << 8) | body[k + 4]
                    out.setdefault(sid, cid)
    return out


def read_opentv(path, provider, want, tables=TABLES_DIR):
    """Events of the services in `want` (service ids): {sid: [events]}."""
    p = OPENTV[provider]
    with open(os.path.join(tables, f"opentv_dict_{p['dict']}.json"), encoding="utf-8") as f:
        tree = _huffman_tree(json.load(f))
    try:
        with open(os.path.join(tables, f"opentv_genre_{p['genre']}.json"), encoding="utf-8") as f:
            gmap = json.load(f)
    except (OSError, ValueError):
        gmap = []
    chans = opentv_channels(path)
    cids = {chans[s]: s for s in want if s in chans}
    ev = {}                                              # (cid, eid) -> event
    pids = set(p["titles"]) | set(p["summaries"])
    for pid, sec in sections(path, pids):
        if len(sec) < 14:
            continue
        cid = (sec[3] << 8) | sec[4]
        if cid not in cids:
            continue
        title = pid in p["titles"]
        if title and not 0xA0 <= sec[0] <= 0xA3 or not title and not 0xA8 <= sec[0] <= 0xAB:
            continue
        mjd = (sec[8] << 8) | sec[9]
        base = datetime.datetime(1858, 11, 17, tzinfo=datetime.timezone.utc) + datetime.timedelta(days=mjd)
        i, end = 10, len(sec) - 4
        while i + 4 <= end:
            eid = (sec[i] << 8) | sec[i + 1]
            rl = ((sec[i + 2] & 0x0F) << 8) | sec[i + 3]
            recs = sec[i + 4:i + 4 + rl]
            i += 4 + rl
            e = ev.setdefault((cid, eid), {"id": eid, "lang": p["lang"]})
            j = 0
            while j + 2 <= len(recs):
                tag, ln = recs[j], recs[j + 1]
                body = recs[j + 2:j + 2 + ln]
                j += 2 + ln
                if tag == 0xB5 and len(body) >= 7:        # title: start, duration, genre, text
                    # start: seconds from the section's midnight in 17 bits, wrapped below
                    # zero for a programme that began the day before (e.g. 23:34 Saturday
                    # in Sunday's table comes as 35:59)
                    st = (body[0] << 9) | (body[1] << 1)
                    if st >= 86400:
                        st -= 1 << 17
                    e["start"] = base + datetime.timedelta(seconds=st)
                    e["stop"] = e["start"] + datetime.timedelta(seconds=((body[2] << 9) | (body[3] << 1)))
                    g = gmap[body[4]] if body[4] < len(gmap) else 0
                    if GENRES.get(g >> 4):
                        e["genres"] = [GENRES[g >> 4]]
                    e["title"] = _opentv_text(tree, body[7:])
                elif tag == 0xB9 and body:                # summary
                    e["desc"] = _opentv_text(tree, body)
    out = {}
    for (cid, _), e in ev.items():
        if e.get("title") and e.get("start") and e["stop"] > e["start"]:
            out.setdefault(cids[cid], []).append(e)
    for v in out.values():
        v.sort(key=lambda e: e["start"])
    return out, chans


# ------------------------------------------------------------------ decoding tables

TVH = "https://raw.githubusercontent.com/tvheadend/tvheadend/90283ab8c39f94a12158361c22e730b7155b809c/"
TABLE_FILES = {
    "opentv_dict_skyeng.json": "data/conf/epggrab/opentv/dict/skyeng",
    "opentv_genre_skyuk.json": "data/conf/epggrab/opentv/genre/skyuk",
}
FREESAT_SRC = "src/epggrab/support/freesat_huffman.c"


def fetch_tables(d):
    """Download the decoding tables into `d`. Freesat's only exist as C source: the numbers
    are pulled out of it into freesat_huffman.json ({"1": [[[value, bits, next], ...] per
    previous character], "2": ...})."""
    import urllib.request
    os.makedirs(d, exist_ok=True)

    def get(path):
        with urllib.request.urlopen(TVH + path, timeout=60) as r:
            return r.read()

    for name, path in TABLE_FILES.items():
        data = get(path)
        json.loads(data)                                 # must be JSON
        with open(os.path.join(d, name + ".tmp"), "wb") as f:
            f.write(data)
        os.replace(os.path.join(d, name + ".tmp"), os.path.join(d, name))
    src = get(FREESAT_SRC).decode("latin-1")
    out = {}
    for n in ("1", "2"):
        body = re.search(r"fsat_table_%s\[\]\s*=\s*\{(.*?)\n\};" % n, src, re.S).group(1)
        rows = [(int(v, 16), int(b), int(c)) for v, b, c in
                re.findall(r"\{\s*(0x[0-9a-fA-F]+)\s*,\s*(\d+)\s*,\s*(-?\d+)\s*\}", body)]
        idx = re.search(r"fsat_index_%s\[\]\s*=\s*\{(.*?)\};" % n, src, re.S).group(1)
        idx = [int(x) for x in re.findall(r"\b\d+\b", re.sub(r"/\*.*?\*/", "", idx, flags=re.S))]
        if len(idx) != 129 or idx[-1] != len(rows):
            raise ValueError(f"freesat table {n}: unexpected layout")
        out[n] = [rows[idx[c]:idx[c + 1]] for c in range(128)]
    with open(os.path.join(d, "freesat_huffman.json.tmp"), "w") as f:
        json.dump(out, f, separators=(",", ":"))
    os.replace(os.path.join(d, "freesat_huffman.json.tmp"), os.path.join(d, "freesat_huffman.json"))
    with open(os.path.join(d, "SOURCE.txt"), "w") as f:
        f.write("Decoding tables for compressed TV guide text, downloaded by lulzycast from\n"
                f"tvheadend (GPL-3.0, https://github.com/tvheadend/tvheadend):\n{TVH}\n")


# ------------------------------------------------------------------ keep + merge

def merge(old, new, now):
    """old/new: lists of events for one channel. New events win; old ones that overlap
    a new one are dropped (the schedule changed); finished ones are dropped."""
    keep = [e for e in old if e["stop"] > now - datetime.timedelta(hours=2)
            and not any(n["start"] < e["stop"] and e["start"] < n["stop"] and n["id"] != e["id"] for n in new)
            and not any(n["id"] == e["id"] for n in new)]
    return sorted(keep + [e for e in new if e["stop"] > now - datetime.timedelta(hours=2)],
                  key=lambda e: e["start"])


def to_json(events):
    return [dict(e, start=e["start"].isoformat(), stop=e["stop"].isoformat()) for e in events]


def from_json(lst):
    return [dict(e, start=datetime.datetime.fromisoformat(e["start"]),
                 stop=datetime.datetime.fromisoformat(e["stop"])) for e in lst]


def xmltv(channels):
    """channels: [(xmltv id, display name, [events])] -> XMLTV document (str)."""
    f = "%Y%m%d%H%M%S +0000"
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<tv generator-info-name="lulzycast-tuners">']
    for cid, name, _ in channels:
        out.append(f"  <channel id={quoteattr(cid)}><display-name>{escape(name)}</display-name></channel>")
    for cid, _, events in channels:
        for e in events:
            lang = quoteattr(e.get("lang") or "eng")
            out.append(f"  <programme start=\"{e['start'].astimezone(datetime.timezone.utc).strftime(f)}\" "
                       f"stop=\"{e['stop'].astimezone(datetime.timezone.utc).strftime(f)}\" channel={quoteattr(cid)}>")
            out.append(f"    <title lang={lang}>{escape(e['title'])}</title>")
            if e.get("desc"):
                out.append(f"    <desc lang={lang}>{escape(e['desc'])}</desc>")
            for g in e.get("genres", []):
                out.append(f"    <category lang=\"en\">{escape(g)}</category>")
            if e.get("rating"):
                out.append(f"    <rating><value>{e['rating']}</value></rating>")
            out.append("  </programme>")
    out.append("</tv>")
    return "\n".join(out) + "\n"


def main():
    import argparse
    if len(sys.argv) == 3 and sys.argv[1] == "fetch-tables":
        fetch_tables(sys.argv[2])
        print(f"decoding tables in {sys.argv[2]}")
        return
    ap = argparse.ArgumentParser(description="list the guide in a capture")
    ap.add_argument("capture")
    ap.add_argument("--provider", choices=sorted(OPENTV) + ["freesat"])
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    if not load_tables():
        print(f"(no decoding tables in {TABLES_DIR}: compressed text is left out)", file=sys.stderr)
    if a.provider in OPENTV:
        chans = opentv_channels(a.capture)
        got, _ = read_opentv(a.capture, a.provider, set(chans))
        print(f"{len(chans)} services in the channel map, {len(got)} with events")
        for sid in sorted(got)[:30]:
            v = sorted(got[sid], key=lambda e: e["start"])
            print(f"service {sid} (channel {chans[sid]}): {len(v)} events, "
                  f"{v[0]['start']:%a %H:%M} to {v[-1]['stop']:%a %H:%M}")
            for e in v[:2]:
                print(f"   {e['start']:%a %H:%M}-{e['stop']:%H:%M}  {e['title']}  | {e.get('desc', '')[:70]}")
        return
    ev, sched, _ = read_eit(a.capture, pids=(EIT_PID, *FREESAT_PIDS) if a.provider == "freesat" else None)
    if a.json:
        print(json.dumps({f"{k[0]}.{k[1]}.{k[2]}": to_json(sorted(v.values(), key=lambda e: e["start"]))
                          for k, v in ev.items()}, ensure_ascii=False, indent=1))
        return
    for k in sorted(ev):
        v = sorted(ev[k].values(), key=lambda e: e["start"])
        print(f"service {k[2]} (onid {k[0]}, tsid {k[1]}): {len(v)} events"
              f"{', schedule' if k in sched else ', now/next only'}")
        for e in v[:4]:
            print(f"   {e['start']:%a %H:%M}-{e['stop']:%H:%M}  {e['title']}"
                  f"{'  [' + ', '.join(e.get('genres', [])) + ']' if e.get('genres') else ''}")


if __name__ == "__main__":
    main()
