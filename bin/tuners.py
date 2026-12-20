#!/usr/bin/env python3
"""Tuners: take whole multiplexes from SAT>IP boxes and HDHomeRuns (or any raw MPEG-TS
URL), split out the channels you tick, and push each one to MediaMTX (or any SRT
listener) as its own stream. One tuner session per multiplex, however many channels.

  tuners.py run                      the service (systemd: lulzycast-tuners)
  tuners.py scan <tuner id>          list the channels on a tuner's multiplex
  tuners.py scan --spec '<json>'     same for a tuner that isn't saved yet
  tuners.py check [--config FILE]    validate tuners.json

Config: /etc/lulzycast/tuners.json

  {"output": "srt://127.0.0.1:8890?streamid=publish:{name}",
   "tuners": {
     "astra": {"type": "satip", "host": "192.168.1.50",
               "tuning": {"src": 1, "freq": 11494, "pol": "h", "msys": "dvbs2", "sr": 22000},
               "services": {"28006": {"name": "one_hd", "enabled": true}}},
     "mux1":  {"type": "hdhomerun", "host": "192.168.1.60", "channel": "474000000",
               "services": {...}},
     "other": {"type": "url", "url": "http://...", "services": {...}}}}

Each tuner reads its multiplex once and sends it to a loopback multicast group
(239.27.8.x). Each ticked channel is cut out of it (tsp -P zap) and pushed to
"output", with {name} replaced by the channel's name. Changes to the file are picked
up within a few seconds: only the tuners and channels that changed restart.
"""
import argparse, json, os, re, shlex, signal, subprocess, sys, tempfile, time, urllib.parse

CHANNELS = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")
CONFIG = os.environ.get("LULZYCAST_TUNERS", os.path.join(os.path.dirname(CHANNELS), "tuners.json"))
GROUP_BASE = "239.27.8."
DEFAULT_OUTPUT = "srt://127.0.0.1:8890?streamid=publish:{name}"
TYPES = ("satip", "hdhomerun", "url")
LIVE = ["--realtime", "--initial-input-packets", "100"]   # live input: start at once, no big initial load
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class ConfigError(Exception):
    pass


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ------------------------------------------------------------------ config

def load(path=CONFIG):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"output": DEFAULT_OUTPUT, "tuners": {}}


def runtime_dir():
    try:
        with open(CHANNELS, encoding="utf-8") as f:
            return json.load(f).get("runtime_dir", "/run/lulzycast-ts")
    except (OSError, ValueError):
        return "/run/lulzycast-ts"


def groups(cfg):
    """tuner id -> its loopback multicast group. Set ones are kept; the rest get the
    lowest free number, in id order (so adding a tuner never moves another one)."""
    tuners = cfg.get("tuners", {})
    out = {k: t["mcast"] for k, t in tuners.items() if t.get("mcast")}
    used = set(out.values())
    n = 1
    for k in sorted(tuners):
        if k in out:
            continue
        while f"{GROUP_BASE}{n}:5000" in used:
            n += 1
        out[k] = f"{GROUP_BASE}{n}:5000"
        used.add(out[k])
    return out


def check(cfg):
    """Raise ConfigError for anything that can't work; return cfg with groups filled in."""
    if not isinstance(cfg, dict):
        raise ConfigError("tuners.json must be an object")
    out = cfg.get("output", DEFAULT_OUTPUT)
    if "{name}" not in out:
        raise ConfigError("output must contain {name}, e.g. " + DEFAULT_OUTPUT)
    if not out.startswith(("srt://", "udp://")):
        raise ConfigError("output must be an srt:// or udp:// address")
    tuners = cfg.get("tuners", {})
    if not isinstance(tuners, dict):
        raise ConfigError("tuners must be an object of id -> tuner")
    names = {}
    for tid, t in tuners.items():
        if not ID_RE.match(tid):
            raise ConfigError(f"tuner id '{tid}': lowercase letters, digits, - and _ only")
        ty = t.get("type")
        if ty not in TYPES:
            raise ConfigError(f"{tid}: type must be one of {', '.join(TYPES)}")
        if ty in ("satip", "hdhomerun") and not t.get("host"):
            raise ConfigError(f"{tid}: host (the box's IP address) is missing")
        if ty == "satip" and not (t.get("tuning") or {}).get("freq"):
            raise ConfigError(f"{tid}: tuning.freq is missing")
        if ty == "hdhomerun" and not str(t.get("channel", "")).strip():
            raise ConfigError(f"{tid}: channel is missing (e.g. 474000000, the frequency in Hz)")
        if ty == "url" and not str(t.get("url", "")).startswith(("http://", "https://", "satip://", "rtsp://")):
            raise ConfigError(f"{tid}: url must start with http://, https://, satip:// or rtsp://")
        if t.get("mcast") and not re.fullmatch(r"239\.27\.8\.\d{1,3}:5000", t["mcast"]):
            raise ConfigError(f"{tid}: mcast must be 239.27.8.N:5000")
        for sid, s in (t.get("services") or {}).items():
            if not sid.isdigit() or not 1 <= int(sid) <= 65535:
                raise ConfigError(f"{tid}: service id '{sid}' must be a number 1-65535")
            name = s.get("name", "")
            if not NAME_RE.match(name):
                raise ConfigError(f"{tid}/{sid}: name '{name}' must be lowercase letters, digits, - and _")
            if s.get("enabled", True):
                if name in names:
                    raise ConfigError(f"{tid}/{sid}: name '{name}' is already used by {names[name]}")
                names[name] = f"{tid}/{sid}"
    g = groups(cfg)
    if len(set(g.values())) != len(g):
        raise ConfigError("two tuners have the same mcast group")
    if any(int(v.split(".")[3].split(":")[0]) > 254 for v in g.values()):
        raise ConfigError("too many tuners (254 at most)")
    for tid in tuners:
        tuners[tid]["mcast"] = g[tid]
    return cfg


# ------------------------------------------------------------------ commands

def tuner_url(t):
    ty = t["type"]
    if ty == "satip":
        q = dict(t.get("tuning") or {})
        q.setdefault("pids", "all")
        port = t.get("port", 554)
        return f"satip://{t['host']}:{port}/?" + "&".join(f"{k}={v}" for k, v in q.items())
    if ty == "hdhomerun":
        ch = str(t["channel"]).strip()
        if ch.isdigit():
            ch = "ch" + ch                      # a frequency in Hz
        return f"http://{t['host']}:{t.get('port', 5004)}/{t.get('tuner', 'auto')}/{ch}"
    return t["url"]


def input_args(t):
    """tsp input plugin for a tuner: the raw multiplex, as it arrives."""
    url = tuner_url(t)
    if url.startswith(("satip://", "rtsp://")):
        if url.startswith("rtsp://"):
            url = "satip://" + url[len("rtsp://"):]
        # satip_raw: ffmpeg hands over the RTP payload (the whole TS) untouched
        ff = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
              "-rtsp_transport", t.get("transport", "udp"), "-rtsp_flags", "satip_raw",
              "-timeout", "10000000", "-i", url, "-map", "0", "-c", "copy", "-f", "data", "-"]
        return ["-I", "fork", shlex.join(ff)]
    return ["-I", "http", url, "--connection-timeout", "5000", "--receive-timeout", "10000"]


def output_args(template, name):
    u = urllib.parse.urlsplit(template.replace("{name}", name))
    if u.scheme == "udp":
        return ["-O", "ip", "--packet-burst", "7", f"{u.hostname}:{u.port}"]
    q = dict(urllib.parse.parse_qsl(u.query))
    a = ["-O", "srt", "--caller", f"{u.hostname}:{u.port or 8890}", "--transtype", "live"]
    if q.get("streamid"):
        a += ["--streamid", q["streamid"]]
    if q.get("latency"):
        a += ["--latency", q["latency"]]
    if q.get("passphrase"):
        a += ["--passphrase", q["passphrase"]]
    return a


def tuner_cmd(t):
    return ["tsp", *LIVE, "--buffer-size-mb", "8", *input_args(t),
            "-O", "ip", "--packet-burst", "7", "--local-address", "127.0.0.1", "--ttl", "1", t["mcast"]]


def mcast_in(group):
    return ["-I", "ip", "--local-address", "127.0.0.1", "--reuse-port", "--buffer-size", "4194304", group]


def service_cmd(t, sid, name, template):
    # zap: keep this service only (video, all audio, subtitles, teletext, its EIT),
    # with PAT/SDT rewritten to match
    return ["tsp", *LIVE, "--buffer-size-mb", "4", *mcast_in(t["mcast"]),
            "-P", "zap", str(sid), "--eit", *output_args(template, name)]


def wanted(cfg):
    """key -> argv of every process that should be running."""
    out = {}
    template = cfg.get("output", DEFAULT_OUTPUT)
    for tid, t in cfg.get("tuners", {}).items():
        if not t.get("enabled", True):
            continue
        svcs = {sid: s for sid, s in (t.get("services") or {}).items() if s.get("enabled", True)}
        if not svcs:
            continue                              # no channel ticked: leave the tuner free
        out[f"tuner:{tid}"] = tuner_cmd(t)
        for sid, s in svcs.items():
            out[f"svc:{tid}:{sid}"] = service_cmd(t, sid, s["name"], template)
    return out


# ------------------------------------------------------------------ service

class Proc:
    def __init__(self, key, argv):
        self.key, self.argv = key, argv
        self.p = None
        self.restarts = 0
        self.backoff = 2.0
        self.next_start = 0.0
        self.since = None

    def start(self):
        log(f"tuners: starting {self.key}")
        self.p = subprocess.Popen(self.argv, start_new_session=True, stdin=subprocess.DEVNULL)
        self.since = time.time()

    def stop(self):
        if self.p and self.p.poll() is None:
            try:
                os.killpg(self.p.pid, signal.SIGTERM)
                self.p.wait(timeout=5)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        self.p = None

    def tick(self, now):
        if self.p and self.p.poll() is None:
            if self.since and now - self.since > 60:
                self.backoff = 2.0                 # ran fine for a minute: reset the backoff
            return
        if self.p is not None:
            log(f"tuners: {self.key} stopped (exit {self.p.returncode}), restarting in {self.backoff:.0f} s")
            self.p = None
            self.restarts += 1
            self.next_start = now + self.backoff
            self.backoff = min(self.backoff * 2, 30.0)
        if now >= self.next_start:
            self.start()

    def state(self):
        running = bool(self.p and self.p.poll() is None)
        return {"running": running, "since": int(self.since) if running and self.since else None,
                "restarts": self.restarts}


def run_service():
    procs = {}
    mtime = None
    cfg = {}
    status_path = os.path.join(runtime_dir(), "tuners_status.json")
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopping.append(1))
    last_status = None
    while not stopping:
        try:
            m = os.path.getmtime(CONFIG)
        except OSError:
            m = -1
        if m != mtime:
            mtime = m
            try:
                cfg = check(load())
            except (ConfigError, ValueError) as exc:
                log(f"tuners: {CONFIG}: {exc}; keeping the previous settings")
            want = wanted(cfg)
            # tuners first, so the channels find their multiplex
            for key in sorted(set(procs) - set(want)) + [k for k in procs if k in want and procs[k].argv != want[k]]:
                log(f"tuners: stopping {key}")
                procs.pop(key).stop()
            for key in sorted(want, key=lambda k: (not k.startswith("tuner:"), k)):
                if key not in procs:
                    procs[key] = Proc(key, want[key])
        now = time.time()
        for p in procs.values():
            p.tick(now)
        st = {"updated": int(now), "tuners": {}}
        for tid, t in cfg.get("tuners", {}).items():
            tp = procs.get(f"tuner:{tid}")
            st["tuners"][tid] = {"mcast": t.get("mcast"), "url": tuner_url(t),
                                 **(tp.state() if tp else {"running": False, "since": None, "restarts": 0}),
                                 "services": {sid: (procs[f"svc:{tid}:{sid}"].state() if f"svc:{tid}:{sid}" in procs
                                                    else {"running": False, "since": None, "restarts": 0})
                                              for sid in (t.get("services") or {})}}
        s = json.dumps(st, sort_keys=True)
        if s != last_status:
            try:
                os.makedirs(os.path.dirname(status_path), exist_ok=True)
                with open(status_path + ".tmp", "w") as f:
                    f.write(s)
                os.replace(status_path + ".tmp", status_path)
                last_status = s
            except OSError:
                pass
        time.sleep(2)
    for p in procs.values():
        p.stop()


# ------------------------------------------------------------------ scan

def codec(desc):
    d = desc.lower()
    for key, name in (("hevc", "hevc"), ("avc", "h264"), ("mpeg-2 video", "mpeg2"), ("mpeg-1 video", "mpeg1"),
                      ("e-ac-3", "eac3"), ("ac-3", "ac3"), ("aac", "aac"), ("layer ii", "mp2"),
                      ("mpeg-1 audio", "mp2"), ("mpeg-2 audio", "mp2"), ("teletext", "teletext"),
                      ("subtitl", "subtitles")):
        if key in d:
            return name
    return ""


def scan(t, seconds=8, running=None):
    """Read `seconds` of the multiplex and list its channels. If the tuner is already
    running (`running` = its group), read that instead of taking another tuner."""
    with tempfile.TemporaryDirectory(prefix="lulzycast-scan-") as d:
        ts = os.path.join(d, "scan.ts")
        src = mcast_in(running) if running else input_args(t)
        cmd = ["tsp", *LIVE, *src, "-P", "until", "--seconds", str(seconds), "-O", "file", ts]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=seconds + 25)
        except subprocess.TimeoutExpired:
            raise RuntimeError("no answer from the tuner (timed out)")
        if not os.path.exists(ts) or os.path.getsize(ts) < 188 * 100:
            err = (r.stderr or "").strip().splitlines()
            raise RuntimeError("nothing received from the tuner" + (f": {err[-1]}" if err else ""))
        r = subprocess.run(["tsanalyze", "--json", ts], capture_output=True, text=True, timeout=60)
        a = json.loads(r.stdout)
    pids = {p["id"]: p for p in a.get("pids", [])}
    out = []
    for s in a.get("services", []):
        comps = [pids[p] for p in s.get("pids", []) if p in pids]
        video = [codec(p.get("description", "")) for p in comps if p.get("video")]
        audio = [codec(p.get("description", "")) + (f" ({p['language']})" if p.get("language") else "")
                 for p in comps if p.get("audio")]
        out.append({"sid": s["id"], "name": s.get("name", ""), "provider": s.get("provider", ""),
                    "type": s.get("type-name", ""), "scrambled": bool(s.get("is-scrambled")),
                    "video": video, "audio": audio,
                    "teletext": any(codec(p.get("description", "")) == "teletext" for p in comps),
                    "bitrate": s.get("bitrate", 0)})
    out.sort(key=lambda s: s["sid"])
    return {"bitrate": a.get("ts", {}).get("bitrate", 0), "services": out}


def suggest_name(name, sid):
    n = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40]
    return n or f"service_{sid}"


# ------------------------------------------------------------------ main

def main():
    ap = argparse.ArgumentParser(description="Lulzycast tuners (SAT>IP, HDHomeRun)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    s = sub.add_parser("scan")
    s.add_argument("tuner", nargs="?")
    s.add_argument("--spec", help="tuner as JSON, for one that isn't saved yet")
    s.add_argument("--seconds", type=int, default=8)
    s.add_argument("--json", action="store_true")
    c = sub.add_parser("check")
    c.add_argument("--config", default=CONFIG)
    a = ap.parse_args()

    if a.cmd == "run":
        run_service()
        return 0
    if a.cmd == "check":
        try:
            check(load(a.config))
        except (ConfigError, ValueError) as exc:
            print(f"tuners: {exc}", file=sys.stderr)
            return 1
        print("tuners OK")
        return 0
    # scan
    running = None
    if a.spec:
        t = json.loads(a.spec)
        check({"tuners": {"scan": dict(t, services={})}})
    else:
        cfg = check(load())
        if a.tuner not in cfg.get("tuners", {}):
            print(f"no tuner '{a.tuner}' in {CONFIG}", file=sys.stderr)
            return 1
        t = cfg["tuners"][a.tuner]
        try:
            with open(os.path.join(runtime_dir(), "tuners_status.json")) as f:
                if json.load(f)["tuners"].get(a.tuner, {}).get("running"):
                    running = t["mcast"]
        except (OSError, ValueError, KeyError):
            pass
    try:
        res = scan(t, a.seconds, running)
    except (RuntimeError, ValueError) as exc:
        if a.json:
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"scan failed: {exc}", file=sys.stderr)
        return 1
    if a.json:
        for s in res["services"]:
            s["suggested_name"] = suggest_name(s["name"], s["sid"])
        print(json.dumps({"ok": True, **res}))
        return 0
    print(f"multiplex: {res['bitrate'] / 1e6:.1f} Mb/s, {len(res['services'])} channels")
    for s in res["services"]:
        flags = " SCRAMBLED" if s["scrambled"] else ""
        print(f"{s['sid']:>6}  {s['name'][:28]:<28} {'/'.join(s['video']) or '-':<6} "
              f"{', '.join(s['audio']) or '-'}{'  +teletext' if s['teletext'] else ''}{flags}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
