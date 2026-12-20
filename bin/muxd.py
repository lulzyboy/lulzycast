#!/usr/bin/env python3
"""On-demand multiplexes and channels (systemd: lulzycast-muxd).

A multiplex costs real CPU (one TS carrying several channels), so by default
it only runs while somebody watches it. Viewers are detected without any
hooks: the HTTP relay (UdpServer) and the shared SRT server join a
multiplex's loopback multicast group only while they have a client for it,
and the kernel lists joined groups in /proc/net/igmp.

  group joined   -> start lulzycast-mux@<name> (data flows ~2-3 s later)
  group unjoined -> stop it after `idle_stop_seconds` (default 60)

Multiplexes with "on_demand": false are left alone (lulzycastctl apply keeps
them running). Channels with "on_demand": true are handled the same way
(lulzycast-ts@<name>), watched on either of their groups: the HTTP one (relay)
or the SRT one (shared SRT server, or a multiplex that carries the channel).
channels.json is re-read every cycle.
"""

import json
import os
import socket
import struct
import subprocess
import sys
import time

CONFIG = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def joined_groups(device="lo"):
    """IPv4 multicast groups with at least one member on `device`."""
    groups, current = set(), None
    try:
        with open("/proc/net/igmp", "r") as f:
            next(f)
            for line in f:
                if not line.startswith(("\t", " ")):
                    parts = line.split()
                    current = parts[1] if len(parts) > 1 else None
                    continue
                if current != device:
                    continue
                parts = line.split()
                if len(parts) >= 2 and int(parts[1]) > 0:
                    groups.add(socket.inet_ntoa(struct.pack("<I", int(parts[0], 16))))
    except OSError as e:
        log(f"cannot read /proc/net/igmp: {e}")
    return groups


def unit_active(unit):
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def systemctl(*args):
    r = subprocess.run(["systemctl", *args], capture_output=True, text=True)
    if r.returncode != 0:
        log(f"systemctl {' '.join(args)} failed: {r.stderr.strip()}")


def main():
    cfg, mtime = {}, None
    last_seen = {}   # mux name -> monotonic time a viewer was last seen
    while True:
        try:
            m = os.path.getmtime(CONFIG)
            if m != mtime:
                with open(CONFIG, "r", encoding="utf-8") as f:
                    cfg, mtime = json.load(f), m
        except Exception as e:
            log(f"config error (keeping previous): {e}")
        groups = joined_groups()
        now = time.monotonic()
        items = [(f"lulzycast-mux@{name}.service", "multiplex", mux, [mux["mcast"]])
                 for name, mux in cfg.get("multiplexes", {}).items()
                 if mux.get("enabled", True) and mux.get("on_demand", True)]
        items += [(f"lulzycast-ts@{name}.service", "channel", c, [c.get("udp_mcast", ""), c.get("http_mcast", "")])
                  for name, c in cfg.get("channels", {}).items()
                  if c.get("enabled", True) and c.get("on_demand", False)]
        for unit, kind, mux, mcasts in items:
            name = unit                     # key of last_seen
            watched = any(g and g.rsplit(":", 1)[0] in groups for g in mcasts)
            active = unit_active(unit)
            if watched:
                last_seen[name] = now
                if not active:
                    log(f"{unit}: viewer joined, starting {kind}")
                    systemctl("start", "--no-block", unit)
            elif active and now - last_seen.get(name, 0) >= float(mux.get("idle_stop_seconds", 60)):
                log(f"{unit}: no viewers for {int(now - last_seen.get(name, now))} s, stopping {kind}")
                systemctl("stop", "--no-block", unit)
                last_seen.pop(name, None)
            elif active and name not in last_seen:
                last_seen[name] = now   # e.g. started by hand: give it the grace period
        time.sleep(1)


if __name__ == "__main__":
    main()
