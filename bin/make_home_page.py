#!/usr/bin/env python3
"""Build teletext page 100 (home): the station logo in block graphics (if there is one),
a greeting text and an index of the other pages. Page numbers come from channels.json.

  make_home_page.py [--text greeting.txt] [-o /etc/lulzycast/teletext.t42]

Logo: "big" (15 pixel rows = 5 text rows) and "big_caption" from the teletext logo file
(see LOGO_FILE in epg_generator.py). Without it the page has the plain title bar.
Greeting: --text, else HOME_TEXT if it exists, else a short default.
"""
import argparse, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import epg_generator as eg

HOME_TEXT = "/etc/lulzycast/home_page.txt"
GREETING = """Welcome to teletext.

Use the index below, or enter a page
number on your remote control."""


def logo_rows(logo: dict):
    """Rows 1-6: the big logo (white mosaics on black) and its caption underneath."""
    px = logo["big"]
    if len(px) != 15 or len({len(r) for r in px}) != 1 or (len(px[0]) + 1) // 2 > 38:
        raise SystemExit("teletext logo: 'big' must be 15 rows of equal length, at most 76 pixels wide")
    cells = eg.mosaic_cells(px)
    lead = (39 - len(cells[0])) // 2
    rows = [[0x20] * lead + [0x17] + c for c in cells]
    cap = logo.get("big_caption", "")
    if cap:
        rows.append([0x20] * (lead + 1) + [eg.WHITE, "  ".join(cap)[:38 - lead]])
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--text", help=f"greeting text file (default: {HOME_TEXT}, else built in)")
    ap.add_argument("-o", "--output", default="/etc/lulzycast/teletext.t42")
    ap.add_argument("--config", default="/etc/lulzycast/channels.json")
    a = ap.parse_args()
    cfg = json.load(open(a.config))
    src = a.text or (HOME_TEXT if os.path.exists(HOME_TEXT) else None)
    text = (open(src, encoding="utf-8").read() if src else GREETING).rstrip("\n").split("\n")
    m, pg = eg.ttx_num(100)
    Y, W, C, R, G = eg.YELLOW, eg.WHITE, eg.CYAN, eg.RED, eg.GREEN
    logo = eg.load_logo()
    if logo.get("big"):
        rows = {r + 1: cells for r, cells in enumerate(logo_rows(logo))}
        first = 7
    else:
        b1, b2 = eg.ttx_banner(m, (cfg.get("teletext", {}).get("header") or cfg.get("network_name") or "Teletext")[:34])
        rows, first = {}, 4
    for i, line in enumerate(text[:12]):
        rows[first + i] = [line[:40]]
    # index: every channel with a guide page (short name = last word of the service name),
    # then the optional pages that are switched on
    guide = sorted({int(c["teletext_guide_page"]): c["service_name"].split()[-1][:7]
                    for c in cfg["channels"].values()
                    if c.get("teletext_guide_page") and c.get("enabled", True)}.items())
    entries = [(n, p) for p, n in guide]
    st, ws, rs = eg.schedule_settings(cfg), eg.weather_settings(cfg), eg.recent_settings(cfg)
    qs, ss = eg.quiz_settings(cfg), eg.subtitle_settings(cfg)
    rp = [k for k in rs.get("channels", []) if cfg["channels"].get(k, {}).get("teletext_guide_page")]
    recent = int(cfg["channels"][rp[0]]["teletext_guide_page"]) + rs["offset"] if rs["enabled"] and rp else None
    if recent:
        entries.append(("Played", recent))
    ent = lambda n, p: [W, f"{n:<7}", C, f"{p:<4}"]
    if st["enabled"]:
        rows[19] = [Y, f"{'TV Guide':<26}", W, "7 days ", C, str(st["page"])]
    rows[20] = sum((ent(n, p) for n, p in entries[:3]), [])
    rows[21] = sum((ent(n, p) for n, p in entries[3:6]), [])
    if ws["enabled"]:
        rows[22] = [Y, "Weather", W, "Map", C, f"{ws['map_page']} ", W, "Now", C, f"{ws['list_page']} ",
                    W, "5 Days", C, str(ws["list_page"] + 1)]
    extra = []
    if qs["enabled"]:
        extra += [Y, qs["title"][:12], C, f"{qs['page']}  "]
    if ss["enabled"]:
        extra += [Y, "Song subtitles", C, str(ss["page"])]
    rows[23] = extra
    # coloured keys: red, green, yellow, cyan
    keys = [(l, p) for l, p, on in (("TV Guide", st["page"], st["enabled"]), ("Weather", ws["map_page"], ws["enabled"]),
                                    ("Quiz", qs["page"], qs["enabled"]), ("Played", recent, bool(recent))) if on]
    keys = (keys + [("Index", 100)] * 4)[:4]
    rows[24] = sum(([col, l] for col, (l, _) in zip((R, G, Y, C), keys)), [])
    body = [eg.ttx_row(m, r, *rows.get(r, [])) for r in range(1, 25)]
    if not logo.get("big"):
        body[0:2] = [b1, b2]
    data = eg.ttx_header(m, pg, " " * 32) + b"".join(body)
    data += eg.ttx_links(m, [eg.ttx_num(p) for _, p in keys] + [eg.ttx_num(100)])
    tmp = a.output + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, a.output)
    print(f"page 100 written to {a.output}")


if __name__ == "__main__":
    main()
