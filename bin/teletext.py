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
           "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2026": "...", "\u266a": "#", "\u266b": "#"}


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
def sub_text(text):
    """Cue text -> lines of teletext bytes (English G0), wrapped to SUB_WIDTH."""
    import html
    import re
    import unicodedata
    text = re.sub(r"\{[^}]*\}", "", re.sub(r"<[^>]*>", "", html.unescape(text)))  # <i>, {\\an8}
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
        self.shown = None      # index of the cue on screen, None = blank
        self.next_check = 0.0

    def load(self, now_mono):
        if now_mono < self.next_check:
            return
        self.next_check = now_mono + 0.5
        try:
            st = os.stat(self.path)
            if st.st_mtime != self.mtime:
                import json
                with open(self.path, encoding="utf-8") as f:
                    d = json.load(f)
                self.t0, self.delay = float(d.get("t0", 0)), float(d.get("delay", 0))
                self.cues = sorted((float(s), float(e), str(t)) for s, e, t in d.get("cues", []))
                self.mtime = st.st_mtime
                print(f"teletext: subtitles: {len(self.cues)} line(s)", file=sys.stderr, flush=True)
            if time.time() - st.st_mtime > SUB_STALE and self.cues:
                print("teletext: subtitles: no update from the sender for a while, stopping", file=sys.stderr, flush=True)
                self.cues = []
        except (OSError, ValueError, TypeError) as e:
            if self.mtime is not None:
                print(f"teletext: subtitles: cannot read {self.path}: {e}", file=sys.stderr, flush=True)
            self.mtime, self.cues = None, []

    def due(self):
        """Packets to send now (None if the page is already right)."""
        import bisect
        pos = time.time() - self.delay - self.t0
        i = bisect.bisect_right(self.cues, (pos, float("inf"), "")) - 1
        cur = i if i >= 0 and self.cues[i][1] > pos else None
        if cur is not None and cur == self.shown:
            return None
        if cur is None and self.shown is None:
            return None
        self.shown = cur
        return sub_page_packets(self.mag, self.page, sub_text(self.cues[cur][2]) if cur is not None else [])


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
            if subs:
                subs.load(now)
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
            clock = int(round((pes_time - start) * 90000)) + 90000  # start at 1 s; +3600 per PES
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
