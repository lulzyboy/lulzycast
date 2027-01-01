#!/usr/bin/env python3
"""Teletext carousel: T42 file -> DVB teletext MPEG-TS (ETSI EN 300 472).

Writes a small, real-time paced TS (PAT + PMT with teletext_descriptor + one
teletext PID) to stdout or a file/FIFO. run_channel.sh feeds it to ffmpeg as an
extra input, so ffmpeg keeps its PTS in step with the video and copies the
teletext_descriptor into the channel's PMT.

T42 = 42-byte teletext packets as received (2 bytes Hamming 8/4 MRAG + 40 data
bytes), e.g. exported from wxTED / vbit2. Pages are cycled in file order; the
file is re-read whenever it changes. Invalid packets (bad Hamming/parity, e.g.
blank-filled X/25-X/27) are skipped so strict decoders don't reject the page.
The header row gets a live HH:MM:SS clock (classic teletext look) unless
--no-clock is given.

--subtitles FILE adds a live subtitle page (default 888), listed in the PMT as
teletext subtitles: TVs show it on that page, players (VLC, Kodi, tvheadend)
as a subtitle track. FILE is JSON written by lulzycast-web when the OBS script
sends a subtitle file: {"t0": unix time of media position 0, "delay": seconds,
"cues": [[start, end, text], ...]}. The line due at now - delay - t0 is sent
as soon as it changes (boxed, double height, at the bottom), and cleared when
it ends. A FILE not refreshed for SUB_STALE seconds counts as stopped.

--dvbsub-pid adds the same lines as a DVB subtitle track (ETSI EN 300 743) on
that PID: drawn with Pillow (python3-pil) in white with a black outline, bottom
centre, at the channel's resolution (--dvbsub-format: the "W H ..." file
run_channel.sh learns; 720x576 until it exists). Without Pillow there is no
DVB track, the teletext page still works.
"""

import argparse
import datetime
import os
import sys
import time
import zlib

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

HAM84 = [0x15, 0x02, 0x49, 0x5E, 0x64, 0x73, 0x38, 0x2F,   # ETS 300 706 Hamming 8/4
         0xD0, 0xC7, 0x8C, 0x9B, 0xA1, 0xB6, 0xFD, 0xEA]
UNHAM = {v: i for i, v in enumerate(HAM84)}
# Header bytes 4-9 (subcode S1-S4 + control bits) when a byte is unrecoverable:
# subcode 3F7F ("no subpages") and all control bits clear.
HEADER_DEFAULTS = {4: 0xF, 5: 0x7, 6: 0xF, 7: 0x3, 8: 0x0, 9: 0x0}
REVERSE = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))
PES_INTERVAL = 0.040        # one PES per video frame (25 Hz)
UNITS_PER_PES = 15          # 736-byte PES (4 TS packets): 46-byte header+data_id, 15 x 46-byte data units
                            # (15 VBI lines per frame, lines 7-21: about 160 kb/s; a 26-packet page takes 2 PES)
PSI_INTERVAL = 0.100
SUB_STALE = 120             # the OBS script refreshes the schedule every 30 s
SUB_WIDTH = 34              # 40 columns - double height, white, 2x start box, 2x end box
# English G0 set differs from ASCII: 0x23 is "£", 0x5F is "#", [ \ ] ^ ` { | } ~ are symbols.
SUB_MAP = {"£": "#", "#": "_", "_": "-", "[": "(", "]": ")", "\\": "/", "^": " ", "`": "'",
           "{": "(", "}": ")", "|": "!", "~": "-", "\u2013": "-", "\u2014": "-", "\u2018": "'",
           "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u266a": "_", "\u266b": "_"}


def odd_parity(c):
    c &= 0x7F
    return c | (0x80 if bin(c).count("1") % 2 == 0 else 0)


def crc32_mpeg(data):
    crc = 0xFFFFFFFF
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def hamming_fix(byte):
    """Decode Hamming 8/4 with single-bit correction; None if uncorrectable."""
    if byte in UNHAM:
        return UNHAM[byte]
    for v, code in enumerate(HAM84):
        if bin(code ^ byte).count("1") == 1:
            return v
    return None


def load_pages(path):
    """Return [(magazine, page_byte, [42-byte packets...]), ...] in file order."""
    with open(path, "rb") as f:
        data = f.read()
    pages, current, skipped, repaired = [], None, 0, 0
    for i in range(0, len(data) - 41, 42):
        pkt = bytearray(data[i:i + 42])
        a, b = UNHAM.get(pkt[0]), UNHAM.get(pkt[1])
        if a is None or b is None:
            skipped += 1
            continue
        mag, row = a & 7, (a >> 3) | (b << 1)
        if row == 0:
            pu, pt = hamming_fix(pkt[2]), hamming_fix(pkt[3])
            if pu is None or pt is None:
                skipped += 1
                continue
            pkt[2], pkt[3] = HAM84[pu], HAM84[pt]
            for j in range(4, 10):  # subcode / control bits: repair so decoders accept the header
                v = hamming_fix(pkt[j])
                if v is None or pkt[j] != HAM84[v]:
                    repaired += 1
                pkt[j] = HAM84[HEADER_DEFAULTS[j] if v is None else v]
            current = [mag, (pt << 4) | pu, [pkt]]
            pages.append(current)
            continue
        if current is None or current[0] != mag:
            skipped += 1
            continue
        if row <= 25:   # displayable rows: odd parity on every byte
            ok = all(bin(c).count("1") % 2 == 1 for c in pkt[2:])
        else:           # X/26-X/31: at least the designation code must be Hamming 8/4
            ok = UNHAM.get(pkt[2]) is not None
        if not ok:
            skipped += 1
            continue
        current[2].append(pkt)
    for p in pages:   # header first, then rows in order
        p[2][1:] = sorted(p[2][1:], key=lambda k: (UNHAM[k[0]] >> 3) | (UNHAM[k[1]] << 1))
    return [tuple(p) for p in pages], skipped, repaired


class TSWriter:
    def __init__(self, out, pid, pmt_pid, service_id, language, pages):
        self.out, self.pid, self.pmt_pid, self.sid = out, pid, pmt_pid, service_id
        self.language, self.pages = language, pages
        self.sub_page = None   # (magazine, page byte) of the live subtitle page
        self.dvb_pid, self.dvb_hd = None, False
        self.dvb_langs = []    # more DVB subtitle languages: (ISO 639-2 code, composition page)
        self.cc = {}

    def packet(self, pid, payload, pusi):
        cc = self.cc.get(pid, 0)
        self.cc[pid] = (cc + 1) & 0x0F
        hdr = bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, 0x10 | cc])
        return hdr + payload + b"\xFF" * (184 - len(payload))

    def pcr(self, ticks90k):
        """Adaptation-field-only packet carrying a PCR (CC is not incremented)."""
        base = ticks90k & ((1 << 33) - 1)
        cc = (self.cc.get(self.pid, 0) - 1) & 0x0F
        pcr = bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF,
                     (base >> 1) & 0xFF, ((base & 1) << 7) | 0x7E, 0x00])
        return bytes([0x47, self.pid >> 8, self.pid & 0xFF, 0x20 | cc, 183, 0x10]) + pcr + b"\xFF" * 176

    def packet_af(self, pid, payload, pusi):
        """Like packet(), but a short payload is padded with adaptation-field stuffing (PES)."""
        if len(payload) >= 184:
            return self.packet(pid, payload, pusi)
        cc = self.cc.get(pid, 0)
        self.cc[pid] = (cc + 1) & 0x0F
        af = 183 - len(payload)
        afb = bytes([af]) + ((b"\x00" + b"\xFF" * (af - 1)) if af else b"")
        return bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, 0x30 | cc]) + afb + payload

    def dvb_pes(self, pts, payload):
        p = pts & ((1 << 33) - 1)
        pts_b = bytes([0x21 | ((p >> 29) & 0x0E), (p >> 22) & 0xFF, 0x01 | ((p >> 14) & 0xFE),
                       (p >> 7) & 0xFF, 0x01 | ((p << 1) & 0xFE)])
        pes = b"\x00\x00\x01\xBD" + (len(payload) + 8).to_bytes(2, "big") + bytes([0x84, 0x80, 0x05]) + pts_b + payload
        return b"".join(self.packet_af(self.dvb_pid, pes[i:i + 184], i == 0) for i in range(0, len(pes), 184))

    def section(self, pid, table):
        return self.packet(pid, b"\x00" + table + crc32_mpeg(table).to_bytes(4, "big"), True)

    def psi(self):
        pat_body = bytes([0x00, 0x01, 0xC1, 0x00, 0x00]) + self.sid.to_bytes(2, "big") + \
            (0xE000 | self.pmt_pid).to_bytes(2, "big")
        pat = bytes([0x00, 0xB0, len(pat_body) + 4]) + pat_body  # TSID 1
        # teletext_descriptor: only the "initial page" (0x01, the first page) and every
        # subtitle page (header bit C6: 0x02, what a receiver's Subtitles button looks for).
        # Other pages are reached by number / coloured keys; listing them would only make
        # players such as VLC show one teletext track per listed page.
        def is_subtitle(pkts):
            return bool(UNHAM.get(pkts[0][7], 0) & 0x8)
        first = self.pages[:1]
        subs = [(p[0], p[1]) for p in self.pages[1:] if is_subtitle(p[2])]
        if self.sub_page and self.sub_page not in subs:
            subs.insert(0, self.sub_page)
        listed = [(0x01, p[0], p[1]) for p in first] + [(0x02, m, pg) for m, pg in subs]
        entries = b""
        for ttype, mag, page in listed[:20]:
            entries += self.language.encode()[:3] + bytes([(ttype << 3) | (mag & 7), page])
        desc = bytes([0x56, len(entries)]) + entries
        es = bytes([0x06]) + (0xE000 | self.pid).to_bytes(2, "big") + (0xF000 | len(desc)).to_bytes(2, "big") + desc
        if self.dvb_pid:
            # subtitling_descriptor: language, type 0x10 (normal) / 0x14 (normal, HD), then the
            # composition and ancillary page: 1 for the original, 2, 3, ... for the translations
            sd = b""
            for lang, page in [(self.language, 1)] + self.dvb_langs:
                sd += lang.encode()[:3] + bytes([0x14 if self.dvb_hd else 0x10]) + page.to_bytes(2, "big") + page.to_bytes(2, "big")
            sd = bytes([0x59, len(sd)]) + sd
            es += bytes([0x06]) + (0xE000 | self.dvb_pid).to_bytes(2, "big") + (0xF000 | len(sd)).to_bytes(2, "big") + sd
        body = self.sid.to_bytes(2, "big") + bytes([0xC1, 0x00, 0x00]) + \
            (0xE000 | self.pid).to_bytes(2, "big") + (0xF000).to_bytes(2, "big") + es
        pmt = bytes([0x02, 0xB0 | ((len(body) + 4) >> 8), (len(body) + 4) & 0xFF]) + body
        return self.section(0, pat) + self.section(self.pmt_pid, pmt)

    def pes(self, pts, lines):
        """lines: 42-byte packets; (data_unit_id, packet) tuples for subtitle packets."""
        p = pts & ((1 << 33) - 1)
        pts_b = bytes([0x21 | ((p >> 29) & 0x0E), (p >> 22) & 0xFF, 0x01 | ((p >> 14) & 0xFE),
                       (p >> 7) & 0xFF, 0x01 | ((p << 1) & 0xFE)])
        size = 46 * (UNITS_PER_PES + 1)  # multiple of 184, as EN 300 472 requires
        head = b"\x00\x00\x01\xBD" + (size - 6).to_bytes(2, "big") + bytes([0x84, 0x80, 0x24]) + pts_b + b"\xFF" * 31
        data = b"\x10"  # data_identifier: EBU data (EN 300 472)
        for n in range(UNITS_PER_PES):
            if n < len(lines):
                # data_unit_id 0x02 = EBU teletext non-subtitle (0x03 subtitle); field_parity=1,
                # line_offset 7+n; framing code 0xE4; MRAG + data bytes are sent bit-reversed.
                duid, pkt = lines[n] if isinstance(lines[n], tuple) else (0x02, lines[n])
                data += bytes([duid, 0x2C, 0xE0 | (7 + n), 0xE4]) + bytes(REVERSE[c] for c in pkt)
            else:
                data += bytes([0xFF, 0x2C]) + b"\xFF" * 44
        pes = head + data
        return b"".join(self.packet(self.pid, pes[i:i + 184], i == 0) for i in range(0, len(pes), 184))


# ------------------------------------------------------------------ live subtitles
def clean_cue(text):
    """Drop SRT/ASS markup: <i>, <font ...>, {\\an8}; decode &amp; etc."""
    import html
    import re
    return re.sub(r"\{[^}]*\}", "", re.sub(r"<[^>]*>", "", html.unescape(text)))


def sub_text(text):
    """Cue text -> lines of teletext bytes (English G0), wrapped to SUB_WIDTH."""
    import html
    import re
    import unicodedata
    text = clean_cue(text)
    out = []
    for para in text.replace("\r", "").split("\n"):
        words, line = para.split(), ""
        for w in words:
            while len(w) > SUB_WIDTH:
                if line:
                    out.append(line); line = ""
                out.append(w[:SUB_WIDTH]); w = w[SUB_WIDTH:]
            if line and len(line) + 1 + len(w) > SUB_WIDTH:
                out.append(line); line = w
            else:
                line = f"{line} {w}" if line else w
        if line:
            out.append(line)
    def enc(s):
        b = bytearray()
        for ch in s:
            ch = SUB_MAP.get(ch, ch)
            if len(ch) == 1 and ord(ch) > 0x7E:
                ch = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode() or "?"
            for c in ch:
                b.append(0x23 if c == "£" else (ord(c) if 0x20 <= ord(c) <= 0x7E else 0x3F))
        return bytes(b)
    return [enc(s) for s in out[-4:]]


def sub_header(mag, page, erase=True, subtitle=True):
    """X/0 for a subtitle page: C4 erase, C6 subtitle, C7 suppress header, C8 update."""
    ctrl = [page & 0xF, page >> 4, 0, 0x8 if erase else 0, 0, 0x8 if subtitle else 0, 0x3, 0]
    if not subtitle:   # filler header xFF: subcode 3F7F, nothing set
        ctrl = [page & 0xF, page >> 4, 0xF, 0x7, 0xF, 0x3, 0, 0]
    mrag = bytes([HAM84[mag & 7], HAM84[0]])
    return mrag + bytes(HAM84[v] for v in ctrl) + bytes(odd_parity(0x20) for _ in range(32))


def sub_page_packets(mag, page, lines):
    """The packets that put `lines` (or nothing: clears) on the subtitle page."""
    pkts = [sub_header(mag, page)]
    double = len(lines) <= 2
    rows = {1: [22], 2: [20, 22]}.get(len(lines)) if double else list(range(24 - len(lines), 24))
    for row, text in zip(rows or [], lines):
        body = (bytes([0x0D]) if double else b"") + bytes([0x07, 0x0B, 0x0B]) + text + bytes([0x0A, 0x0A])
        pad = (40 - len(body)) // 2
        raw = (b" " * pad + body).ljust(40, b" ")[:40]
        pkts.append(bytes([HAM84[(mag & 7) | ((row & 1) << 3)], HAM84[row >> 1]]) + bytes(odd_parity(c) for c in raw))
    # close the page at once (decoders show it when the next header of the magazine arrives)
    pkts.append(sub_header(mag, 0xFF, erase=False, subtitle=False))
    return [(0x03, p) for p in pkts]


class Subtitles:
    """The schedule file from lulzycast-web -> the subtitle page's packets when they change."""

    def __init__(self, path, mag, page):
        self.path, self.mag, self.page = path, mag, page
        self.mtime, self.t0, self.delay, self.cues = None, 0.0, 0.0, []
        self.file = ""
        self.live = False      # captions from cc_subs.py: a new file for every line
        self.gate = None       # a translation: shown only while the original plays the same file
        self.shown = None      # index of the cue on screen, None = blank
        self.next_check = 0.0

    def load(self, now_mono):
        if now_mono < self.next_check:
            return
        self.next_check = now_mono + (0.1 if self.live else 0.5)
        try:
            st = os.stat(self.path)
            if st.st_mtime != self.mtime:
                import json
                with open(self.path, encoding="utf-8") as f:
                    d = json.load(f)
                self.t0, self.delay = float(d.get("t0", 0)), float(d.get("delay", 0))
                self.file, self.live = str(d.get("file", "")), bool(d.get("live"))
                self.cues = sorted((float(s), float(e), str(t)) for s, e, t in d.get("cues", []))
                self.mtime = st.st_mtime
                if not self.gate and not self.live:
                    print(f"teletext: subtitles: {len(self.cues)} line(s)", file=sys.stderr, flush=True)
            if time.time() - st.st_mtime > SUB_STALE and self.cues:
                if not self.gate:
                    print("teletext: subtitles: no update from the sender for a while, stopping", file=sys.stderr, flush=True)
                self.cues = []
        except (OSError, ValueError, TypeError) as e:
            if self.mtime is not None and not (self.gate and isinstance(e, FileNotFoundError)):
                print(f"teletext: subtitles: cannot read {self.path}: {e}", file=sys.stderr, flush=True)
            self.mtime, self.cues = None, []

    def current(self):
        """Index of the cue due now, or None."""
        import bisect
        g = self.gate
        if g and (not g.cues or g.file != self.file):   # another file now: not this translation
            return None
        pos = time.time() - self.delay - self.t0
        i = bisect.bisect_right(self.cues, (pos, float("inf"), "")) - 1
        return i if i >= 0 and self.cues[i][1] > pos else None

    def due(self):
        """Packets to send now (None if the page is already right)."""
        cur = self.current()
        if cur is not None and cur == self.shown:
            return None
        if cur is None and self.shown is None:
            return None
        self.shown = cur
        return sub_page_packets(self.mag, self.page, sub_text(self.cues[cur][2]) if cur is not None else [])


# ------------------------------------------------------------------ DVB subtitles
DVB_FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
             "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
DVB_REFRESH = 5.0     # resend the shown subtitle (acquisition point) for viewers tuning in
DVB_KEEPALIVE = 0.2   # the page composition again (unchanged) this often between display sets:
                      # ffmpeg holds the channel's whole output back while a stream is
                      # silent, so the track must never be quiet for long


class BitWriter:
    def __init__(self):
        self.v, self.n = 0, 0

    def put(self, value, bits):
        self.v, self.n = (self.v << bits) | (value & ((1 << bits) - 1)), self.n + bits

    def bytes(self):
        pad = (-self.n) % 8
        return (self.v << pad).to_bytes((self.n + pad) // 8, "big")


def rle4(row):
    """One line of 4-bit pixel indices -> EN 300 743 4-bit/pixel code string + end of line."""
    import itertools
    w = BitWriter()
    for c, grp in itertools.groupby(row):
        n = sum(1 for _ in grp)
        while n > 0:
            if n >= 25:
                k = min(n, 280); w.put(0, 4); w.put(0b1111, 4); w.put(k - 25, 8); w.put(c, 4)
            elif n >= 10:
                k = n; w.put(0, 4); w.put(0b1110, 4); w.put(k - 9, 4); w.put(c, 4)
            elif c == 0:
                if n >= 3:
                    k = min(n, 9); w.put(0, 4); w.put(0, 1); w.put(k - 2, 3)
                elif n == 2:
                    k = 2; w.put(0, 4); w.put(0b1101, 4)
                else:
                    k = 1; w.put(0, 4); w.put(0b1100, 4)
            elif n >= 4:
                k = min(n, 7); w.put(0, 4); w.put(0b10, 2); w.put(k - 4, 2); w.put(c, 4)
            else:
                k = 1; w.put(c, 4)
            n -= k
    w.put(0, 8)   # end of string: 0000 0 000
    return b"\x11" + w.bytes() + b"\xF0"


def dvb_segment(stype, body, page=1):
    return bytes([0x0F, stype]) + page.to_bytes(2, "big") + len(body).to_bytes(2, "big") + body


class DvbSubs:
    """Cue text -> DVB subtitle display sets (PES payloads)."""

    def __init__(self, fmt_file, page_id=1):
        from PIL import ImageFont   # noqa: F401  (fails early without python3-pil)
        self.fmt_file, self.fonts, self.page_id = fmt_file, {}, page_id
        self.width, self.height = self.size()
        self.page_ver = self.obj_ver = 0
        self.shown, self.last_set, self.last_sent = None, None, -1e9
        self.pcs_body = None   # the current page composition (to repeat as a keep-alive)
        self.last_ka = -1e9

    def size(self):
        try:
            with open(self.fmt_file) as f:
                w, h = (int(x) for x in f.read().split()[:2])
            if 320 <= w <= 4096 and 240 <= h <= 2160:
                return w, h
        except (OSError, ValueError, TypeError):
            pass
        return 720, 576

    def font(self, px):
        if px not in self.fonts:
            from PIL import ImageFont
            for path in DVB_FONTS:
                try:
                    self.fonts[px] = ImageFont.truetype(path, px)
                    break
                except OSError:
                    continue
            else:
                self.fonts[px] = ImageFont.load_default(px)
        return self.fonts[px]

    def render(self, text):
        """Text -> (x, y, w, h, 4-bit index bytes) for the bottom of the picture."""
        from PIL import Image, ImageDraw
        W, H = self.width, self.height
        px = max(18, round(H * 0.052))
        font, stroke = self.font(px), max(2, px // 12)
        lines = []
        for para in clean_cue(text).replace("\r", "").split("\n"):
            line = ""
            for word in para.split():
                trial = f"{line} {word}" if line else word
                if line and font.getlength(trial) > W * 0.8:
                    lines.append(line); line = word
                else:
                    line = trial
            if line:
                lines.append(line)
        lines = lines[-4:]
        if not lines:
            return None
        lh, pad = round(px * 1.25), stroke + 2
        w = min(W, int(max(font.getlength(l) for l in lines)) + 2 * pad)
        h = len(lines) * lh + 2 * pad
        w, h = w + (w & 1), h + (h & 1)
        img = Image.new("LA", (w, h), (0, 0))
        d = ImageDraw.Draw(img)
        for i, l in enumerate(lines):
            d.text((w / 2, pad + i * lh), l, font=font, fill=(255, 255), anchor="ma",
                   stroke_width=stroke, stroke_fill=(0, 255))
        lum, alpha = img.split()
        idx = lum.point([1 + round(v * 14 / 255) for v in range(256)])
        mask = alpha.point([255 if a >= 128 else 0 for a in range(256)])
        out = Image.composite(idx, Image.new("L", (w, h), 0), mask)
        x, y = (W - w) // 2, max(0, H - h - round(H * 0.06))
        return x, y, w, h, out.tobytes()

    def display_set(self, text, state):
        """PES payload: state 2 = mode change (new subtitle), 1 = acquisition point (repeat)."""
        hd = (self.width, self.height) != (720, 576)
        self.page_ver = (self.page_ver + 1) & 0xF
        dds = dvb_segment(0x14, bytes([0x07]) + (self.width - 1).to_bytes(2, "big")
                          + (self.height - 1).to_bytes(2, "big"), page=self.page_id) if hd else b""
        r = self.render(text) if text else None
        if r is None:   # empty page: clears the screen
            self.pcs_body = (bytes([5]), b"")
            pcs = dvb_segment(0x10, bytes([5, (self.page_ver << 4) | (2 << 2) | 3]), page=self.page_id)
            return b"\x20\x00" + dds + pcs + dvb_segment(0x80, b"", page=self.page_id) + b"\xFF"
        x, y, w, h, pix = r
        if state == 2:
            self.obj_ver = (self.obj_ver + 1) & 0xF
        v = self.obj_ver
        regions = bytes([0, 0xFF]) + x.to_bytes(2, "big") + y.to_bytes(2, "big")
        self.pcs_body = (bytes([60]), regions)
        pcs = dvb_segment(0x10, bytes([60, (self.page_ver << 4) | (state << 2) | 3]) + regions, page=self.page_id)
        rcs = dvb_segment(0x11, bytes([0, (v << 4) | 0x0F]) + w.to_bytes(2, "big") + h.to_bytes(2, "big")
                          + bytes([0x4B, 0, 0, 0x03]) + bytes([0, 0, 0x00, 0x00, 0xF0, 0x00]), page=self.page_id)
        clut = bytearray([0, (v << 4) | 0x0F])
        for i in range(16):   # 0 transparent, 1-15 black..white (outline + antialiasing)
            yv = 0 if i == 0 else 16 + round(219 * (i - 1) / 14)
            clut += bytes([i, 0x5F, yv, 128, 128, 0xFF if i == 0 else 0])
        top = b"".join(rle4(pix[r * w:(r + 1) * w]) for r in range(0, h, 2))
        bottom = b"".join(rle4(pix[r * w:(r + 1) * w]) for r in range(1, h, 2))
        body = bytes([0, 0, (v << 4) | 0x01]) + len(top).to_bytes(2, "big") + len(bottom).to_bytes(2, "big") + top + bottom
        if len(top) + len(bottom) & 1:
            body += b"\x00"
        if len(body) > 65000:
            return None
        ods = dvb_segment(0x13, body, page=self.page_id)
        return b"\x20\x00" + dds + pcs + rcs + dvb_segment(0x12, bytes(clut), page=self.page_id) + ods + dvb_segment(0x80, b"", page=self.page_id) + b"\xFF"

    def keepalive(self):
        """The current page composition again, same version, normal case: decoders keep
        what they show (an unchanged version is ignored); ffmpeg sees the track alive."""
        timeout, regions = self.pcs_body
        hd = (self.width, self.height) != (720, 576)
        dds = dvb_segment(0x14, bytes([0x07]) + (self.width - 1).to_bytes(2, "big")
                          + (self.height - 1).to_bytes(2, "big"), page=self.page_id) if hd else b""
        pcs = dvb_segment(0x10, timeout + bytes([(self.page_ver << 4) | (0 << 2) | 3]) + regions, page=self.page_id)
        return b"\x20\x00" + dds + pcs + dvb_segment(0x80, b"", page=self.page_id) + b"\xFF"

    def due(self, subs, now_mono):
        """PES payload to send now, or None."""
        cur = subs.current()
        if cur != self.shown:
            self.shown, self.last_sent = cur, now_mono
            self.last_set = cur
            return self.display_set(subs.cues[cur][2] if cur is not None else "", 2)
        if cur is not None and now_mono - self.last_sent >= DVB_REFRESH:
            self.last_sent = now_mono
            return self.display_set(subs.cues[cur][2], 1)
        if self.pcs_body is None:   # at start: an empty page, so the track exists at once
            self.last_sent = now_mono
            return self.display_set("", 2)
        if now_mono - self.last_ka >= DVB_KEEPALIVE:
            self.last_ka = now_mono
            return self.keepalive()
        return None


def header_with_clock(pkt, tz):
    pkt = bytearray(pkt)
    now = datetime.datetime.now(tz) if tz else datetime.datetime.now()
    for i, ch in enumerate(now.strftime("%H:%M:%S")):
        pkt[34 + i] = odd_parity(ord(ch))
    return bytes(pkt)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("t42", nargs="*", help="teletext source file(s) (.t42); pages are cycled in order")
    ap.add_argument("--pid", type=int, required=True)
    ap.add_argument("--pmt-pid", type=int, default=4096)
    ap.add_argument("--service-id", type=int, default=1)
    ap.add_argument("--language", default="eng")
    ap.add_argument("--timezone", default="", help="header clock zone, e.g. Europe/London (default: system)")
    ap.add_argument("--no-clock", action="store_true")
    ap.add_argument("--output", default="-", help="file/FIFO to write (default stdout)")
    ap.add_argument("--seconds", type=float, default=0, help="stop after N seconds (testing)")
    ap.add_argument("--subtitles", default="", help="live subtitle schedule (JSON from lulzycast-web)")
    ap.add_argument("--subtitle-page", type=int, default=888)
    ap.add_argument("--dvbsub-pid", type=int, default=0, help="also send the subtitles as a DVB subtitle track on this PID")
    ap.add_argument("--dvbsub-format", default="", help='file with "WIDTH HEIGHT ..." of the video (default 720x576)')
    ap.add_argument("--subtitle-lang", action="append", default=[], metavar="LANG=SCHEDULE",
                    help="a translation as another DVB subtitle language, e.g. ger=/run/x_subtitles.de.json")
    a = ap.parse_args()
    if not a.t42 and not a.subtitles:
        ap.error("give a .t42 file, --subtitles, or both")

    tz = ZoneInfo(a.timezone) if a.timezone and ZoneInfo else None
    out = sys.stdout.buffer if a.output == "-" else open(a.output, "wb", buffering=0)
    files = {path: {"mtime": None, "pages": []} for path in a.t42}
    pages = []
    w = TSWriter(out, a.pid, a.pmt_pid, a.service_id, a.language, pages)
    subs = None
    if a.subtitles:
        if not 100 <= a.subtitle_page <= 899:
            ap.error("--subtitle-page must be 100-899")
        smag, spage = a.subtitle_page // 100 % 8, int(str(a.subtitle_page)[1:], 16)
        subs, w.sub_page = Subtitles(a.subtitles, smag, spage), (smag, spage)
    dvb, extras = None, []
    if subs and a.dvbsub_pid:
        try:
            dvb = DvbSubs(a.dvbsub_format)
            w.dvb_pid, w.dvb_hd = a.dvbsub_pid, (dvb.width, dvb.height) != (720, 576)
            print(f"teletext: DVB subtitles on PID {a.dvbsub_pid} at {dvb.width}x{dvb.height}", file=sys.stderr, flush=True)
            for n, spec in enumerate(a.subtitle_lang[:7]):   # composition pages 2-8
                lang, _, path = spec.partition("=")
                if len(lang) != 3 or not path:
                    ap.error(f"--subtitle-lang wants LANG=SCHEDULE (got {spec})")
                ls = Subtitles(path, smag, spage)
                ls.gate = subs
                extras.append((ls, DvbSubs(a.dvbsub_format, page_id=n + 2)))
                w.dvb_langs.append((lang, n + 2))
            if extras:
                print(f"teletext: DVB subtitles also in {', '.join(l for l, _ in w.dvb_langs)}", file=sys.stderr, flush=True)
        except ImportError:
            print("teletext: no DVB subtitle track: python3-pil (Pillow) is not installed", file=sys.stderr, flush=True)
    start = time.monotonic()
    next_pes = next_psi = next_check = start
    queue = []
    while True:
        now = time.monotonic()
        if a.seconds and now - start >= a.seconds:
            break
        if now >= next_check:
            next_check = now + 2
            changed = False
            for path, st in files.items():
                try:
                    m = os.path.getmtime(path)
                    if m != st["mtime"]:
                        st["pages"], skipped, repaired = load_pages(path)
                        st["mtime"], changed = m, True
                        print(f"teletext: loaded {len(st['pages'])} page(s) "
                              f"{', '.join(f'P{(mg or 8)}{pg:02X}' for mg, pg, _ in st['pages'])} from {path}"
                              + (f", skipped {skipped} invalid packet(s)" if skipped else "")
                              + (f", repaired {repaired} header byte(s)" if repaired else ""),
                              file=sys.stderr, flush=True)
                except OSError as e:
                    if st["mtime"] is not None:
                        print(f"teletext: cannot read {path}: {e}", file=sys.stderr, flush=True)
                        changed = True
                    st["mtime"], st["pages"] = None, []
            if changed:
                pages = [pg for st in files.values() for pg in st["pages"]]
                w.pages, queue = pages, []
        buf = b""
        if now >= next_psi:
            next_psi += PSI_INTERVAL
            buf += w.psi()
        if now >= next_pes:
            pes_time = next_pes                      # stamp the scheduled slot, not the wake-up time
            next_pes += PES_INTERVAL
            if now - next_pes > 1.0:                 # stalled >1 s (FIFO blocked): resync instead of bursting
                next_pes = now + PES_INTERVAL
            lines, sub_pes = [], False
            clock = int(round((pes_time - start) * 90000)) + 90000  # start at 1 s; +3600 per PES
            if subs:
                subs.load(now)
                # every language's segments in one PES per tick ("20 00" segments... "FF"):
                # each decoder takes its own page id. Separate PES with the same PTS get
                # mangled by ffmpeg further down the chain.
                parts = [dvb.due(subs, now)] if dvb else []
                for ls, ldvb in extras:          # the translations, each on its own page
                    ls.load(now)
                    parts.append(ldvb.due(ls, now))
                segs = b"".join(x[2:-1] for x in parts if x)
                if segs:
                    if len(segs) < 65000:
                        buf += w.dvb_pes(clock + 18000, b"\x20\x00" + segs + b"\xFF")
                    else:                        # too big for one PES (rare): one each
                        for x in parts:
                            if x:
                                buf += w.dvb_pes(clock + 18000, x)
                # only between pages: rows after our header would belong to the subtitle page
                at_boundary = not queue or (UNHAM[queue[0][0]] >> 3 == 0 and UNHAM[queue[0][1]] == 0)
                if at_boundary and (pkts := subs.due()):
                    lines, sub_pes = pkts, True   # a PES of its own
            while not sub_pes and pages and len(lines) < UNITS_PER_PES:
                if not queue:
                    # Close the last page of every magazine with a filler header (page xFF)
                    # like real inserters do: decoders treat a page as complete only when
                    # the next header of the same magazine arrives.
                    last_of_mag = {mag: i for i, (mag, _, _) in enumerate(pages)}
                    for i, (mag, page, pkts) in enumerate(pages):
                        hdr = pkts[0] if a.no_clock else header_with_clock(pkts[0], tz)
                        queue.extend([hdr] + pkts[1:])
                        if last_of_mag[mag] == i:
                            filler = bytearray(pkts[0])
                            filler[2], filler[3] = HAM84[0xF], HAM84[0xF]
                            queue.append(bytes(filler))
                lines.append(queue.pop(0))
                if queue and UNHAM[queue[0][0]] >> 3 == 0 and UNHAM[queue[0][1]] == 0:
                    break  # start each page header in a new PES
            buf += w.pcr(clock) + w.pes(clock + 18000, lines)  # PTS 200 ms ahead of PCR
        if buf:
            try:
                out.write(buf)
                out.flush()
            except BrokenPipeError:
                return 0
        time.sleep(max(0.0, min(next_pes, next_psi) - time.monotonic()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
