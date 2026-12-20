#!/usr/bin/env python3
"""Older HDHomeRuns (e.g. HDHR3 "Dual", no HTTP streaming): tune one and send its
multiplex to stdout, for tsp -I fork. Uses hdhomerun_config (Debian/Ubuntu package
hdhomerun-config).

  hdhr_legacy.py stream <device> <channel> [tuner]
      device: the box's IP address or device id (hdhomerun_config discover)
      channel: the frequency in Hz (474000000), or hdhomerun_config's own form
               (auto:474000000)
      tuner: a number, or auto (default): the first tuner nobody is using

The tuner is released again (channel none) when this stops.
"""
import signal, subprocess, sys, time

TOOL = "hdhomerun_config"


def cfg(dev, *args):
    r = subprocess.run([TOOL, dev, *args], capture_output=True, text=True, timeout=10)
    out = (r.stdout + r.stderr).strip()
    if r.returncode != 0 or out.startswith("ERROR"):
        raise RuntimeError(out or f"{TOOL} failed")
    return out


def free_tuner(dev):
    """The first tuner with no channel and no stream target."""
    for n in range(8):
        try:
            ch = cfg(dev, "get", f"/tuner{n}/channel")
            target = cfg(dev, "get", f"/tuner{n}/target")
        except RuntimeError:
            if n == 0:
                raise
            break                              # no more tuners on this box
        if ch == "none" and target in ("none", ""):
            return n
    raise RuntimeError("no free tuner on the HDHomeRun (all in use)")


def stream(dev, channel, tuner="auto"):
    if channel.isdigit():
        channel = "auto:" + channel
    n = free_tuner(dev) if tuner == "auto" else int(tuner)
    t = f"/tuner{n}"
    print(f"hdhr_legacy: {dev} tuner {n}: {channel}", file=sys.stderr)
    cfg(dev, "set", f"{t}/channel", channel)
    p = None

    def release(*_):
        if p and p.poll() is None:
            p.terminate()
        try:
            cfg(dev, "set", f"{t}/channel", "none")
        except Exception:
            pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, release)
    signal.signal(signal.SIGINT, release)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    try:
        for _ in range(10):                    # wait up to ~5 s for a lock
            st = cfg(dev, "get", f"{t}/status")
            if "lock=none" not in st:
                break
            time.sleep(0.5)
        print(f"hdhr_legacy: {st}", file=sys.stderr)
        if "lock=none" in st:
            raise RuntimeError(f"no signal on {channel} (lock=none)")
        # save to "-": the multiplex to our stdout (its progress dots go to stderr)
        p = subprocess.Popen([TOOL, dev, "save", t, "-"], stdin=subprocess.DEVNULL,
                             stdout=sys.stdout.fileno(), stderr=subprocess.DEVNULL)
        p.wait()
    finally:
        try:
            cfg(dev, "set", f"{t}/channel", "none")
        except Exception:
            pass


def main():
    a = sys.argv[1:]
    if len(a) not in (3, 4) or a[0] != "stream":
        print(__doc__, file=sys.stderr)
        return 2
    try:
        stream(*a[1:])
    except FileNotFoundError:
        print(f"hdhr_legacy: {TOOL} isn't installed (apt install hdhomerun-config)", file=sys.stderr)
        return 1
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"hdhr_legacy: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
