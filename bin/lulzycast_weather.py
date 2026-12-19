#!/usr/bin/env python3
"""Weather for the teletext pages: EU capitals, the map outline and the MET Norway fetch.

Used by fetcher.py (downloads, every weather.poll_seconds) and epg_generator.py
(renders the map page and the capitals list from WEATHER_FILE).
Data: MET Norway Locationforecast 2.0 (https://api.met.no), CC BY 4.0: the pages
credit "MET Norway". Map outline: Natural Earth 50m land (public domain).
"""
import datetime
import json
import math
import os
import urllib.request
from zoneinfo import ZoneInfo

WEATHER_FILE = "/var/lib/lulzycast/weather.json"
MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat:.2f}&lon={lon:.2f}"
DEFAULT_UA = "lulzycast-teletext/1.0"

# name, country, lat, lon, time zone
CAPITALS = [
    ("Amsterdam", "NL", 52.37, 4.90, "Europe/Amsterdam"),
    ("Athens", "GR", 37.98, 23.73, "Europe/Athens"),
    ("Berlin", "DE", 52.52, 13.40, "Europe/Berlin"),
    ("Bratislava", "SK", 48.15, 17.11, "Europe/Bratislava"),
    ("Brussels", "BE", 50.85, 4.35, "Europe/Brussels"),
    ("Bucharest", "RO", 44.43, 26.10, "Europe/Bucharest"),
    ("Budapest", "HU", 47.50, 19.04, "Europe/Budapest"),
    ("Copenhagen", "DK", 55.68, 12.57, "Europe/Copenhagen"),
    ("Dublin", "IE", 53.35, -6.26, "Europe/Dublin"),
    ("Helsinki", "FI", 60.17, 24.94, "Europe/Helsinki"),
    ("Lisbon", "PT", 38.72, -9.14, "Europe/Lisbon"),
    ("Ljubljana", "SI", 46.06, 14.51, "Europe/Ljubljana"),
    ("Luxembourg", "LU", 49.61, 6.13, "Europe/Luxembourg"),
    ("Madrid", "ES", 40.42, -3.70, "Europe/Madrid"),
    ("Nicosia", "CY", 35.17, 33.36, "Asia/Nicosia"),
    ("Paris", "FR", 48.86, 2.35, "Europe/Paris"),
    ("Prague", "CZ", 50.08, 14.44, "Europe/Prague"),
    ("Riga", "LV", 56.95, 24.11, "Europe/Riga"),
    ("Rome", "IT", 41.90, 12.50, "Europe/Rome"),
    ("Sofia", "BG", 42.70, 23.32, "Europe/Sofia"),
    ("Stockholm", "SE", 59.33, 18.07, "Europe/Stockholm"),
    ("Tallinn", "EE", 59.44, 24.75, "Europe/Tallinn"),
    ("Valletta", "MT", 35.90, 14.51, "Europe/Malta"),
    ("Vienna", "AT", 48.21, 16.37, "Europe/Vienna"),
    ("Vilnius", "LT", 54.69, 25.28, "Europe/Vilnius"),
    ("Warsaw", "PL", 52.23, 21.01, "Europe/Warsaw"),
    ("Zagreb", "HR", 45.81, 15.98, "Europe/Zagreb"),
]

# Map: equirectangular box, one character per pixel ("#" land), MAP_W x MAP_H
# teletext sextant pixels = MAP_W/2 columns x MAP_H/3 rows.
LON0, LON1, LAT0, LAT1 = -11.0, 35.0, 34.0, 61.5
MASK = [
    "...................##############.....################",
    "...................##############.....################",
    "...........#.......###############.....#####...#######",
    "...................################.....#......#######",
    "...................################......#############",
    "....................####..########.....###############",
    ".......###..........###...######.......###############",
    ".......##............#....#######........#############",
    "......#####................######.#......#############",
    "......#####............###.######.#...##.#############",
    "......####............###...####.....#################",
    "......####............###..#####.....#################",
    ".......####...........###.####.......#################",
    ".......####............####.#.........################",
    "...###.#####...........##.#.......#..#################",
    "...####..###...........###..#...######################",
    ".#####...####..........######.########################",
    ".#####...####.......##################################",
    "..####..######.....###################################",
    ".#####..#######...####################################",
    ".###...########...####################################",
    ".##....#######...#####################################",
    "........######..######################################",
    ".......######..#######################################",
    ".......#......########################################",
    ".............#########################################",
    "...........###########################################",
    "...........###########################################",
    "........##############################################",
    "........##############################################",
    "..........############################################",
    "..........############################################",
    "...........###########################################",
    "...........######################################..###",
    "............####################################....##",
    "...........#################.###################...###",
    "...........#################.##################.....##",
    "...........#################...################.......",
    "...........###########...###...################.......",
    "...##############.###....####....#############........",
    "..###############........####....#############........",
    "..###############......#..####.....###########........",
    "..###############......#...#####...###########......##",
    "..##############.......#....####....##########....####",
    "..#############........#.....####...##################",
    "..############........###.....####.######...#..#######",
    "..###########..........##......##.#.#####...##########",
    "..###########...#......#.......##...####...###########",
    "..###########..........#........#....###....##########",
    "..###########...................#....####...##########",
    "..###########..................#......###...##########",
    "..##########...............####.......###...##########",
    "..#########.................###.......##.....#########",
    "...#.######.........#####.....#.......##.....#########",
    ".....##.......############.....................##.###.",
    ".............############..........................#..",
    "......#.....##############............................",
    ".....#####################...............###.......##.",
    ".....#####################.........................#..",
    ".....####################.............................",
]
MAP_W, MAP_H = len(MASK[0]), len(MASK)


def to_pixel(lat, lon):
    px = int((lon - LON0) / (LON1 - LON0) * MAP_W)
    py = int((LAT1 - lat) / (LAT1 - LAT0) * MAP_H)
    return min(max(px, 0), MAP_W - 1), min(max(py, 0), MAP_H - 1)


SYMBOL_WORDS = [("thunder", "Thdr"), ("sleet", "Slet"), ("snow", "Snow"), ("rainshowers", "Shwr"),
                ("rain", "Rain"), ("fog", "Fog"), ("partlycloudy", "Pcld"), ("cloudy", "Cldy"),
                ("fair", "Fair"), ("clearsky_night", "Clr"), ("clearsky", "Sun")]


def symbol_word(code):
    """MET symbol_code (e.g. 'lightrainshowers_day') -> 4-letter word for teletext."""
    code = code or ""
    for key, word in SYMBOL_WORDS:
        if key in code:
            return word
    return ""


def summarize(met, tz):
    """MET compact JSON -> {temp, word, high, low} (high/low over the next 24 hours)."""
    ts = met["properties"]["timeseries"]
    now = ts[0]["data"]
    t0 = datetime.datetime.fromisoformat(ts[0]["time"].replace("Z", "+00:00"))
    day = [t["data"]["instant"]["details"]["air_temperature"] for t in ts
           if datetime.datetime.fromisoformat(t["time"].replace("Z", "+00:00")) - t0 < datetime.timedelta(hours=24)]
    sym = (now.get("next_1_hours") or now.get("next_6_hours") or {}).get("summary", {}).get("symbol_code", "")
    return {"temp": now["instant"]["details"]["air_temperature"], "word": symbol_word(sym), "symbol": sym,
            "high": max(day) if day else None, "low": min(day) if day else None,
            "days": daily(ts, tz)}


def daily(ts, tz, ndays=6):
    """Per local day (today + next days): high, low and the weather around midday."""
    zone = ZoneInfo(tz)
    by_day = {}
    for t in ts:
        lt = datetime.datetime.fromisoformat(t["time"].replace("Z", "+00:00")).astimezone(zone)
        d = by_day.setdefault(lt.date().isoformat(), {"temps": [], "sym": None, "symdist": 99})
        d["temps"].append(t["data"]["instant"]["details"]["air_temperature"])
        sym = (t["data"].get("next_6_hours") or t["data"].get("next_1_hours") or {}).get("summary", {}).get("symbol_code")
        if sym and abs(lt.hour - 12) < d["symdist"]:      # the forecast nearest to midday
            d["sym"], d["symdist"] = sym, abs(lt.hour - 12)
    out = []
    for date in sorted(by_day)[:ndays]:
        d = by_day[date]
        out.append({"date": date, "high": max(d["temps"]), "low": min(d["temps"]), "word": symbol_word(d["sym"])})
    return out


def sun_times(lat, lon, date, tz):
    """Local sunrise and sunset (NOAA solar equations) -> ("07:52", "16:20"); None in polar day/night."""
    n = date.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    cos_ha = math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(decl)) - math.tan(la) * math.tan(decl)
    if not -1 <= cos_ha <= 1:
        return None
    ha = math.degrees(math.acos(cos_ha))
    zone = ZoneInfo(tz)
    midnight = datetime.datetime(date.year, date.month, date.day, tzinfo=datetime.timezone.utc)
    res = []
    for sign in (1, -1):        # sunrise, sunset (minutes after midnight UTC)
        m = 720 - 4 * (lon + sign * ha) - eqt
        res.append((midnight + datetime.timedelta(minutes=m)).astimezone(zone).strftime("%H:%M"))
    return tuple(res)


def fetch_all(user_agent=DEFAULT_UA, timeout=10, log=print, previous=None):
    """Fetch every capital, one request at a time. Cities that fail keep their previous value."""
    out = dict((previous or {}).get("cities", {}))
    ok = 0
    for name, cc, lat, lon, tz in CAPITALS:
        try:
            req = urllib.request.Request(MET_URL.format(lat=lat, lon=lon), headers={"User-Agent": user_agent})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                s = summarize(json.load(r), tz)
            s["t"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
            out[name] = s
            ok += 1
        except Exception as e:   # one city failing must not stop the rest
            log(f"weather: {name}: {e}")
    return {"updated": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "fetched": ok, "cities": out}


def load(path=WEATHER_FILE):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
