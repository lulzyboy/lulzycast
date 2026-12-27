#!/usr/bin/env python3
"""lulzycast-monitor: watch every enabled channel's output and alert on problems.

Every `monitor.interval_seconds` (60) each channel's feed is captured for
`monitor.sample_seconds` (3) into the runtime dir (RAM) and checked with TSDuck:

  * no output at all / playout service not running
  * transport or continuity errors, PCR jumps (core TR 101 290 checks)
  * bitrate off its muxrate, stuffing near zero (muxrate too tight)
  * an expected audio track (or the video) missing
  * the first audio track silent (decoded with ffmpeg, audio only: cheap)

A problem raises an alert after `monitor.alert_after` consecutive bad samples
(2; silence 3) and a "resolved" message after 2 good ones, so planned restarts
don't page anyone. Alerts go to Telegram when /etc/lulzycast/alerts.conf
has TELEGRAM_TOKEN and TELEGRAM_CHAT_ID; they are always logged (journalctl -u
lulzycast-monitor). Live state: <runtime_dir>/monitor.json (shown by lulzycastctl status).
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
import urllib.request

CONFIG = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")
ALERTS_FILE = os.environ.get("LULZYCAST_ALERTS", "/etc/lulzycast/alerts.conf")
CTL = os.path.join(os.path.dirname(os.path.realpath(__file__)), "lulzycastctl")
SILENCE_DB = -60.0          # max volume below this over the whole sample = silent
SILENCE_AFTER = 3           # samples in a row before a silence alert
CLEAR_AFTER = 2             # good samples in a row before "resolved"
FILLER_CLEAR_SECONDS = 60   # back on the playout this long = fault screen over


def log(msg):
    print(msg, flush=True)


def load_config():
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def channel_env(ch):
    out = subprocess.run([CTL, "--config", CONFIG, "env", ch],
                         capture_output=True, text=True, timeout=20, check=True).stdout
    env = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            env[k] = shlex.split(v)[0] if v else ""
    return env


def read_alerts():
    conf = {}
    try:
        with open(ALERTS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    conf[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return conf


def send(text):
    log("ALERT: " + text.replace("\n", " | "))
    conf = read_alerts()
    token, chat = conf.get("TELEGRAM_TOKEN"), conf.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=15).read()
    except Exception as e:  # never let a Telegram outage stop the monitor
        log(f"telegram send failed: {e}")


def unit_state(ch):
    r = subprocess.run(["systemctl", "is-active", f"lulzycast-ts@{ch}.service"], capture_output=True, text=True)
    return r.stdout.strip() or "unknown"


def parse_analysis(path):
    ts, pids = {}, {}
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                kind, _, rest = line.strip().partition(":")
                if kind not in ("ts", "pid"):
                    continue
                fields = {}
                for part in rest.split(":"):
                    k, eq, v = part.partition("=")
                    fields[k] = v if eq else True
                if kind == "ts":
                    ts = fields
                elif "pid" in fields:
                    pids[int(fields["pid"])] = fields
    except OSError:
        pass
    return ts, pids


def num(d, k):
    try:
        return int(d.get(k, 0))
    except (TypeError, ValueError):
        return 0


def max_volume(path, pid):
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-v", "info", "-i", path,
                        "-map", f"0:i:{pid}", "-af", "volumedetect", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=30)
    m = re.search(r"max_volume:\s*(-?[\d.]+|-inf) dB", r.stderr)
    if not m:
        return None
    return -999.0 if m.group(1) == "-inf" else float(m.group(1))


def check_channel(ch, cfg, mon):
    """-> (problems {key: text}, info {...})"""
    env = channel_env(ch)
    rundir = cfg.get("runtime_dir", "/run/lulzycast-ts")
    group = env.get("HTTP_MCAST") or env["UDP_MCAST"]
    muxrate = int(env["MUXRATE"])
    secs = int(mon.get("sample_seconds", 3))
    cap, txt = os.path.join(rundir, f"monitor_{ch}.ts"), os.path.join(rundir, f"monitor_{ch}.txt")
    problems, info = {}, {"group": group}
    state = unit_state(ch)
    if state != "active":
        problems["service"] = f"playout service {state}"
    try:
        fpath = os.path.join(rundir, f"{ch}_on_filler")
        with open(fpath, encoding="utf-8") as f:
            parts = f.read().split()
        since = int(parts[0])
        if len(parts) == 3 and time.time() - int(parts[2]) >= FILLER_CLEAR_SECONDS:
            os.remove(fpath)                # back on the playout for long enough
            raise ValueError("cleared")
        info["on_fault_screen_since"] = since
        problems["filler"] = f"showing the fault screen (no picture from any source) for {max(1, round((time.time() - since) / 60))} min"
        return problems, info
    except (OSError, ValueError):
        pass
    try:
        # a 4 MB socket buffer (like the playout's own inputs): with the default ~208 KB a
        # busy CPU makes this capture lose packets and report continuity errors the
        # channel doesn't have
        subprocess.run(["tsp", "-I", "ip", "--buffer-size", "4194304", "--local-address", "127.0.0.1",
                        "--receive-timeout", "4000", group,
                        "-P", "until", "--seconds", str(secs),
                        "-P", "analyze", "--normalized", "-o", txt, "-O", "file", cap],
                       capture_output=True, timeout=secs + 15)
        ts, pids = parse_analysis(txt)
        if num(ts, "packets") == 0:
            problems["output"] = "no output (off air)"
            return problems, info
        rate = num(ts, "bitrate")
        stuffing = num(pids.get(8191, {}), "bitrate")
        info.update(bitrate=rate, stuffing=stuffing)
        if num(ts, "transporterrors") or num(ts, "invalidsyncs"):
            problems["errors"] = f"transport errors ({num(ts, 'transporterrors')}) / sync losses ({num(ts, 'invalidsyncs')})"
        cc = sum(num(p, "discontinuities") for pid, p in pids.items() if pid != 8191)
        if cc:
            problems["cc"] = f"continuity errors ({cc} in {secs} s)"
        vpid = int(env["VIDEO_PID"])
        if num(pids.get(vpid, {}), "pcrleap"):
            problems["pcr"] = "PCR jumps on the video PID"
        if rate and abs(rate - muxrate) > muxrate * float(mon.get("bitrate_tolerance", 0.03)):
            problems["rate"] = f"bitrate {rate / 1e6:.2f} Mb/s instead of {muxrate / 1e6:.2f}"
        if stuffing < muxrate * float(mon.get("min_stuffing_ratio", 0.03)):
            problems["stuffing"] = f"stuffing only {stuffing / 1e3:.0f} kb/s: muxrate too tight for the source"
        expect = {"video": vpid}
        tracks = env.get("AUDIO_TRACKS", "").split() or ["audio"]
        for t in tracks:
            expect[t] = {"mp2": int(env["AUDIO_PID"]), "ac3": int(env["AC3_PID"]),
                         "aac": int(env["AAC_PID"])}.get(t, int(env["AUDIO_PID"]))
        for name, pid in expect.items():
            if num(pids.get(pid, {}), "bitrate") == 0:
                problems[f"pid_{name}"] = f"{name} track missing (PID {pid})"
        first_audio = expect[tracks[0]]
        listen = cap
        if group in env.get("BISS_GROUPS", "").split() and env.get("BISS_CW"):   # scrambled: listen to it clear
            listen = cap + ".clear.ts"
            subprocess.run(["tsp", "-I", "file", cap, "-P", "descrambler", "--dvb-csa2", "--cw-file",
                            os.path.join(rundir, f"{ch}_biss.cw"), env["SERVICE_ID"], "-O", "file", listen],
                           capture_output=True, timeout=30)
        if num(pids.get(first_audio, {}), "bitrate"):
            vol = max_volume(listen, first_audio)
            info["audio_max_db"] = vol
            if vol is not None and vol < SILENCE_DB:
                problems["silence"] = f"audio silent (peak {vol:.0f} dB over {secs} s)"
    finally:
        for p in (cap, txt, cap + ".clear.ts"):
            try:
                os.remove(p)
            except OSError:
                pass
    return problems, info


def main():
    active = {}    # (ch, key) -> {"since", "bad", "good", "alerted", "text"}
    started = False
    while True:
        t0 = time.time()
        try:
            cfg = load_config()
        except Exception as e:
            log(f"cannot read {CONFIG}: {e}")
            time.sleep(30)
            continue
        mon = cfg.get("monitor", {})
        interval = int(mon.get("interval_seconds", 60))
        alert_after = int(mon.get("alert_after", 2))
        chans = {k: c for k, c in cfg.get("channels", {}).items() if c.get("enabled", True)}
        if not started:
            send(f"lulzycast-monitor started on {os.uname().nodename}: watching {len(chans)} channel(s).")
            started = True
        status = {"checked_at": int(t0), "channels": {}}
        seen = set()
        for ch, c in chans.items():
            name = c.get("service_name", ch) + (" SD" if ch.endswith("_sd") and not c.get("service_name", "").endswith("SD") else "")
            try:
                problems, info = check_channel(ch, cfg, mon)
            except Exception as e:
                problems, info = {"monitor": f"check failed: {e}"}, {}
            status["channels"][ch] = {"ok": not problems, "problems": list(problems.values()), **info}
            for key, text in problems.items():
                k = (ch, key)
                seen.add(k)
                a = active.setdefault(k, {"since": t0, "bad": 0, "good": 0, "alerted": False})
                a.update(bad=a["bad"] + 1, good=0, text=text)
                need = SILENCE_AFTER if key == "silence" else alert_after
                if not a["alerted"] and a["bad"] >= need:
                    a["alerted"] = True
                    send(f"\U0001F534 {name} ({ch}): {text}")
        for k in list(active):
            if k in seen:
                continue
            a = active[k]
            if k[0] not in chans:          # channel removed or disabled: forget quietly
                del active[k]
                continue
            a["good"] += 1
            if a["good"] >= CLEAR_AFTER:
                if a["alerted"]:
                    mins = max(1, round((time.time() - a["since"]) / 60))
                    nm = chans[k[0]].get("service_name", k[0])
                    send(f"\U0001F7E2 {nm} ({k[0]}): resolved after ~{mins} min ({a['text']})")
                del active[k]
        try:
            rundir = cfg.get("runtime_dir", "/run/lulzycast-ts")
            tmp = os.path.join(rundir, "monitor.json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(status, f, indent=1)
            os.replace(tmp, os.path.join(rundir, "monitor.json"))
        except OSError as e:
            log(f"cannot write status: {e}")
        time.sleep(max(5, interval - (time.time() - t0)))


def filler_event(args):
    """tsswitch --event-command of the output stage: newinput <old> <new> <channel>.
    Input 1 = fault screen. Only records the state; the monitor loop alerts when
    it lasts (a normal restart covers a few seconds and stays quiet)."""
    if len(args) < 4 or args[0] != "newinput":
        return
    new, ch = int(args[2]), args[3]
    try:
        rundir = load_config().get("runtime_dir", "/run/lulzycast-ts")
    except Exception:
        rundir = "/run/lulzycast-ts"
    path = os.path.join(rundir, f"{ch}_on_filler")
    now = int(time.time())
    try:
        with open(path, encoding="utf-8") as f:
            prev = f.read().split()
    except OSError:
        prev = []
    # file: "<on fault screen since> [back <when it went back to the playout>]"
    # A playout that keeps failing flicks back for an instant each try, so going
    # back only counts once it has lasted (see check_channel); until then the
    # original "since" is kept.
    since = int(prev[0]) if prev and prev[0].isdigit() else now
    if new == 1:
        if len(prev) == 3 and now - int(prev[2]) >= FILLER_CLEAR_SECONDS:
            since = now                     # a new episode, not a flicker
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(since))
        log(f"{ch}: output on fault screen")
    else:
        if prev:
            with open(path, "w", encoding="utf-8") as f:
                f.write(f"{since} back {now}")
        log(f"{ch}: output back on the playout")


def switch_event(args):
    """Called by tsswitch --event-command: newinput <old> <new> <channel>."""
    if len(args) < 4 or args[0] != "newinput":
        return
    old, new, ch = int(args[1]), int(args[2]), args[3]
    if old < 0 or old == new:
        return                      # start-up selection, not a failover
    try:
        c = load_config()["channels"][ch]
    except Exception:
        c = {}
    srcs = [c.get("source") or c.get("rtsp_source", "")] + list(c.get("backup_sources", []))

    def label(i):
        if i == 0:
            return "live"
        s = srcs[i] if i < len(srcs) else ""
        short = s.split("read:")[-1].split("&")[0] if "read:" in s else os.path.basename(s) or s
        return f"backup {i} ({short})"
    name = c.get("service_name", ch)
    if new == 0:
        send(f"\U0001F7E2 {name} ({ch}): back on live (was on {label(old)})")
    else:
        send(f"\U0001F7E0 {name} ({ch}): switched from {label(old)} to {label(new)}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--filler-event":
        filler_event(sys.argv[2:])
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "--switch-event":
        switch_event(sys.argv[2:])
        sys.exit(0)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
