"""HTTP viewers per stream (channel or multiplex), for `lulzycastctl status/clients` and the
settings page.

Every /ts/<stream>.ts viewer is one connection nginx makes to the relay (UdpServer), and the
relay logs "UDP listener <group> number of clients A -> B" whenever a stream's count changes
("... destroyed" when its last viewer leaves). The latest line per group since the relay's
current start is the count. A group the relay hasn't joined (/proc/net/igmp) has nobody,
whatever the log says, in case journald ever dropped a line.

These are connections, not people: one viewer playing two streams counts twice.
"""
import re
import socket
import struct
import subprocess

_LINE = re.compile(r"listener (\d+\.\d+\.\d+\.\d+:\d+) (?:number of clients \d+ -> (\d+)|destroyed)")


def _joined(device="lo"):
    groups, current = set(), None
    try:
        with open("/proc/net/igmp", "r") as f:
            next(f)
            for line in f:
                if not line.startswith(("\t", " ")):
                    parts = line.split()
                    current = parts[1] if len(parts) > 1 else None
                    continue
                parts = line.split()
                if current == device and len(parts) >= 2 and int(parts[1]) > 0:
                    groups.add(socket.inet_ntoa(struct.pack("<I", int(parts[0], 16))))
    except (OSError, ValueError, StopIteration):
        return None
    return groups


def http_viewers(groups, unit="lulzycast-udphttp.service"):
    """groups: {"239.x.y.z:port": stream}. Returns {stream: viewers}, or None when the relay
    isn't running or its log can't be read."""
    try:
        inv = subprocess.run(["systemctl", "show", "-p", "InvocationID", "--value", unit],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        if not inv:
            return None
        out = subprocess.run(["journalctl", f"_SYSTEMD_INVOCATION_ID={inv}", "-o", "cat", "--no-pager"],
                             capture_output=True, text=True, errors="replace", timeout=20).stdout
    except (OSError, subprocess.SubprocessError, ValueError):   # the log holds viewers' requests: any bytes
        return None
    counts = {}
    for m in _LINE.finditer(out):
        counts[m.group(1)] = int(m.group(2) or 0)
    joined = _joined()
    res = {}
    for g, stream in groups.items():
        n = counts.get(g, 0)
        if joined is not None and g.split(":")[0] not in joined:
            n = 0
        res[stream] = res.get(stream, 0) + n
    return res
