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
import argparse, datetime, hashlib, json, os, re, shlex, signal, subprocess, sys, tempfile, time, urllib.parse

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import dvb_epg  # noqa: E402

CHANNELS = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")
CONFIG = os.environ.get("LULZYCAST_TUNERS", os.path.join(os.path.dirname(CHANNELS), "tuners.json"))
GROUP_BASE = "239.27.8."
DEFAULT_OUTPUT = "srt://127.0.0.1:8890?streamid=publish:{name}"
TYPES = ("satip", "hdhomerun", "hdhomerun_legacy", "url")
BIN = os.path.dirname(os.path.realpath(__file__))
BISS_RE = re.compile(r"^([0-9a-f]{12}|[0-9a-f]{16})$")
STATE_DIR = os.environ.get("LULZYCAST_STATE", "/var/lib/lulzycast")
EPG_EVERY = 15 * 60        # read the guide off each running tuner this often (seconds)
EPG_BORROW_EVERY = 60 * 60 # a guide-only tuner borrows a free tuner on the box this often
# Guide modes: what to capture, and for how long (enough for the whole guide to go round
# once; measured on 28.2E: Sky's titles all arrive in ~10 s, Freesat's in ~30 s).
# "dvb" is standard EIT, "freesat" Freesat's own EIT PIDs; the others are OpenTV
# providers in dvb_epg.OPENTV. All are read together with the standard EIT, whose
# now/next wins over the other copy.
EPG_SECONDS = {"dvb": 150, "freesat": 120, **{k: 240 for k in dvb_epg.OPENTV}}
EPG_BORROW_SECONDS = {"dvb": 60, "freesat": 60, **{k: 45 for k in dvb_epg.OPENTV}}
EPG_PIDS = {"dvb": [0x12], "freesat": [0x12, *dvb_epg.FREESAT_PIDS],
            **{k: [dvb_epg.BAT_PID, 0x12, *p["titles"], *p["summaries"]] for k, p in dvb_epg.OPENTV.items()}}
EPG_MODES = ("dvb", "freesat", *dvb_epg.OPENTV, "off")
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


def channels_cfg():
    try:
        with open(CHANNELS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def runtime_dir():
    return channels_cfg().get("runtime_dir", "/run/lulzycast-ts")


def epg_path(tid):
    """Where tuner `tid`'s guide goes: the cache slot of the guide URL tuner://<tid>, so a
    channel with "epg_url": "tuner://<tid>" reads it like any other guide (same as
    epg_cache_path() in fetcher.py)."""
    d = channels_cfg().get("epg_cache_dir", "/var/lib/lulzycast/epg")
    return os.path.join(d, hashlib.sha1(f"tuner://{tid}".encode()).hexdigest()[:16] + ".xml")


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
        if ty in ("satip", "hdhomerun", "hdhomerun_legacy") and not t.get("host"):
            raise ConfigError(f"{tid}: host (the box's IP address) is missing")
        if ty == "hdhomerun_legacy":
            if not re.fullmatch(r"[A-Za-z0-9.:-]{1,64}", str(t["host"])):
                raise ConfigError(f"{tid}: host must be the box's IP address or device id")
            if not re.fullmatch(r"\d{6,10}|[a-z0-9]+:\d{6,10}", str(t.get("channel", "")).strip()):
                raise ConfigError(f"{tid}: channel must be the frequency in Hz, e.g. 474000000 (or e.g. auto:474000000)")
            if str(t.get("tuner", "auto")) != "auto" and not re.fullmatch(r"[0-7]", str(t.get("tuner"))):
                raise ConfigError(f"{tid}: tuner must be auto or a number 0-7")
        if ty == "satip" and not (t.get("tuning") or {}).get("freq"):
            raise ConfigError(f"{tid}: tuning.freq is missing")
        if ty == "hdhomerun" and not str(t.get("channel", "")).strip():
            raise ConfigError(f"{tid}: channel is missing (e.g. 474000000, the frequency in Hz)")
        if ty == "url" and not str(t.get("url", "")).startswith(("http://", "https://", "satip://", "rtsp://")):
            raise ConfigError(f"{tid}: url must start with http://, https://, satip:// or rtsp://")
        if t.get("epg", "dvb") not in EPG_MODES:
            raise ConfigError(f"{tid}: epg must be one of {', '.join(EPG_MODES)}")
        src = t.get("epg_from")
        if src is not None:
            st = tuners.get(src) if isinstance(src, str) else None
            if not isinstance(st, dict) or src == tid:
                raise ConfigError(f"{tid}: epg_from must name another tuner")
            if st.get("epg_from"):
                raise ConfigError(f"{tid}: epg_from '{src}' gets its own guide from another tuner; point at that one")
            if st.get("epg", "dvb") == "off":
                raise ConfigError(f"{tid}: epg_from '{src}' has its TV guide turned off")
        if t.get("mcast") and not re.fullmatch(r"239\.27\.8\.\d{1,3}:5000", t["mcast"]):
            raise ConfigError(f"{tid}: mcast must be 239.27.8.N:5000")
        for sid, s in (t.get("services") or {}).items():
            if not sid.isdigit() or not 1 <= int(sid) <= 65535:
                raise ConfigError(f"{tid}: service id '{sid}' must be a number 1-65535")
            name = s.get("name", "")
            if not NAME_RE.match(name):
                raise ConfigError(f"{tid}/{sid}: name '{name}' must be lowercase letters, digits, - and _")
            if s.get("biss") is not None and not BISS_RE.match(biss_key(s)):
                raise ConfigError(f"{tid}/{sid}: BISS key must be 12 or 16 hex digits (BISS-1)")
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
    if ty == "hdhomerun_legacy":
        return f"hdhomerun://{t['host']}/tuner{t.get('tuner', 'auto')}/{str(t['channel']).strip()}"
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
    if t["type"] == "hdhomerun_legacy":
        # older HDHomeRuns (no HTTP streaming): tuned and read with hdhomerun_config
        return ["-I", "fork", shlex.join([sys.executable, os.path.join(BIN, "hdhr_legacy.py"), "stream", str(t["host"]),
                                          str(t["channel"]).strip(), str(t.get("tuner", "auto"))])]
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


def biss_key(s):
    return re.sub(r"[\s:-]", "", str(s.get("biss") or "")).lower()


def biss_file(tid, sid, key):
    """The BISS key in a private file for tsp (--cw-file), not on the command line where
    any local user could read it. The name changes with the key, so a new key restarts
    the channel."""
    if len(key) == 12:      # BISS-1 as usually given: the checksum bytes are added
        b = bytes.fromhex(key)
        key = (b[:3] + bytes([sum(b[:3]) & 255]) + b[3:] + bytes([sum(b[3:]) & 255])).hex()
    d = os.path.join(runtime_dir(), "biss")
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, f"{tid}_{sid}_{hashlib.sha256((tid + sid + key).encode()).hexdigest()[:10]}.cw")
    if not os.path.exists(path):
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(key + "\n")
        os.replace(path + ".tmp", path)
    return path


def service_cmd(t, sid, name, template, tid=""):
    # zap: keep this service only (video, all audio, subtitles, teletext, its EIT),
    # with PAT/SDT rewritten to match; descrambler: BISS-1 (DVB-CSA, one fixed key)
    s = (t.get("services") or {}).get(str(sid), {})
    key = biss_key(s)
    biss = ["-P", "descrambler", str(sid), "--cw-file", biss_file(tid, str(sid), key)] if key else []
    return ["tsp", *LIVE, "--buffer-size-mb", "4", *mcast_in(t["mcast"]),
            "-P", "zap", str(sid), "--eit", *biss, *output_args(template, name)]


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
            out[f"svc:{tid}:{sid}"] = service_cmd(t, sid, s["name"], template, tid)
    # old BISS key files (key changed or channel gone)
    used = {a for argv in out.values() for a in argv if a.endswith(".cw")}
    d = os.path.join(runtime_dir(), "biss")
    for f in os.listdir(d) if os.path.isdir(d) else []:
        if os.path.join(d, f) not in used:
            try:
                os.unlink(os.path.join(d, f))
            except OSError:
                pass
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


class Guide:
    """The TV guide of one tuner. Every EPG_EVERY seconds while the tuner runs, a short tsp
    capture of its guide PIDs is read; what has been learnt is kept in
    STATE_DIR/tuner_epg/<id>.json and written as XMLTV for its ticked channels to
    epg_path(<id>).

    A tuner can also be the guide source of others ("epg_from"): e.g. on 28.2E the Sky
    7-day guide is only on 11778V, while the channels are spread over many transponders.
    The guide events of the other tuners' channels are then kept in
    STATE_DIR/tuner_epg/<id>.shared.json, and those tuners lay their own now/next over
    them. A source tuner with no channels of its own doesn't hold a tuner: every
    EPG_BORROW_EVERY seconds it borrows a free one on the box for a short capture."""

    def __init__(self, tid):
        self.tid = tid
        self.p = None
        self.cap = None
        self.borrowed = False
        self.next = time.time() + 15          # let the tuner settle first
        self.shared_seen = None
        self.status = {}

    def state_path(self, kind=""):
        return os.path.join(STATE_DIR, "tuner_epg", f"{self.tid}{kind}.json")

    def stop(self):
        if self.p:
            try:                                  # the whole group: a borrowed capture's ffmpeg too
                os.killpg(self.p.pid, signal.SIGTERM)
            except OSError:
                pass
        if self.p and self.p.poll() is None:
            try:
                self.p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.p.pid, signal.SIGKILL)
                except OSError:
                    self.p.kill()
        self.p = None
        if self.cap:
            try:
                os.unlink(self.cap)
            except OSError:
                pass
            self.cap = None

    def tick(self, now, t, running, users, cfg):
        """users: {tuner id: tuner} of the running tuners that take their guide from this one."""
        mode = t.get("epg", "dvb")
        own = running and bool(svcs_of(t))
        # borrow only for a guide-only tuner; one with channels waits until it's running
        reads = mode != "off" and t.get("enabled", True) and (own or bool(users) and not svcs_of(t))
        if t.get("epg_from") and own and not self.p:
            self.from_shared(t, now)              # the source tuner has read its guide again
        if not reads:
            if self.p:
                self.stop()
            self.next = max(self.next, now + 15)
            return
        if self.p:
            if self.p.poll() is None:
                return
            try:
                self.finish(t, now, users, cfg)
            except Exception as exc:          # a bad capture must never stop the tuners
                log(f"tuners: {self.tid}: reading the guide failed: {exc}")
                self.status = {"at": int(now), "error": str(exc)[:200]}
                self.next = now + 300
            self.stop()
        elif now >= self.next:
            fd, self.cap = tempfile.mkstemp(prefix=f"lulzycast-epg-{self.tid}-", suffix=".ts")
            os.close(fd)
            pids = [str(p) for p in EPG_PIDS[mode]]
            # running: listen to its multicast; not running: borrow a free tuner briefly
            self.borrowed = not running
            src = input_args(t) if self.borrowed else mcast_in(t["mcast"])
            secs = EPG_BORROW_SECONDS[mode] if self.borrowed else EPG_SECONDS[mode]
            cmd = ["tsp", *LIVE, *src, "-P", "filter", *[a for p in pids for a in ("--pid", p)],
                   "-P", "until", "--seconds", str(secs), "-O", "file", self.cap]
            self.p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)

    def load(self, kind=""):
        try:
            with open(self.state_path(kind), encoding="utf-8") as f:
                return {k: dvb_epg.from_json(v) for k, v in json.load(f).items()}
        except (OSError, ValueError, KeyError):
            return {}

    def save(self, state, kind=""):
        path = self.state_path(kind)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({k: dvb_epg.to_json(v) for k, v in state.items()}, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)

    def shared_from(self, t):
        """The source tuner's guide for our channels ({sid: [events]}), or {}."""
        src = t.get("epg_from")
        return Guide(src).load(".shared") if src else {}

    def from_shared(self, t, now):
        """Rewrite the XMLTV whenever the source tuner's guide changes."""
        try:
            m = os.path.getmtime(Guide(t["epg_from"]).state_path(".shared"))
        except OSError:
            return
        if m != self.shared_seen:
            self.shared_seen = m
            self.write(t, now, None, set(), {})

    def finish(self, t, now, users, cfg):
        mode = t.get("epg", "dvb")
        svcs = svcs_of(t) if not self.borrowed else {}
        want = {int(s) for s in svcs} | {int(s) for u in users.values() for s in svcs_of(u)}
        tables = dvb_epg.load_tables()
        found, sched, actual = dvb_epg.read_eit(self.cap, want, EPG_PIDS[mode] if mode == "freesat" else None)
        otv, otv_err = {}, None
        if mode in dvb_epg.OPENTV:
            try:
                otv, _ = dvb_epg.read_opentv(self.cap, mode, want)
            except OSError:
                otv_err = f"the {dvb_epg.OPENTV[mode]['name']} decoding tables aren't installed: re-run install.sh"
        got = sum(len(v) for k, v in found.items() if k[2] in want) + sum(len(v) for v in otv.values())
        if users:
            # what the other tuners' channels need from here (their own now/next goes on top)
            utc = datetime.datetime.now(datetime.timezone.utc)
            shared, old = {}, self.load(".shared")
            for sid in sorted({s for u in users.values() for s in svcs_of(u)}, key=int):
                new = dvb_epg.for_service(found, actual, int(sid))
                if otv.get(int(sid)):
                    new = dvb_epg.merge(otv[int(sid)], new, utc)
                shared[sid] = dvb_epg.merge(old.get(sid, []), new, utc)
            self.save(shared, ".shared")
        counts = self.write(t, now, found, actual, otv) if svcs else {}
        self.status = {"at": int(now), "events": counts, "heard": got,
                       "schedule": bool(otv) or any(k[2] in want for k in sched)}
        if users:
            self.status["for"] = sorted(users)
        if self.borrowed:
            self.status["borrowed"] = True
        if otv_err:
            self.status["error"] = otv_err
        elif not got:
            if self.borrowed and os.path.getsize(self.cap) == 0:
                self.status["error"] = "couldn't get a free tuner on the box (all busy?); trying again in 10 minutes"
            else:
                self.status["error"] = ("nothing for the ticked channels in the guide data here" if sched or actual or otv
                                        else "no guide data on this multiplex (yet)")
        elif not tables:
            self.status["note"] = "decoding tables not installed: compressed text (e.g. Freeview HD) is left out"
        every = EPG_BORROW_EVERY if self.borrowed else EPG_EVERY
        self.next = now + (every if got else 300 if not self.borrowed else 600)
        log(f"tuners: {self.tid}: guide read{' (borrowed a tuner)' if self.borrowed else ''}, {got} events heard" +
            (f", for {', '.join(sorted(users))}" if users else "") +
            "".join(f", {svcs[k]['name']} {n}" for k, n in counts.items()))

    def write(self, t, now, found, actual, otv):
        """Merge what was just read (+ the source tuner's guide) into our state and write
        the XMLTV for our ticked channels. found=None: nothing new read here, only the
        source tuner's guide changed (our last own read is kept in <id>.own.json, so it
        still goes on top). Returns {sid: number of events}."""
        svcs = svcs_of(t)
        utc = datetime.datetime.now(datetime.timezone.utc)
        state, extra = self.load(), self.shared_from(t)
        mine = self.load(".own") if t.get("epg_from") else {}
        counts, chans = {}, []
        for sid, s in sorted(svcs.items(), key=lambda x: int(x[0])):
            if found is None:
                new = mine.get(sid, [])
            else:
                new = dvb_epg.for_service(found, actual, int(sid))
                if otv.get(int(sid)):
                    new = dvb_epg.merge(otv[int(sid)], new, utc)     # EIT now/next over OpenTV
                mine[sid] = new
            if extra.get(sid):
                new = dvb_epg.merge(extra[sid], new, utc)        # ours over the source tuner's
            state[sid] = dvb_epg.merge(state.get(sid, []), new, utc)
            counts[sid] = len(state[sid])
            chans.append((s["name"], s.get("title") or s["name"], state[sid]))
        self.save({k: v for k, v in state.items() if k in svcs})
        if t.get("epg_from"):
            self.save({k: v for k, v in mine.items() if k in svcs}, ".own")
        out = epg_path(self.tid)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out + ".tmp", "w", encoding="utf-8") as f:
            f.write(dvb_epg.xmltv(chans))
        os.replace(out + ".tmp", out)
        return counts


def svcs_of(t):
    return {sid: s for sid, s in (t.get("services") or {}).items() if s.get("enabled", True)}


def run_service():
    procs = {}
    guides = {}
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
        for tid in set(guides) - set(cfg.get("tuners", {})):
            guides.pop(tid).stop()
        tuners = cfg.get("tuners", {})
        up = {}
        for tid in tuners:
            tp = procs.get(f"tuner:{tid}")
            up[tid] = bool(tp and tp.p and tp.p.poll() is None and tp.since and now - tp.since > 10)
        for tid, t in tuners.items():
            users = {u: ut for u, ut in tuners.items() if ut.get("epg_from") == tid and up[u] and svcs_of(ut)}
            guides.setdefault(tid, Guide(tid)).tick(now, t, up[tid], users, cfg)
        st = {"updated": int(now), "tuners": {}}
        for tid, t in cfg.get("tuners", {}).items():
            tp = procs.get(f"tuner:{tid}")
            st["tuners"][tid] = {"mcast": t.get("mcast"), "url": tuner_url(t),
                                 "epg": guides[tid].status if tid in guides else {},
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
    for g in guides.values():
        g.stop()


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


def tuner_live(tid):
    """Is the service running this tuner right now? (Its status file is rewritten every
    2 s; an old one, e.g. left from before a stop, doesn't count.)"""
    try:
        with open(os.path.join(runtime_dir(), "tuners_status.json")) as f:
            st = json.load(f)
        return time.time() - st.get("updated", 0) < 15 and bool(st["tuners"].get(tid, {}).get("running"))
    except (OSError, ValueError, KeyError, AttributeError):
        return False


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
    g = sub.add_parser("capture-guide", help="save a tuner's guide data to a file, to check or send in")
    g.add_argument("tuner")
    g.add_argument("--seconds", type=int, default=300)
    g.add_argument("-o", "--output", default=None)
    c = sub.add_parser("check")
    c.add_argument("--config", default=CONFIG)
    a = ap.parse_args()

    if a.cmd == "run":
        run_service()
        return 0
    if a.cmd == "capture-guide":
        cfg = check(load())
        if a.tuner not in cfg.get("tuners", {}):
            print(f"no tuner '{a.tuner}' in {CONFIG}", file=sys.stderr)
            return 1
        t = cfg["tuners"][a.tuner]
        out = a.output or f"guide-{a.tuner}-{time.strftime('%Y%m%d-%H%M')}.ts"
        running = tuner_live(a.tuner)
        # PSI/SI (PAT, NIT, SDT/BAT, EIT, TDT), plus the PIDs other guide systems use:
        # 0x30-0x37 and 0x40-0x47 (OpenTV titles/summaries), 3002/3003 (Freesat)
        pids = [0, 0x10, 0x11, 0x12, 0x14, *range(0x30, 0x38), *range(0x40, 0x48), 3002, 3003]
        src = mcast_in(t["mcast"]) if running else input_args(t)
        print(f"capturing {a.seconds} s of guide data from {a.tuner} into {out}...", file=sys.stderr)
        r = subprocess.run(["tsp", *LIVE, *src, "-P", "filter", *[x for p in pids for x in ("--pid", str(p))],
                            "-P", "until", "--seconds", str(a.seconds), "-O", "file", out],
                           timeout=a.seconds + 60)
        size = os.path.getsize(out) if os.path.exists(out) else 0
        print(f"{out}: {size / 1e6:.1f} MB", file=sys.stderr)
        return 0 if r.returncode == 0 and size else 1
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
        if tuner_live(a.tuner):
            running = t["mcast"]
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
