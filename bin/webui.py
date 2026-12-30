#!/usr/bin/env python3
"""lulzycast-web: browser settings page for Lulzycast (systemd: lulzycast-web).

Edit channels.json (sources, backups, names, bitrates, audio tracks, global
settings), see what an apply would restart before doing it, apply, roll back
from history, set up Telegram alerts, upload the fault screen, view status and
logs, restart a channel.

Security
  * password login (PBKDF2 hash in /etc/lulzycast/web.conf, mode 600):
      lulzycastctl web-password        (or: webui.py --set-password)
    Without a password the page refuses every login.
  * only clients from channels.json "web.allow" (default: loopback + private LAN
    ranges) get an answer at all; failed logins are rate limited
  * session cookie HttpOnly + SameSite=Strict, plus a CSRF token on every change
  * plain HTTP: keep it on the LAN or behind a VPN / TLS reverse proxy

channels.json "web": {"enabled": true, "bind": "0.0.0.0", "port": 8088, "allow": [...]}
"""
import base64
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CONFIG = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")
ETC = os.path.dirname(CONFIG)
WEB_CONF = os.path.join(ETC, "web.conf")
ALERTS_FILE = os.environ.get("LULZYCAST_ALERTS", os.path.join(ETC, "alerts.conf"))
BIN = os.path.dirname(os.path.realpath(__file__))


def _load_valid_source():
    """lulzycastctl's valid_source(), so the web page accepts exactly what the config check does."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("lulzycastctl_mod", os.path.join(BIN, "lulzycastctl"))
    spec = importlib.util.spec_from_loader("lulzycastctl_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod.valid_source


VALID_SOURCE = _load_valid_source()
CTL = os.path.join(BIN, "lulzycastctl")
STATIC = os.path.join(BIN, "web")
HISTORY_DIR = os.environ.get("LULZYCAST_WEB_HISTORY", "/var/lib/lulzycast/config-history")
HISTORY_KEEP = 50
SESSION_HOURS = 12
MAX_JSON = 5 << 20
MAX_UPLOAD = 300 << 20
DEFAULT_ALLOW = ["127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
                 "100.64.0.0/10", "fc00::/7", "fe80::/10"]
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

SESSIONS = {}            # token -> {"csrf", "expires"}
FAILS = {}               # ip -> [count, until]
LOCK = threading.Lock()  # config writes / applies one at a time


def log(msg):
    print(msg, flush=True)


# ------------------------------------------------------------------ password

def hash_password(pw, iterations=310_000):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def check_password(pw, stored):
    try:
        algo, it, salt, dk = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", pw.encode(), base64.b64decode(salt), int(it))
        return hmac.compare_digest(got, base64.b64decode(dk))
    except Exception:
        return False


MAX_SRT = 4 << 20
SUBTITLE_DELAY = 1.0
# public copies for web players (served by nginx at /subtitles/<id>.json, see lulzycastctl)
WEB_SUBTITLE_LEAD = 1.5   # s: HLS clock vs this server's output, measured on a MediaMTX CDN
WEB_SUBTITLES_DIR = os.environ.get("LULZYCAST_WEB_SUBTITLES", "/var/lib/lulzycast/web-subtitles")
SRT_TIME = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")


def parse_srt(data):
    """SubRip (or WebVTT) bytes -> [[start s, end s, text], ...] sorted by start."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n")):
        lines = block.strip("\n").split("\n")
        for i, line in enumerate(lines):
            m = SRT_TIME.search(line)
            if m:
                g = [int(x) for x in m.groups()]
                start = g[0] * 3600 + g[1] * 60 + g[2] + int(m.group(4).ljust(3, "0")) / 1000
                end = g[4] * 3600 + g[5] * 60 + g[6] + int(m.group(8).ljust(3, "0")) / 1000
                body = "\n".join(lines[i + 1:]).strip()
                if body and end > start:
                    cues.append([round(start, 3), round(end, 3), body[:500]])
                break
    return sorted(cues)


def write_schedule(path, name, t0, delay, cues):
    """<runtime>/<id>_subtitles.json, read by the channel's teletext.py."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"file": name, "t0": t0, "delay": delay, "cues": cues}, f, ensure_ascii=False)
    os.replace(tmp, path)


def web_delay(c):
    """Unset: the TV delay minus WEB_SUBTITLE_LEAD. The script times lines by the HLS
    clock of the frame on screen, which is stamped where the stream enters the HLS
    server, a little before this server sends the same frame out."""
    if "web_subtitle_delay" in c:
        return float(c["web_subtitle_delay"])
    return max(0.0, float(c.get("subtitle_delay", SUBTITLE_DELAY)) - WEB_SUBTITLE_LEAD)


def write_web_subtitles(ch, c, name, t0, cues, stop):
    """<WEB_SUBTITLES_DIR>/<id>.json for lulzycast-subtitles.js: the last few files'
    lines. Each item: "start" = the clock time its media position 0 shows on the web
    stream, "from" = when it takes over from the item before (a new file, a seek, a
    stop). No key, no file names: only what the viewers see anyway."""
    if not c.get("web_subtitles"):
        return
    os.makedirs(WEB_SUBTITLES_DIR, mode=0o755, exist_ok=True)
    path = os.path.join(WEB_SUBTITLES_DIR, f"{ch}.json")
    now = time.time()
    delay = web_delay(c)
    start = (now if stop else t0) + delay
    ident = hashlib.sha1(name.encode()).hexdigest()[:8] if not stop else ""
    try:
        with open(path, encoding="utf-8") as f:
            items = json.load(f).get("items", [])
    except (OSError, ValueError, AttributeError):
        items = []
    last = items[-1] if items else None
    if last and last.get("id") == ident and (stop or abs(last.get("start", 0) - start) < 0.5):
        if not stop:
            last["cues"] = cues                           # same file, same start: keep it
    else:
        # a new file takes over where it started; a seek or a stop from now on
        frm = start if (not stop and (not last or last.get("id") != ident)) else now + delay
        if last:
            frm = max(frm, last.get("from", 0))
        item = {"id": ident, "from": round(frm, 3), "start": round(start, 3), "cues": cues}
        if last and last.get("id") == ident and last.get("langs") and not stop:
            item["langs"] = last["langs"]                 # a seek: the translations still fit
        items.append(item)
    # a viewer can be a few minutes behind live: keep what they may still be watching
    # (an item ends where the next takes over)
    items = [x for i, x in enumerate(items) if i + 1 == len(items) or items[i + 1]["from"] > now - 900][-4:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"updated": round(now, 3), "original": c.get("teletext_language", "eng"), "items": items},
                  f, ensure_ascii=False)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def web_subtitles(ch, c, name, t0, cues, stop):
    try:
        write_web_subtitles(ch, c, name, t0, cues, stop)
    except (OSError, ValueError) as e:   # never costs the channel its own subtitles
        log(f"web subtitles for {ch}: {e}")


def web_translation(ch, c, name, lang, cues):
    """Add a translation's lines to the web file's item for the same file (if any)."""
    if not c.get("web_subtitles"):
        return
    path = os.path.join(WEB_SUBTITLES_DIR, f"{ch}.json")
    ident = hashlib.sha1(name.encode()).hexdigest()[:8]
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        items = d.get("items", [])
        if not items or items[-1].get("id") != ident:
            return
        items[-1].setdefault("langs", {})[lang] = cues
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except (OSError, ValueError, AttributeError) as e:
        log(f"web subtitles for {ch} ({lang}): {e}")


def read_kv(path):
    out = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


def write_private(path, text):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def set_password_cli():
    if len(sys.argv) > 2 and sys.argv[2] == "--random":
        pw = secrets.token_urlsafe(12)
        print(f"new web password: {pw}")
    else:
        pw = getpass.getpass("new web password: ")
        if len(pw) < 8:
            sys.exit("too short (8 characters at least)")
        if getpass.getpass("again: ") != pw:
            sys.exit("passwords differ")
    write_private(WEB_CONF, "# lulzycast-web login (PBKDF2). Set with: lulzycastctl web-password\n"
                            f"WEB_PASSWORD_HASH={hash_password(pw)}\n")
    SESSIONS.clear()
    print(f"saved to {WEB_CONF}")


# ------------------------------------------------------------------ helpers

def load_raw():
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def web_settings(raw=None):
    try:
        w = (raw or load_raw()).get("web", {})
    except Exception:
        w = {}
    return {"enabled": w.get("enabled", True), "bind": w.get("bind", "0.0.0.0"),
            "port": int(w.get("port", 8088)), "allow": w.get("allow", DEFAULT_ALLOW)}


def run(cmd, timeout=60, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    return r.returncode, (r.stdout + r.stderr).strip()


def with_draft(draft, fn):
    """Write a draft config to a private temp file and call fn(path)."""
    d = tempfile.mkdtemp(prefix="lulzycast-web-")
    try:
        path = os.path.join(d, "channels.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(draft, f, indent=2, ensure_ascii=False)
        return fn(path)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def check_draft(draft):
    def go(path):
        code, out = run([CTL, "--config", path, "check"])
        if code != 0:
            errs = [l for l in out.splitlines() if not l.startswith("warning")]
            return {"ok": False, "error": "\n".join(errs).replace("lulzycastctl: ", "") or out}
        warnings = [l for l in out.splitlines() if l.startswith("warning")]
        code, plan = run([CTL, "--config", path, "plan"])
        return {"ok": True, "warnings": warnings, "plan": json.loads(plan) if code == 0 else None}
    return with_draft(draft, go)


def config_rev():
    """Fingerprint of channels.json as it is on disk (detects edits made elsewhere)."""
    try:
        with open(CONFIG, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        return ""


def save_config(raw):
    os.makedirs(HISTORY_DIR, exist_ok=True)
    if os.path.exists(CONFIG):
        shutil.copy2(CONFIG, os.path.join(HISTORY_DIR, time.strftime("%Y%m%d-%H%M%S") + ".json"))
        for old in sorted(os.listdir(HISTORY_DIR))[:-HISTORY_KEEP]:
            os.remove(os.path.join(HISTORY_DIR, old))
    mode = os.stat(CONFIG).st_mode & 0o777 if os.path.exists(CONFIG) else 0o644
    tmp = CONFIG + ".web.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(raw, indent=2, ensure_ascii=False) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, CONFIG)


def status(raw):
    rundir = raw.get("runtime_dir", "/run/lulzycast-ts")
    chans = list(raw.get("channels", {}))
    muxes = list(raw.get("multiplexes", {}))
    svc = ["lulzycast-monitor", "lulzycast-udphttp", "lulzycast-srt-shared", "lulzycast-epg", "lulzycast-fetch", "lulzycast-muxd"]
    units = [f"lulzycast-ts@{c}.service" for c in chans] + [f"lulzycast-mux@{m}.service" for m in muxes] + \
        [s + ".service" for s in svc]
    _, out = run(["systemctl", "is-active", *units], timeout=15)
    states = dict(zip(units, out.splitlines()))
    try:
        with open(os.path.join(rundir, "monitor.json"), encoding="utf-8") as f:
            mon = json.load(f)
    except (OSError, ValueError):
        mon = {}
    res = {"services": {s: states.get(s + ".service", "unknown") for s in svc},
           "monitor_checked_at": mon.get("checked_at"), "now": int(time.time()), "channels": {},
           "muxes": {m: states.get(f"lulzycast-mux@{m}.service", "unknown") for m in muxes}}
    try:
        with open(os.path.join(rundir, "epg_status.json"), encoding="utf-8") as f:
            res["epg_feeds"] = json.load(f)
    except (OSError, ValueError):
        res["epg_feeds"] = {}
    groups = {ch.get("http_mcast"): c for c, ch in raw.get("channels", {}).items() if ch.get("http_mcast")}
    groups.update({m.get("mcast"): n for n, m in raw.get("multiplexes", {}).items() if m.get("mcast")})
    http = None
    if raw.get("http", {}).get("enabled", True):
        try:
            import viewers
            http = viewers.http_viewers(groups, "lulzycast-udphttp.service")
        except Exception:   # never let the counts break the status page
            pass
    srt = {}
    try:
        with open(os.path.join(rundir, "srt_clients.json"), encoding="utf-8") as f:
            for cl in json.load(f).get("clients", []):
                srt[cl.get("channel")] = srt.get(cl.get("channel"), 0) + 1
    except (OSError, ValueError, AttributeError):
        pass
    res["viewers"] = {k: {"http": None if http is None else http.get(k, 0), "srt": srt.get(k, 0)}
                      for k in chans + muxes}
    for c in chans:
        src = None
        try:
            with open(os.path.join(rundir, f"{c}_source"), encoding="utf-8") as f:
                src = int(f.read().strip() or 0)
        except (OSError, ValueError):
            pass
        res["channels"][c] = {
            "state": states.get(f"lulzycast-ts@{c}.service", "unknown"),
            "monitor": mon.get("channels", {}).get(c),
            "source_index": src,
            "on_fault_screen": os.path.exists(os.path.join(rundir, f"{c}_on_filler")),
        }
    return res


def telegram(method, token, data=None):
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=urllib.parse.urlencode(data).encode() if data else None)
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def probe_url(url):
    """ffprobe a source the way the playout opens it (run_channel.sh src_kind)."""
    url = url.strip()
    if not VALID_SOURCE(url):
        return {"ok": False, "error": "not a source the playout can open: srt/rtsp/rtmp/udp/rtp/http(s) URL, "
                                      "YouTube/Twitch/... page, streamlink:<url>, or a file path on this server"}
    if url.startswith("/") or url.startswith("file:"):
        url = url.removeprefix("file:")
        if not os.path.isfile(url):
            return {"ok": False, "error": "no such file on this server"}
    kind = None
    if re.match(r"^(ytdlp:|streamlink:|https?://)", url):
        try:
            code, out = run(["bash", "-c", f'source <(sed -n "/^COOKIES_FILE=/,/^probe_src() {{/p" "{BIN}/run_channel.sh" | head -n -1); '
                             'k="$(src_kind "$1")"; echo "$k"; [[ $k == ytdlp || $k == streamlink ]] && probe_target "$1"', "-", url],
                            timeout=90)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "no answer within 90 s"}
        lines = out.strip().splitlines()
        kind = lines[0] if lines else None
        if kind in ("ytdlp", "streamlink"):
            if len(lines) < 2 or not lines[1].startswith("http"):
                hint = " (YouTube often asks servers to sign in: put a cookies.txt in /etc/lulzycast)" if kind == "ytdlp" else ""
                return {"ok": False, "error": f"{'yt-dlp' if kind == 'ytdlp' else 'streamlink'} found no live stream{hint}"}
            url = lines[1]
    a = []
    if url.startswith(("rtsp://", "rtsps://")):
        a = ["-rtsp_transport", "tcp", "-timeout", "6000000"]
    elif "://" in url:
        a = ["-rw_timeout", "6000000"]
    try:
        # JSON from stdout only: decoder warnings on stderr (e.g. MPEG-2 sources:
        # "Invalid frame dimensions 0x0") must not end up inside the JSON
        r = subprocess.run(["ffprobe", "-v", "error", *a, "-show_entries",
                            "stream=index,id,codec_type,codec_name,profile,width,height,r_frame_rate,field_order,sample_rate,channels:format=bit_rate",
                            "-of", "json", url], capture_output=True, text=True, timeout=15)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "no answer within 15 s"}
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        return {"ok": False, "error": err.splitlines()[-1] if err else "no stream"}
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return {"ok": False, "error": "unreadable answer from ffprobe"}
    parts = []
    for s in d.get("streams", []):
        if s.get("codec_type") == "video":
            pid = f" (PID {s['id']})" if s.get("id") else ""
            parts.append(f"video {s.get('codec_name')} {s.get('profile', '')} {s.get('width')}x{s.get('height')} {scan_label(s)}{pid}".replace("  ", " "))
        elif s.get("codec_type") == "audio":
            pid = f" (PID {s['id']})" if s.get("id") else ""
            parts.append(f"audio {s.get('codec_name')} {s.get('sample_rate')} Hz {s.get('channels')} ch{pid}")
    if not parts:
        return {"ok": False, "error": "connected, but no audio/video streams"}
    return {"ok": True, "summary": ", ".join(parts)}


def remake_fault_screens(raw):
    chans = [c for c, v in raw.get("channels", {}).items() if v.get("enabled", True)]
    script = " ; ".join(f"{os.path.join(BIN, 'run_channel.sh')} {c} make-filler" for c in chans)
    subprocess.Popen(["setsid", "-f", "nice", "-n", "15", "bash", "-c", script],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)


# ------------------------------------------------------------------ HTTP

# ------------------------------------------------------------------ source formats
# Per channel: what its source sends (e.g. "720x576 25i MPEG-2"). Probed one
# channel at a time in a background thread and cached, so the page never waits
# for 12 ffprobes and the server is never hit by all of them at once.
FORMAT_TTL = 300
FORMATS = {}                 # channel -> {"label", "t"}
FORMATS_LOCK = threading.Lock()
FORMATS_BUSY = threading.Event()
CODEC_NAMES = {"mpeg2video": "MPEG-2", "h264": "H.264", "hevc": "HEVC", "mpeg4": "MPEG-4", "av1": "AV1"}


def scan_label(s):
    """ffprobe video stream -> '25i' / '50p' (frame rate + interlaced/progressive)."""
    try:
        n, d = s.get("r_frame_rate", "0/1").split("/")
        fps = round(int(n) / max(1, int(d)), 2)
    except ValueError:
        return ""
    fo = s.get("field_order", "")
    kind = "i" if fo in ("tt", "bb", "tb", "bt") else "p" if fo == "progressive" else ""
    return f"{fps:g}{kind}"


def source_format(url):
    url = url.strip()
    if not url or url.startswith(("ytdlp:", "streamlink:")) or re.match(r"^https?://(www\.|m\.)?(youtube|youtu\.be|twitch)", url):
        return ""
    url = url.removeprefix("file:")
    a = ["-rtsp_transport", "tcp", "-timeout", "6000000"] if url.startswith(("rtsp://", "rtsps://")) else \
        ["-rw_timeout", "6000000"] if "://" in url else []
    try:
        r = subprocess.run(["nice", "-n", "10", "ffprobe", "-v", "error", *a, "-probesize", "4000000", "-analyzeduration", "3000000",
                            "-select_streams", "v:0", "-show_entries", "stream=codec_name,width,height,r_frame_rate,field_order",
                            "-of", "json", url], capture_output=True, text=True, timeout=20)
        s = (json.loads(r.stdout).get("streams") or [{}])[0]
    except (subprocess.TimeoutExpired, ValueError, IndexError):
        return ""
    if not s.get("width"):
        return ""
    return f"{s['width']}x{s['height']} {scan_label(s)} {CODEC_NAMES.get(s.get('codec_name'), s.get('codec_name', ''))}".replace("  ", " ").strip()


def refresh_formats():
    try:
        chans = load_raw().get("channels", {})
        for ch, c in chans.items():
            if c.get("enabled", True) is False:
                continue
            # a one-connection source line is never opened beside the playout
            label = "not checked (source allows one connection)" if c.get("source_one_connection") \
                else source_format(c.get("source") or c.get("rtsp_source", ""))
            with FORMATS_LOCK:
                FORMATS[ch] = {"label": label, "t": time.time()}
    finally:
        FORMATS_BUSY.clear()


def formats_snapshot():
    """Cached labels; starts a background refresh when any is missing or stale."""
    chans = [ch for ch, c in load_raw().get("channels", {}).items() if c.get("enabled", True) is not False]
    now = time.time()
    with FORMATS_LOCK:
        stale = any(ch not in FORMATS or now - FORMATS[ch]["t"] > FORMAT_TTL for ch in chans)
        out = {ch: FORMATS[ch]["label"] for ch in chans if ch in FORMATS}
    if stale and not FORMATS_BUSY.is_set():
        FORMATS_BUSY.set()
        threading.Thread(target=refresh_formats, daemon=True).start()
    return {"formats": out, "refreshing": FORMATS_BUSY.is_set()}


# ------------------------------------------------------------------ geoblocking
# Viewer access for the nginx site: allowed countries + whitelisted IPs/ranges,
# kept in ACCESS_FILE and rendered into ACCESS_NGINX (http context, included by
# the site), which sets $viewer_route = yes|no. The site's player route and the
# /ts/ snippet refuse viewers whose $viewer_route is not "yes". A whitelisted IP
# is let in whatever its country. Notes stay in the JSON (never written to nginx).
ACCESS_FILE = os.environ.get("LULZYCAST_ACCESS", os.path.join(ETC, "access.json"))
ACCESS_NGINX = os.environ.get("LULZYCAST_ACCESS_NGINX", "/etc/nginx/lulzycast-access.conf")
ACCESS_LOCK = threading.Lock()


def access_load():
    try:
        with open(ACCESS_FILE, encoding="utf-8") as f:
            a = json.load(f)
    except (OSError, ValueError):
        a = {}
    return {"countries": list(a.get("countries", [])), "ips": list(a.get("ips", []))}


def access_clean(body):
    """Validate a posted {countries, ips} -> cleaned dict (ValueError on bad input)."""
    countries = []
    for c in body.get("countries", []):
        c = str(c).strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", c):
            raise ValueError(f"'{c}' is not a two-letter country code")
        if c not in countries:
            countries.append(c)
    ips, seen = [], set()
    for e in body.get("ips", []):
        raw = str(e.get("ip", "")).strip()
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError:
            raise ValueError(f"'{raw}' is not an IP address or range (e.g. 203.0.113.7 or 203.0.113.0/24)")
        if net.prefixlen == 0:
            raise ValueError(f"'{raw}' would whitelist every address")
        key = str(net)
        if key in seen:
            continue
        seen.add(key)
        note = re.sub(r"[\x00-\x1f]", " ", str(e.get("note", ""))).strip()[:80]
        ips.append({"ip": key if net.num_addresses > 1 else str(net.network_address), "note": note})
    return {"countries": sorted(countries), "ips": ips}


def access_render(a):
    lines = ["# Generated by lulzycast-web from " + ACCESS_FILE + ": edit there or in the",
             "# settings page (Access tab); changes made here are overwritten.",
             "geo $lulzycast_ip_allowed {", "    default 0;"]
    lines += [f"    {ipaddress.ip_network(e['ip'], strict=False)} 1;" for e in a["ips"]]
    lines += ["}", "", "map $allowed_country $lulzycast_country_allowed {", "    default 0;"]
    lines += [f"    {c} 1;" for c in a["countries"]]
    lines += ["}", "", "# yes = may watch (whitelisted IP or allowed country)",
              'map "$lulzycast_ip_allowed$lulzycast_country_allowed" $viewer_route {',
              '    "00" no;', "    default yes;", "}", ""]
    return "\n".join(lines)


def access_apply(a):
    """Write the nginx file, nginx -t, reload; restore the old file on failure."""
    with ACCESS_LOCK:
        try:
            with open(ACCESS_NGINX, encoding="utf-8") as f:
                old = f.read()
        except OSError:
            old = None
        tmp = ACCESS_NGINX + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(access_render(a))
        os.replace(tmp, ACCESS_NGINX)
        code, out = run(["nginx", "-t"], timeout=30)
        if code != 0:
            if old is not None:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(old)
                os.replace(tmp, ACCESS_NGINX)
            raise ValueError("nginx rejected the change, nothing applied: " + out[-400:])
        code, out = run(["systemctl", "reload", "nginx"], timeout=30)
        if code != 0:
            raise ValueError("nginx reload failed: " + out[-400:])
        tmp = ACCESS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(a, f, indent=2)
            f.write("\n")
        os.replace(tmp, ACCESS_FILE)
        log(f"access: {len(a['countries'])} countries, {len(a['ips'])} whitelisted IPs applied to nginx")


class Handler(BaseHTTPRequestHandler):
    server_version = "lulzycast-web"
    sys_version = ""

    def log_message(self, fmt, *args):
        if getattr(self, "path", "").startswith("/api/subtitles") and len(args) > 1 and str(args[1]) == "200":
            return   # the OBS script sends every 30 s: log only failures
        if self.command != "GET":
            log(f"{self.client_address[0]} {fmt % args}")

    # -- plumbing
    def allowed(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0])
            if ip.version == 6 and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            return any(ip in ipaddress.ip_network(n, strict=False) for n in self.server.allow)
        except ValueError:
            return False

    def send(self, code, body, ctype="application/json", extra=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode() if ctype == "application/json" else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith(("text", "application/j")) else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def session(self):
        cookie = self.headers.get("Cookie", "")
        m = re.search(r"(?:^|;\s*)vsess=([A-Za-z0-9_-]+)", cookie)
        if not m:
            return None
        s = SESSIONS.get(m.group(1))
        if not s or s["expires"] < time.time():
            SESSIONS.pop(m.group(1), None)
            return None
        return m.group(1), s

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_JSON:
            raise ValueError("request too large")
        return json.loads(self.rfile.read(n) or b"{}")

    # -- routes
    def do_GET(self):
        if not self.allowed():
            return self.send(403, "forbidden", "text/plain")
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self.static("index.html", "text/html")
        if path in ("/app.js", "/app.css"):
            return self.static(path[1:], "text/javascript" if path.endswith(".js") else "text/css")
        if path == "/api/session":
            s = self.session()
            return self.send(200, {"authed": bool(s), "csrf": s[1]["csrf"] if s else None,
                                   "password_set": bool(read_kv(WEB_CONF).get("WEB_PASSWORD_HASH")),
                                   "host": os.uname().nodename})
        s = self.session()
        if not s:
            return self.send(401, {"error": "login required"})
        try:
            return self.api_get(path, urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query))
        except Exception as e:
            return self.send(500, {"error": str(e)})

    def do_POST(self):
        if not self.allowed():
            return self.send(403, "forbidden", "text/plain")
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/login":
            return self.login()
        if path == "/api/subtitles":   # from the OBS script: the channel's subtitle key, no session
            return self.subtitles()
        s = self.session()
        if not s:
            return self.send(401, {"error": "login required"})
        if not hmac.compare_digest(self.headers.get("X-CSRF", ""), s[1]["csrf"]):
            return self.send(403, {"error": "bad CSRF token, reload the page"})
        if path == "/api/logout":
            SESSIONS.pop(s[0], None)
            return self.send(200, {"ok": True}, extra={"Set-Cookie": "vsess=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"})
        if path == "/api/fault-screen":
            return self.upload_fault_screen()
        try:
            return self.api_post(path, self.body_json())
        except subprocess.TimeoutExpired:
            return self.send(504, {"error": "timed out"})
        except Exception as e:
            return self.send(400, {"error": str(e)})

    def subtitles(self):
        """POST /api/subtitles?channel=<id>&pos=<ms>[&file=<name>][&lang=<xx>][&stop=1],
        header X-Subtitle-Key, body = the .srt playing. Writes <runtime>/<id>_subtitles.json
        for the channel's teletext.py: media position 0 was at now - pos. &lang=de: a
        translation of the same file (<id>_subtitles.de.json, timed like the original).
        Channels with "subtitles_from": <id> get a copy (with their own subtitle_delay)."""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        ch = (q.get("channel") or [""])[0]
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_SRT:
                return self.send(413, {"error": "subtitle file too large"})
            body = self.rfile.read(n) if n > 0 else b""
            raw = load_raw()
            c = raw.get("channels", {}).get(ch)
            key = str((c or {}).get("subtitle_key", ""))
            if not c or not c.get("subtitles") or not key or \
                    not hmac.compare_digest(self.headers.get("X-Subtitle-Key", "").encode(), key.encode()):
                time.sleep(1)   # no fast guessing
                return self.send(403, {"error": "unknown channel, subtitles off, or wrong key"})
            delay = float(c.get("subtitle_delay", SUBTITLE_DELAY))
            rt = raw.get("runtime_dir", "/run/lulzycast-ts")
            path = os.path.join(rt, f"{ch}_subtitles.json")
            name = (q.get("file") or [""])[0][:200]
            lang = (q.get("lang") or [""])[0]
            if lang:
                if lang not in c.get("subtitle_languages", []):
                    return self.send(400, {"error": f"{lang} isn't one of this channel's subtitle languages"})
                return self.translation(raw, ch, c, rt, name, lang, body, q)
            if (q.get("stop") or [""])[0] in ("1", "true"):
                cues, t0 = [], 0.0
            else:
                pos = float((q.get("pos") or ["0"])[0]) / 1000.0
                if not 0 <= pos < 7 * 86400:
                    return self.send(400, {"error": "pos is the media position in milliseconds"})
                cues = parse_srt(body)
                t0 = time.time() - pos
                try:   # same file, same start within 0.5 s: keep the first estimate (no jitter)
                    with open(path, encoding="utf-8") as f:
                        old = json.load(f)
                    if old.get("file") == name and old.get("cues") == cues and abs(old.get("t0", 0) - t0) < 0.5:
                        t0 = old["t0"]
                except (OSError, ValueError, AttributeError):
                    pass
            stop = not cues and (q.get("stop") or [""])[0] in ("1", "true")
            write_schedule(path, name, t0, delay, cues)
            web_subtitles(ch, c, name, t0, cues, stop)
            if stop:   # the translations stop too
                for l in c.get("subtitle_languages", []):
                    write_schedule(os.path.join(rt, f"{ch}_subtitles.{l}.json"), "", 0.0, delay, [])
            # channels with "subtitles_from": this one get the same lines, with their own delay
            copies = []
            for k, o in raw.get("channels", {}).items():
                if k != ch and o.get("subtitles") and o.get("subtitles_from") == ch:
                    write_schedule(os.path.join(rt, f"{k}_subtitles.json"), name, t0,
                                   float(o.get("subtitle_delay", delay)), cues)
                    web_subtitles(k, o, name, t0, cues, stop)
                    if stop:
                        for l in o.get("subtitle_languages", []):
                            write_schedule(os.path.join(rt, f"{k}_subtitles.{l}.json"), "", 0.0, delay, [])
                    copies.append(k)
            out = {"ok": True, "lines": len(cues), "delay": delay}
            if c.get("subtitle_languages"):   # the OBS script sends these translations too
                out["languages"] = c["subtitle_languages"]
            if copies:
                out["also"] = copies
            return self.send(200, out)
        except (ValueError, OSError) as e:
            return self.send(400, {"error": str(e)})

    def translation(self, raw, ch, c, rt, name, lang, body, q):
        """A translated .srt of the file the original is playing: same timing (t0, delay)
        as the original's schedule, so the languages change line together."""
        if (q.get("stop") or [""])[0] in ("1", "true"):
            return self.send(400, {"error": "stop is sent without lang (it stops every language)"})
        cues = parse_srt(body)
        try:
            with open(os.path.join(rt, f"{ch}_subtitles.json"), encoding="utf-8") as f:
                main = json.load(f)
        except (OSError, ValueError):
            main = {}
        if main.get("file") != name or not main.get("cues"):
            return self.send(409, {"error": "send the original first: it isn't playing this file"})
        t0 = float(main.get("t0", 0))
        write_schedule(os.path.join(rt, f"{ch}_subtitles.{lang}.json"), name, t0, float(main.get("delay", 0)), cues)
        web_translation(ch, c, name, lang, cues)
        for k, o in raw.get("channels", {}).items():
            if k != ch and o.get("subtitles") and o.get("subtitles_from") == ch and lang in o.get("subtitle_languages", []):
                d = float(o.get("subtitle_delay", main.get("delay", 0)))
                write_schedule(os.path.join(rt, f"{k}_subtitles.{lang}.json"), name, t0, d, cues)
                web_translation(k, o, name, lang, cues)
        return self.send(200, {"ok": True, "lang": lang, "lines": len(cues)})

    def static(self, name, ctype):
        try:
            with open(os.path.join(STATIC, name), "rb") as f:
                return self.send(200, f.read(), ctype)
        except OSError:
            return self.send(404, "not found", "text/plain")

    def login(self):
        ip = self.client_address[0]
        f = FAILS.get(ip, [0, 0])
        if f[1] > time.time():
            return self.send(429, {"error": f"too many attempts, wait {int(f[1] - time.time())} s"})
        stored = read_kv(WEB_CONF).get("WEB_PASSWORD_HASH")
        if not stored:
            return self.send(403, {"error": "no web password set yet: run `lulzycastctl web-password` on the server"})
        try:
            pw = self.body_json().get("password", "")
        except Exception:
            pw = ""
        if not check_password(pw, stored):
            f[0] += 1
            if f[0] >= 5:
                f = [0, time.time() + 60]
            FAILS[ip] = f
            log(f"{ip} failed login")
            time.sleep(1)
            return self.send(403, {"error": "wrong password"})
        FAILS.pop(ip, None)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        now = time.time()
        for t in [t for t, v in SESSIONS.items() if v["expires"] < now]:
            del SESSIONS[t]
        SESSIONS[token] = {"csrf": csrf, "expires": now + SESSION_HOURS * 3600}
        log(f"{ip} logged in")
        return self.send(200, {"ok": True, "csrf": csrf}, extra={
            "Set-Cookie": f"vsess={token}; Max-Age={SESSION_HOURS * 3600}; Path=/; HttpOnly; SameSite=Strict"})

    def api_get(self, path, q):
        if path == "/api/state":
            raw = load_raw()
            code, plan = run([CTL, "plan"])
            return self.send(200, {"config": raw, "status": status(raw), "rev": config_rev(),
                                   "pending": json.loads(plan) if code == 0 else None})
        if path == "/api/status":
            return self.send(200, status(load_raw()))
        if path == "/api/formats":
            return self.send(200, formats_snapshot())
        if path == "/api/access":
            # behind the nginx proxy the visitor's address/country come as headers
            # (trusted only from loopback, i.e. from that proxy)
            you = {"ip": self.client_address[0], "country": ""}
            if ipaddress.ip_address(self.client_address[0]).is_loopback:
                you = {"ip": self.headers.get("X-Real-IP", you["ip"]), "country": self.headers.get("X-Country", "")}
            return self.send(200, {**access_load(), "you": you, "active": os.path.exists(ACCESS_NGINX)})
        if path == "/api/history":
            items = []
            if os.path.isdir(HISTORY_DIR):
                for n in sorted(os.listdir(HISTORY_DIR), reverse=True):
                    items.append({"id": n[:-5], "size": os.path.getsize(os.path.join(HISTORY_DIR, n))})
            return self.send(200, {"items": items})
        if path == "/api/history/get":
            hid = q.get("id", [""])[0]
            if not re.match(r"^\d{8}-\d{6}$", hid):
                return self.send(400, {"error": "bad id"})
            with open(os.path.join(HISTORY_DIR, hid + ".json"), encoding="utf-8") as f:
                return self.send(200, {"config": json.load(f)})
        if path == "/api/logs":
            ch = q.get("channel", [""])[0]
            unit = f"lulzycast-ts@{ch}.service" if ch in load_raw().get("channels", {}) else (
                ch + ".service" if ch in ("lulzycast-monitor", "lulzycast-web", "lulzycast-udphttp", "lulzycast-srt-shared", "lulzycast-epg") else None)
            if not unit:
                return self.send(400, {"error": "unknown channel"})
            _, out = run(["journalctl", "-u", unit, "-n", "300", "--no-pager", "-o", "short-iso"], timeout=15)
            lines = [l for l in out.splitlines() if "SRT.qr" not in l and "SRT:RcvQ" not in l][-120:]
            return self.send(200, {"lines": lines})
        if path == "/api/alerts":
            kv = read_kv(ALERTS_FILE)
            tok = kv.get("TELEGRAM_TOKEN", "")
            return self.send(200, {"token_set": bool(tok), "token_hint": tok[-4:] if tok else "",
                                   "chat_id": kv.get("TELEGRAM_CHAT_ID", "")})
        if path == "/api/fault-screen":
            raw = load_raw()
            fs = raw.get("fault_screen", "")
            info = {"path": fs, "exists": bool(fs) and os.path.isfile(fs)}
            if info["exists"]:
                st = os.stat(fs)
                info.update(size=st.st_size, mtime=int(st.st_mtime))
            fdir = "/var/lib/lulzycast/filler"
            ready = {}
            for c in raw.get("channels", {}):
                files = [n for n in (os.listdir(fdir) if os.path.isdir(fdir) else [])
                         if re.match(rf"^{re.escape(c)}_[0-9a-f]{{12}}\.ts$", n)]
                ready[c] = max((int(os.path.getmtime(os.path.join(fdir, n))) for n in files), default=None)
            info["screens"] = ready
            return self.send(200, info)
        return self.send(404, {"error": "unknown"})

    def api_post(self, path, body):
        if path == "/api/check":
            return self.send(200, check_draft(body["config"]))
        if path == "/api/save":
            draft = body["config"]
            with LOCK:
                # the page sends the revision it loaded: refuse to overwrite a file that was
                # changed since (another browser, lulzycastctl, an upgrade...) instead of
                # silently dropping those changes
                if body.get("rev") and body["rev"] != config_rev():
                    return self.send(200, {"ok": False, "conflict": True, "error":
                        "channels.json was changed on the server after this page loaded it, so "
                        "your edits were not saved (saving would have undone those changes). "
                        "Reload the page and make your edits again."})
                res = check_draft(draft)
                if not res["ok"]:
                    return self.send(200, res)
                save_config(draft)
                log(f"{self.client_address[0]} saved channels.json")
                res["saved"] = True
                if body.get("apply"):
                    code, out = run([CTL, "apply"], timeout=600)
                    res.update(applied=code == 0, apply_output=out)
                    log(f"{self.client_address[0]} applied (exit {code})")
            return self.send(200, res)
        if path == "/api/apply":
            with LOCK:
                code, out = run([CTL, "apply"], timeout=600)
            return self.send(200, {"applied": code == 0, "apply_output": out})
        if path == "/api/add-channel":
            draft, key = body["config"], body.get("key", "")
            if not KEY_RE.match(key):
                return self.send(200, {"ok": False, "error": "id: lowercase letters, digits, - and _ only (e.g. jazz)"})
            cmd = ["add", key, "--name", body.get("name") or key]
            if body.get("source"):
                cmd += ["--source", body["source"]]
            if body.get("muxrate"):
                cmd += ["--muxrate", str(int(body["muxrate"]))]

            def go(p):
                code, out = run([CTL, "--config", p, *cmd])
                if code != 0:
                    return {"ok": False, "error": out.replace("lulzycastctl: ", "")}
                with open(p, encoding="utf-8") as f:
                    return {"ok": True, "config": json.load(f)}
            return self.send(200, with_draft(draft, go))
        if path == "/api/add-mux":
            draft, key = body["config"], body.get("key", "")
            if not re.match(r"^[a-z0-9_]{1,32}$", key):
                return self.send(200, {"ok": False, "error": "id: lowercase letters, digits and _ only (e.g. lulzycast_hd)"})
            chans = [c for c in body.get("channels", []) if isinstance(c, str) and KEY_RE.match(c)]
            if not chans:
                return self.send(200, {"ok": False, "error": "tick at least one channel"})
            cmd = ["add-mux", key, "--name", str(body.get("name") or key)[:64], "--channels", ",".join(chans),
                   "--variant", "aac" if body.get("variant") == "aac" else "mp2"]
            if body.get("always_on"):
                cmd.append("--always-on")

            def go(p):
                code, out = run([CTL, "--config", p, *cmd])
                if code != 0:
                    return {"ok": False, "error": out.strip().splitlines()[-1].replace("lulzycastctl: ", "")}
                with open(p, encoding="utf-8") as f:
                    return {"ok": True, "config": json.load(f),
                            "note": next((l for l in out.splitlines() if l.startswith("moved to TS ID")), "")}
            return self.send(200, with_draft(draft, go))
        if path == "/api/probe":
            return self.send(200, probe_url(body.get("url", "").strip()))
        if path == "/api/restart":
            ch = body.get("channel", "")
            if ch not in load_raw().get("channels", {}):
                return self.send(400, {"error": "unknown channel"})
            code, out = run(["systemctl", "restart", f"lulzycast-ts@{ch}.service"], timeout=60)
            log(f"{self.client_address[0]} restarted {ch}")
            return self.send(200, {"ok": code == 0, "output": out})
        if path == "/api/alerts":
            kv = read_kv(ALERTS_FILE)
            tok = body.get("token", "").strip()
            if tok:
                if not re.match(r"^\d+:[A-Za-z0-9_-]{30,}$", tok):
                    return self.send(200, {"ok": False, "error": "that does not look like a bot token (123456:ABC...)"})
                kv["TELEGRAM_TOKEN"] = tok
            chat = str(body.get("chat_id", "")).strip()
            if chat and not re.match(r"^-?\d+$", chat):
                return self.send(200, {"ok": False, "error": "chat id is a number"})
            kv["TELEGRAM_CHAT_ID"] = chat
            write_private(ALERTS_FILE, "# lulzycast-monitor alerts (edited by lulzycast-web)\n" +
                          "".join(f"{k}={v}\n" for k, v in kv.items()))
            return self.send(200, {"ok": True})
        if path == "/api/access":
            a = access_clean(body)
            access_apply(a)
            return self.send(200, {"ok": True, **a})
        if path == "/api/alerts/find-chat":
            tok = read_kv(ALERTS_FILE).get("TELEGRAM_TOKEN")
            if not tok:
                return self.send(200, {"ok": False, "error": "save the bot token first"})
            d = telegram("getUpdates", tok)
            chats = {}
            for u in d.get("result", []):
                m = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
                c = m.get("chat")
                if c:
                    chats[c["id"]] = c.get("title") or " ".join(filter(None, [c.get("first_name"), c.get("last_name")])) or c.get("username", "")
            return self.send(200, {"ok": True, "chats": [{"id": k, "name": v} for k, v in chats.items()]})
        if path == "/api/alerts/test":
            kv = read_kv(ALERTS_FILE)
            if not kv.get("TELEGRAM_TOKEN") or not kv.get("TELEGRAM_CHAT_ID"):
                return self.send(200, {"ok": False, "error": "token and chat id needed"})
            d = telegram("sendMessage", kv["TELEGRAM_TOKEN"],
                         {"chat_id": kv["TELEGRAM_CHAT_ID"], "text": f"Test from {os.uname().nodename}: alerts work."})
            return self.send(200, {"ok": bool(d.get("ok")), "error": d.get("description")})
        return self.send(404, {"error": "unknown"})

    def upload_fault_screen(self):
        name = os.path.basename(urllib.parse.unquote(self.headers.get("X-Filename", "")))
        ext = os.path.splitext(name)[1].lower()
        if ext not in (".mp4", ".mov", ".mkv", ".ts", ".png", ".jpg", ".jpeg"):
            return self.send(400, {"error": "use a video (mp4/mov/mkv/ts) or an image (png/jpg)"})
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= MAX_UPLOAD:
            return self.send(400, {"error": f"file must be under {MAX_UPLOAD >> 20} MB"})
        tmp = os.path.join(ETC, f".fault-upload{ext}")
        with open(tmp, "wb") as f:
            left = n
            while left:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        code, out = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                         "stream=width,height", "-of", "csv=p=0", tmp], timeout=30)
        if code != 0 or not out.strip():
            os.remove(tmp)
            return self.send(400, {"error": "not a readable video or image"})
        dest = os.path.join(ETC, "fault" + ext)
        with LOCK:
            os.replace(tmp, dest)
            os.chmod(dest, 0o644)
            for other in (".mp4", ".mov", ".mkv", ".ts", ".png", ".jpg", ".jpeg"):
                p = os.path.join(ETC, "fault" + other)
                if other != ext and os.path.exists(p):
                    os.remove(p)
            raw = load_raw()
            if raw.get("fault_screen") != dest:
                raw["fault_screen"] = dest      # global key: restarts nothing
                save_config(raw)
            remake_fault_screens(raw)
        log(f"{self.client_address[0]} uploaded fault screen {name} ({n} bytes, {out.strip()})")
        return self.send(200, {"ok": True, "path": dest, "size": n, "resolution": out.strip().replace(",", "x")})


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--set-password":
        return set_password_cli()
    w = web_settings()
    if not w["enabled"]:
        log("web.enabled is false: not starting")
        time.sleep(3600 * 24 * 365)
    srv = ThreadingHTTPServer((w["bind"], w["port"]), Handler)
    srv.allow = w["allow"]
    srv.daemon_threads = True
    log(f"lulzycast-web on http://{w['bind']}:{w['port']}/ (clients allowed from: {', '.join(w['allow'])})"
        + ("" if read_kv(WEB_CONF).get("WEB_PASSWORD_HASH") else " - NO PASSWORD SET: run `lulzycastctl web-password`"))
    srv.serve_forever()


if __name__ == "__main__":
    main()
