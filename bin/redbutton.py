#!/usr/bin/env python3
"""HbbTV red button: teletext pages (T42) -> files for the red-button web app.

For every channel with "hbbtv": true, epg_generator.py calls build() on each
round. It reads the channel's teletext pages (its T42 file + the guide pages),
renders each page to HTML (level 1 teletext: colours, mosaics, double height,
English character set, fastext links from packet X/27/0) and writes

  <web_dir>/<channel>/index.json      page list + header text
  <web_dir>/<channel>/<page>.json     {"sub": [html, ...], "links": [red, green, yellow, blue]}

next to the app itself (index.html, app.js, app.css, copied from bin/web/redbutton).
Files are only rewritten when their content changes. nginx serves <web_dir> as
<public_base_url>/redbutton/; the AIT in the channel's stream points TVs there.
"""

import json
import os
import shutil

HAM84 = [0x15, 0x02, 0x49, 0x5E, 0x64, 0x73, 0x38, 0x2F,
         0xD0, 0xC7, 0x8C, 0x9B, 0xA1, 0xB6, 0xFD, 0xEA]
UNHAM = {v: i for i, v in enumerate(HAM84)}
# English (UK) national option subset of G0
ENGLISH = {0x23: "£", 0x24: "$", 0x40: "@", 0x5B: "←", 0x5C: "½", 0x5D: "→", 0x5E: "↑",
           0x5F: "#", 0x60: "—", 0x7B: "¼", 0x7C: "‖", 0x7D: "¾", 0x7E: "÷", 0x7F: "■"}
APP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web", "redbutton")


def unham(b):
    return UNHAM.get(b)


# --------------------------------------------------------------------------- T42 -> pages

def parse_t42(data, pages=None):
    """{page number (int, 100-899): [subpage, ...]}; a subpage is
    {"sub": subcode, "rows": {row: 40 bytes (7-bit)}, "links": [6 page numbers or None]}."""
    pages = {} if pages is None else pages
    current = {}                      # magazine -> subpage being filled
    for i in range(0, len(data) - 41, 42):
        pkt = data[i:i + 42]
        a, b = unham(pkt[0]), unham(pkt[1])
        if a is None or b is None:
            continue
        mag = a & 7 or 8
        row = (a >> 3) | (b << 1)
        if row == 0:
            u, t = unham(pkt[2]), unham(pkt[3])
            s = [unham(x) for x in pkt[4:8]]
            if u is None or t is None or None in s:
                current.pop(mag, None)
                continue
            if u > 9 or t > 9:            # hex page numbers: time filling / not for viewing
                current.pop(mag, None)
                continue
            num = mag * 100 + t * 10 + u
            sub = (s[3] & 3) << 12 | s[2] << 8 | (s[1] & 7) << 4 | s[0]
            page = {"sub": sub, "rows": {0: bytes(x & 0x7F for x in pkt[2:42])}, "links": None}
            subs = pages.setdefault(num, [])
            for k, old in enumerate(subs):           # same subcode again: the newer copy wins
                if old["sub"] == sub:
                    subs[k] = page
                    break
            else:
                subs.append(page)
            current[mag] = page
        elif 1 <= row <= 24:
            page = current.get(mag)
            if page is not None:
                page["rows"][row] = bytes(x & 0x7F for x in pkt[2:42])
        elif row == 27:
            page = current.get(mag)
            if page is not None and unham(pkt[2]) == 0:
                page["links"] = x27_links(pkt, mag)
    return pages


def x27_links(pkt, mag):
    """Packet X/27/0 -> 6 linked page numbers (None = no link)."""
    out = []
    for k in range(6):
        d = [unham(x) for x in pkt[3 + 6 * k:9 + 6 * k]]
        if None in d:
            out.append(None)
            continue
        u, t = d[0], d[1]
        rel = ((d[3] >> 3) & 1) | (((d[5] >> 2) & 3) << 1)
        if u > 9 or t > 9:
            out.append(None)
            continue
        m = (mag & 7) ^ rel
        out.append((m or 8) * 100 + t * 10 + u)
    return out


# --------------------------------------------------------------------------- page -> HTML

def esc(ch):
    return {"&": "&amp;", "<": "&lt;", ">": "&gt;"}.get(ch, ch)


def g0(b):
    return ENGLISH.get(b, chr(b))


def render_row(data, r, header=None):
    """One display row (40 bytes) -> (html, has double height). Level 1 spacing attributes,
    set-at / set-after as in ETS 300 706. Runs of equal style become one positioned span;
    mosaic cells are drawn with blocks."""
    fg, bg = 7, 0
    graphics = separated = hold = conceal = dh = False
    held = 0x20
    cells = []                          # (fg, bg, dh, conceal, kind, value)
    any_dh = False
    for col in range(40):
        c = data[col] if col < len(data) else 0x20
        if header is not None and col < 8:
            cells.append((7, 0, False, False, "t", header[col]))
            continue
        nfg, ngraphics, ndh = fg, graphics, dh
        if c < 0x20:
            # set-at attributes
            if c == 0x0C:
                dh = ndh = False
            elif c == 0x18:
                conceal = True
            elif c == 0x19:
                separated = False
            elif c == 0x1A:
                separated = True
            elif c == 0x1C:
                bg = 0
            elif c == 0x1D:
                bg = fg
            elif c == 0x1E:
                hold = True
            # displayed as space, or the held mosaic
            if hold and graphics:
                cells.append((fg, bg, dh, conceal, "m", (held, separated)))
            else:
                cells.append((fg, bg, dh, conceal, "t", " "))
            # set-after attributes
            if c <= 0x07:
                nfg, ngraphics = c, False
                conceal = False
            elif c in (0x0D, 0x0F):
                ndh = True
            elif 0x10 <= c <= 0x17:
                nfg, ngraphics = c - 0x10, True
                conceal = False
            elif c == 0x1F:
                hold = False
            if ngraphics != graphics:
                held = 0x20
            fg, graphics, dh = nfg, ngraphics, ndh
            any_dh = any_dh or dh
            continue
        if graphics and (c < 0x40 or c >= 0x60):
            held = c
            cells.append((fg, bg, dh, conceal, "m", (c, separated)))
        else:
            cells.append((fg, bg, dh, conceal, "t", g0(c)))
        any_dh = any_dh or dh
    out, col = [], 0
    while col < 40:
        fg_, bg_, dh_, cn, kind, val = cells[col]
        cls = f"f{fg_} b{bg_}" + (" dh" if dh_ else "") + (" cn" if cn else "")
        if kind == "m":
            code, sep = val
            bits = [(code >> b) & 1 for b in (0, 1, 2, 3, 4, 6)]
            blocks = "".join(f'<b class="k{n}"></b>' for n, on in enumerate(bits) if on)
            out.append(f'<i class="{cls} m{" sp" if sep else ""}" style="left:{col * 26}px">{blocks}</i>')
            col += 1
            continue
        start, text = col, []
        while col < 40 and cells[col][4] == "t" and cells[col][:4] == (fg_, bg_, dh_, cn):
            text.append(cells[col][5])
            col += 1
        n = col - start
        if not "".join(text).strip():
            if bg_ == 0:                # blank on black: nothing to draw
                continue
            inner = ""                  # blank on a colour: just the background
        else:                           # one fixed-width cell per character
            inner = "<u>" + "".join(f"<em>{esc(t)}</em>" for t in text) + "</u>"
        out.append(f'<s class="{cls}" style="left:{start * 26}px;width:{n * 26}px">{inner}</s>')
    return "".join(out), any_dh


def render_page(num, page):
    rows = page["rows"]
    html = []
    hdr = rows.get(0)
    head = f"P{num:<7}"
    top = bytes(hdr[8:32]) if hdr else b" " * 24
    line = (head.encode() + top + b"        ")[:40]
    h, _ = render_row(line[:32], 0, header=head)
    html.append(f'<div class="r" style="top:0px">{h}<span class="clk" style="left:{32 * 26}px"></span></div>')
    skip = False
    for r in range(1, 25):
        if skip:
            skip = False
            continue
        data = rows.get(r)
        if data is None:
            continue
        h, any_dh = render_row(data, r)
        if h.strip():
            html.append(f'<div class="r" style="top:{r * 26}px">{h}</div>')
        skip = any_dh and r < 23
    return "".join(html)


# --------------------------------------------------------------------------- output

def atomic_write(path, content):
    try:
        with open(path, "r", encoding="utf-8") as f:
            if f.read() == content:
                return False
    except OSError:
        pass
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True


def install_app(web_dir):
    """Copy the app (index.html, app.js, app.css) into web_dir when it changed."""
    os.makedirs(web_dir, exist_ok=True)
    os.chmod(web_dir, 0o755)
    for name in sorted(os.listdir(APP_DIR)):
        src, dst = os.path.join(APP_DIR, name), os.path.join(web_dir, name)
        with open(src, "r", encoding="utf-8") as f:
            text = f.read()
        atomic_write(dst, text)
        if name == "index.html":        # the same page for desktop browsers (see the nginx map)
            atomic_write(os.path.join(web_dir, "index.xhtml"), text)


def build_channel(web_dir, ch, t42_paths, header=""):
    """Render one channel's pages into web_dir/<ch>/. Returns the number of pages."""
    pages = {}
    for p in t42_paths:
        try:
            with open(p, "rb") as f:
                parse_t42(f.read(), pages)
        except OSError:
            continue
    d = os.path.join(web_dir, ch)
    os.makedirs(d, exist_ok=True)
    os.chmod(d, 0o755)
    nums = sorted(n for n in pages if 100 <= n <= 899)
    for n in nums:
        subs = sorted(pages[n], key=lambda s: s["sub"])
        links = next((s["links"] for s in subs if s["links"]), None) or [None] * 6
        atomic_write(os.path.join(d, f"{n}.json"),
                     json.dumps({"sub": [render_page(n, s) for s in subs], "links": links[:4]},
                                ensure_ascii=False, separators=(",", ":")))
    for name in os.listdir(d):                  # pages that are gone
        stem = name[:-5] if name.endswith(".json") else None
        if stem and stem.isdigit() and int(stem) not in pages:
            os.remove(os.path.join(d, name))
    atomic_write(os.path.join(d, "index.json"),
                 json.dumps({"pages": nums, "first": 100 if 100 in pages else (nums[0] if nums else 100),
                             "name": header}, ensure_ascii=False, separators=(",", ":")))
    return len(nums)


def remove_channel(web_dir, ch):
    d = os.path.join(web_dir, ch)
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
