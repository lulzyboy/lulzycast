#!/usr/bin/env python3
"""Closed captions in the source's video (CEA-608, CC1) -> the channel's live subtitles.

American streams carry captions inside the video (H.264/HEVC SEI or MPEG-2 user data,
ATSC A/53 "GA94"). run_channel.sh sends this script a copy of the video as MPEG-TS over
UDP on 127.0.0.1; the lines go into <runtime>/<channel>_subtitles.json, which
teletext.py turns into the teletext subtitle page and the DVB subtitle track.

  cc_subs.py --udp PORT --output FILE      live
  cc_subs.py --file X.ts                   print the lines with their times (testing)

Roll-up captions (live events) are shown a finished line at a time, two lines at most;
pop-on and paint-on captions as the sender shows them."""
import argparse
import heapq
import json
import os
import socket
import sys
import time

HOLD = 10.0      # s a caption stays when the sender neither changes nor clears it
IDLE = 0.8       # s without new characters: show an unfinished roll-up line too
MIN_SHOW = 1.5   # s a line stays at least when the sender clears it at once
ROWS = 2
BASIC = {0x2A: "á", 0x5C: "é", 0x5E: "í", 0x5F: "ó", 0x60: "ú", 0x7B: "ç", 0x7C: "÷",
         0x7D: "Ñ", 0x7E: "ñ", 0x7F: "█"}
SPECIAL = "®°½¿™¢£♪à èâêîôû"
EXT = {0x12: "ÁÉÓÚÜü‘¡*'—©℠•“”ÀÂÇÈÊËëÎÏïÔÙùÛ«»", 0x13: "ÃãÍÌìÒòÕõ{}\\^_|~ÄäÖöß¥¤¦ÅåØø┌┐└┘"}
PAC_ROW = {0x11: (1, 2), 0x12: (3, 4), 0x15: (5, 6), 0x16: (7, 8), 0x17: (9, 10), 0x10: (11, 11),
           0x13: (12, 13), 0x14: (14, 15)}


class CC608:
    """One caption channel (CC1). feed() takes byte pairs; .text is what is on screen."""

    def __init__(self):
        self.mode, self.last = None, None
        self.front, self.back = {}, {}       # row -> text (pop-on / paint-on)
        self.row = 15
        self.cur, self.done = "", []         # roll-up: line being typed, finished lines
        self.n, self.cc1 = 2, True
        self.text, self.typed = "", 0.0
        self.partial = False

    def rows(self, d):
        return "\n".join(t for t in (" ".join(d[r].split()) for r in sorted(d)) if t)

    def show(self, partial=False):
        if self.mode == "roll":
            lines = [x for x in self.done + ([self.cur] if partial else []) if x.strip()]
            self.text = "\n".join(" ".join(x.split()) for x in lines[-min(self.n, ROWS):])
        else:
            self.text = self.rows(self.front)
        self.partial = partial

    def put(self, ch, now, replace=False):
        self.typed, self.partial = now, False
        if self.mode == "roll":
            self.cur = (self.cur[:-1] if replace else self.cur) + ch
        elif self.mode:
            d = self.back if self.mode == "pop" else self.front
            t = d.get(self.row, "")
            d[self.row] = (t[:-1] if replace else t) + ch

    def feed(self, a, b, now):
        a, b = a & 0x7F, b & 0x7F
        if a == 0 and b == 0:
            return
        if 0x10 <= a <= 0x1F:
            if self.last == (a, b):          # control codes are sent twice
                self.last = None
                return
            self.last = (a, b)
            self.cc1 = not a & 8             # 0x18-0x1F: caption channel 2
            if self.cc1:
                self.control(a, b, now)
            return
        self.last = None
        if not self.cc1 or a < 0x10:
            return
        for c in (a, b):
            if c >= 0x20:
                self.put(BASIC.get(c, chr(c)), now)

    def control(self, a, b, now):
        if a in (0x14, 0x15) and 0x20 <= b <= 0x2F:
            if b == 0x20: self.mode = "pop"
            elif 0x25 <= b <= 0x27:
                if self.mode != "roll":
                    self.cur, self.done = "", []
                self.mode, self.n = "roll", b - 0x23
            elif b == 0x29: self.mode = "paint"
            elif b in (0x2A, 0x2B): self.mode = None          # text service: not captions
            elif b == 0x21: self.put("", now, True)
            elif b == 0x2D and self.mode == "roll":           # carriage return
                if self.cur.strip():
                    self.done = (self.done + [self.cur])[-4:]
                    self.cur = ""
                    self.show()
            elif b == 0x2C:                                   # erase what is on screen
                self.front, self.done, self.cur = {}, [], "" if self.mode == "roll" else self.cur
                self.text = ""
            elif b == 0x2E: self.back = {}
            elif b == 0x2F:                                   # pop-on: swap
                self.mode, self.front, self.back = "pop", self.back, self.front
                self.show()
            return
        if a == 0x11 and 0x30 <= b <= 0x3F:
            self.put(SPECIAL[b - 0x30], now)
        elif a in EXT and 0x20 <= b <= 0x3F:
            self.put(EXT[a][b - 0x20], now, True)
        elif a == 0x11 and 0x20 <= b <= 0x2F:                 # style change: takes a space
            self.put(" ", now)
        elif b >= 0x40 and a in PAC_ROW:
            self.row = PAC_ROW[a][1 if b & 0x20 else 0]
        elif a == 0x17 and 0x21 <= b <= 0x23:
            self.put(" ", now)

    def tick(self, now):
        """Unfinished text the sender stopped typing at."""
        if self.typed and not self.partial and now - self.typed > IDLE and self.mode in ("roll", "paint"):
            if self.mode == "paint" or self.cur.strip():
                self.show(partial=True)


def cc_pairs(au):
    """CC1/CC2 byte pairs in one video access unit."""
    head = au[:6000].replace(b"\0\0\3", b"\0\0")
    i = head.find(b"GA94\x03")
    while i >= 0:
        n = head[i + 5] & 0x1F if len(head) > i + 7 and head[i + 5] & 0x40 else 0
        for k in range(i + 7, min(i + 7 + 3 * n, len(head) - 2), 3):
            if head[k] & 7 == 4:             # valid, field 1
                yield head[k + 1], head[k + 2]
        i = head.find(b"GA94\x03", i + 5)


def stamp(b):
    return (b[0] >> 1 & 7) << 30 | b[1] << 22 | b[2] >> 1 << 15 | b[3] << 7 | b[4] >> 1


class Video:
    """TS packets -> (pts, caption pairs) in display order."""

    def __init__(self):
        self.pid, self.buf, self.heap, self.n, self.top = None, bytearray(), [], 0, None

    def push(self, ts):
        for i in range(0, len(ts) - 187, 188):
            if ts[i] != 0x47:
                continue
            pid, start = (ts[i + 1] & 0x1F) << 8 | ts[i + 2], ts[i + 1] & 0x40
            o = i + 4 + (1 + ts[i + 4] if ts[i + 3] & 0x20 else 0)
            if not ts[i + 3] & 0x10 or o >= i + 188:
                continue
            if start and ts[o:o + 3] == b"\0\0\1" and ts[o + 3] & 0xF0 == 0xE0 and self.pid in (None, pid):
                self.pid = pid
                yield from self.flush()
                self.buf = bytearray()
            if pid == self.pid and len(self.buf) < 8000:      # captions come before the picture
                self.buf += ts[o:i + 188]

    def flush(self):
        b = self.buf
        if len(b) < 20 or not b[7] & 0x80:
            return
        pts = stamp(b[9:14])
        dts = stamp(b[14:19]) if b[7] & 0x40 else pts
        if self.top is not None and abs(dts - self.top) > 900000:   # clock jump: start over
            yield from ((p, c) for p, _, c in sorted(self.heap))
            self.heap = []
        self.top = dts
        self.n += 1
        heapq.heappush(self.heap, (pts, self.n, list(cc_pairs(bytes(b[9 + b[8]:])))))
        while self.heap and self.heap[0][0] <= dts:
            p, _, c = heapq.heappop(self.heap)
            yield p, c


class Schedule:
    """The file teletext.py reads. "live": it checks such a file more often. The caption's
    place in the list changes with every update, which is how teletext.py sees a new line."""

    def __init__(self, path):
        self.path, self.k = path, 0
        self.write("", 0)

    def write(self, text, until):
        now = time.time()
        self.k = (self.k + 1) % 50
        cues = [[-1000 + i, -999.5 + i, ""] for i in range(self.k)] + [[-0.1, max(0.1, until - now), text]] if text else []
        tmp = f"{self.path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"file": "captions", "live": True, "t0": now, "delay": 0, "cues": cues}, f, ensure_ascii=False)
        os.replace(tmp, self.path)


def live(port, path):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
    s.bind(("127.0.0.1", port))
    s.settimeout(0.2)
    v, cc, out = Video(), CC608(), Schedule(path)
    shown, since, until, seen = "", 0.0, 0.0, False
    while True:
        try:
            data = s.recv(65536)
        except socket.timeout:
            data = b""
        now = time.time()
        for _, pairs in v.push(data):
            for a, b in pairs:
                cc.feed(a, b, now)
        cc.tick(now)
        if cc.text and cc.text != shown:
            if not seen:
                seen = True
                print("captions: found in the video", file=sys.stderr, flush=True)
            shown, since, until = cc.text, now, now + HOLD
            out.write(shown, until)
        elif shown and ((not cc.text and now - since >= MIN_SHOW) or now >= until):
            if now >= until:                 # old lines must not come back with the next one
                cc.text, cc.front, cc.done = "", {}, []
            shown = ""
            out.write("", 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--udp", type=int)
    ap.add_argument("--output")
    ap.add_argument("--file")
    a = ap.parse_args()
    if a.file:
        v, cc, shown = Video(), CC608(), ""
        with open(a.file, "rb") as f:
            for pts, pairs in v.push(f.read()):
                for x, y in pairs:
                    cc.feed(x, y, pts / 90000)
                cc.tick(pts / 90000)
                if cc.text != shown:
                    shown = cc.text
                    print(f"{pts / 90000:.2f} {shown!r}")
    elif a.udp and a.output:
        try:
            live(a.udp, a.output)
        except KeyboardInterrupt:
            pass
    else:
        ap.error("give --file, or --udp and --output")


if __name__ == "__main__":
    main()
