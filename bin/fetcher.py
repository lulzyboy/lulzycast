#!/usr/bin/env python3
"""Fetch now-playing titles and the XMLTV guide (systemd: lulzycast-fetch).

Replaces the old cron jobs (wget nowplaying.txt every 10 s, epg.xml hourly):
  * channels.<ch>.nowplaying_url -> channels.<ch>.nowplaying_file, every
    nowplaying_poll_seconds (default 10)
  * epg_url -> epg_xml, and each channel's own epg_url -> epg_cache_dir/<hash>.xml,
    every epg_poll_seconds (default 3600; gzipped feeds are unpacked), only replaced
    when the download parses as XML
Files are written atomically (the EPG generator never sees a partial file).
A file is only rewritten when its content changes, so its modification time
is the moment the song changed: the EPG generator uses it as the start of the
4-minute "now playing" event.
channels.json is re-read every cycle: no restart needed after edits.
"""

import json
import threading
import os
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

CONFIG = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")
UA = "lulzycast-fetcher/1.0"


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def get(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def epg_cache_path(cfg, url):
    """Where a channel's own XMLTV (epg_url) is kept. Same function in epg_generator.py."""
    import hashlib
    d = cfg.get("epg_cache_dir", "/var/lib/lulzycast/epg")
    return os.path.join(d, hashlib.sha1(url.encode()).hexdigest()[:16] + ".xml")


def get_xmltv(url):
    data = get(url, 60)
    if data[:2] == b"\x1f\x8b":   # .xml.gz feeds
        import gzip
        data = gzip.decompress(data)
    ET.fromstring(data)  # refuse truncated / HTML error pages
    return data


def atomic_write(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    except FileNotFoundError:
        pass
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True


def weather_job(cfg):
    """Weather for the teletext pages (channels.json "weather"): every capital from MET
    Norway, written to weather.file. Runs in its own thread: a slow or unreachable API
    must never delay the now-playing titles."""
    import lulzycast_weather as vw
    w = cfg.get("weather", {})
    path = w.get("file", vw.WEATHER_FILE)
    try:
        d = vw.fetch_all(w.get("user_agent", vw.DEFAULT_UA), previous=vw.load(path), log=log)
        if d["fetched"] == 0:
            log("weather: no city answered; keeping the previous data")
            return
        atomic_write(path, json.dumps(d, indent=1).encode())
    except Exception as e:
        log(f"weather: {e}")


def main():
    next_np = 0.0
    next_weather = 0.0
    weather_thread = None
    epg_due = {}  # (url, path) -> next fetch (monotonic)
    feed_status, last_written = {}, None
    errors = {}  # url -> last error (log once per error change)
    while True:
        try:
            with open(CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            log(f"config error: {e}")
            time.sleep(10)
            continue
        now = time.monotonic()

        if cfg.get("weather", {}).get("enabled") and now >= next_weather \
                and not (weather_thread and weather_thread.is_alive()):
            next_weather = now + max(600.0, float(cfg["weather"].get("poll_seconds", 1800)))
            weather_thread = threading.Thread(target=weather_job, args=(cfg,), daemon=True)
            weather_thread.start()

        if now >= next_np:
            next_np = now + float(cfg.get("nowplaying_poll_seconds", 10))
            for ch, c in cfg.get("channels", {}).items():
                url, path = c.get("nowplaying_url"), c.get("nowplaying_file")
                if not url or not path or not c.get("enabled", True):
                    continue
                try:
                    data = get(url, 5)
                    atomic_write(path, data.strip() + b"\n" if data.strip() else b"")
                    if errors.pop(url, None):
                        log(f"{ch}: now-playing feed recovered")
                except Exception as e:
                    if errors.get(url) != str(e):
                        errors[url] = str(e)
                        log(f"{ch}: now-playing fetch failed ({url}): {e}")

        # The global XMLTV plus each channel's own epg_url, each on its own timer:
        # a URL that is new (or changed) in the config is fetched right away.
        jobs = {}
        if cfg.get("epg_url") and cfg.get("epg_xml"):
            jobs[cfg["epg_url"]] = cfg["epg_xml"]
        for c in cfg.get("channels", {}).values():
            u = c.get("epg_url")
            if u and c.get("enabled", True) and u not in jobs:
                jobs[u] = epg_cache_path(cfg, u)
        poll = float(cfg.get("epg_poll_seconds", 3600))
        for url, path in jobs.items():
            if now < epg_due.get((url, path), 0):
                continue
            try:
                data = get_xmltv(url)
                if atomic_write(path, data):
                    log(f"EPG updated from {url} ({len(data)} bytes)")
                errors.pop(url, None)
                epg_due[(url, path)] = now + poll
                feed_status[url] = {"ok": True, "at": int(time.time()), "bytes": len(data),
                                    "programmes": data.count(b"<programme")}
            except Exception as e:
                epg_due[(url, path)] = now + min(poll, 300)  # retry sooner after a failure
                feed_status[url] = {"ok": False, "at": int(time.time()), "error": str(e)[:200]}
                if errors.get(url) != str(e):
                    errors[url] = str(e)
                    log(f"EPG fetch failed ({url}): {e}; keeping the previous {path}")
        # for the web page: last result of each feed still in the config
        cur = {u: feed_status[u] for u in jobs if u in feed_status}
        if cur != last_written:
            try:
                atomic_write(os.path.join(cfg.get("runtime_dir", "/run/lulzycast-ts"), "epg_status.json"),
                             json.dumps(cur, indent=1).encode())
                last_written = cur
            except OSError:
                pass
        time.sleep(1)


if __name__ == "__main__":
    main()
