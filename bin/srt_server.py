#!/usr/bin/env python3
"""Shared-port SRT server: many operators, one port, channel chosen by streamid.

  srt://<host>:<shared_port>?mode=caller&streamid=music        (AAC, same feed as the per-channel ports)
  srt://<host>:<shared_port>?mode=caller&streamid=music/mp2    (MP2 audio variant, same feed as HTTP-TS)
  srt://<host>:<shared_port>?mode=caller&streamid=lulzycast_hd     (a multiplex: all its services in one TS)

Also accepted: "#!::r=music" (SRT access-control syntax, as used by MediaMTX
and many encoders/IRDs), "read:music", "live/music"; case-insensitive.
Unknown stream ids are rejected during the handshake (SRT reject code 1404),
a full server with 1402. Per-channel or global SRT passphrases from
channels.json are applied per connection.

Each channel's loopback multicast is joined only while it has clients and is
fanned out to all of them (non-blocking sends: a slow client loses its own
packets, never the others'). Connected clients and their SRT statistics are
written to <runtime_dir>/srt_clients.json every 2 s (`lulzycastctl clients`).
Uses libsrt (installed with TSDuck) through ctypes; no extra dependencies.
"""

import ctypes
import ctypes.util
import glob
import json
import os
import socket
import struct
import sys
import threading
import time

CONFIG = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")

# srt.h (libsrt 1.5)
SRTO_SNDSYN, SRTO_MAXBW, SRTO_LATENCY, SRTO_INPUTBW, SRTO_OHEADBW = 1, 16, 23, 24, 25
SRTO_PASSPHRASE, SRTO_PBKEYLEN, SRTO_STREAMID, SRTO_PAYLOADSIZE = 26, 27, 46, 49
SRT_EASYNCSND = 6001
SRTS_CONNECTED = 5
REJ_NOTFOUND, REJ_OVERLOAD = 1404, 1402


class Stats(ctypes.Structure):
    """Leading part of struct CBytePerfMon (the buffer passed is larger)."""
    _fields_ = [
        ("msTimeStamp", ctypes.c_int64), ("pktSentTotal", ctypes.c_int64), ("pktRecvTotal", ctypes.c_int64),
        ("pktSndLossTotal", ctypes.c_int), ("pktRcvLossTotal", ctypes.c_int), ("pktRetransTotal", ctypes.c_int),
        ("pktSentACKTotal", ctypes.c_int), ("pktRecvACKTotal", ctypes.c_int), ("pktSentNAKTotal", ctypes.c_int),
        ("pktRecvNAKTotal", ctypes.c_int), ("usSndDurationTotal", ctypes.c_int64), ("pktSndDropTotal", ctypes.c_int),
        ("pktRcvDropTotal", ctypes.c_int), ("pktRcvUndecryptTotal", ctypes.c_int), ("byteSentTotal", ctypes.c_uint64),
        ("byteRecvTotal", ctypes.c_uint64), ("byteRcvLossTotal", ctypes.c_uint64), ("byteRetransTotal", ctypes.c_uint64),
        ("byteSndDropTotal", ctypes.c_uint64), ("byteRcvDropTotal", ctypes.c_uint64),
        ("byteRcvUndecryptTotal", ctypes.c_uint64), ("pktSent", ctypes.c_int64), ("pktRecv", ctypes.c_int64),
        ("pktSndLoss", ctypes.c_int), ("pktRcvLoss", ctypes.c_int), ("pktRetrans", ctypes.c_int),
        ("pktRcvRetrans", ctypes.c_int), ("pktSentACK", ctypes.c_int), ("pktRecvACK", ctypes.c_int),
        ("pktSentNAK", ctypes.c_int), ("pktRecvNAK", ctypes.c_int), ("mbpsSendRate", ctypes.c_double),
        ("mbpsRecvRate", ctypes.c_double), ("usSndDuration", ctypes.c_int64), ("pktReorderDistance", ctypes.c_int),
        ("pktRcvAvgBelatedTime", ctypes.c_double), ("pktRcvBelated", ctypes.c_int64), ("pktSndDrop", ctypes.c_int),
        ("pktRcvDrop", ctypes.c_int), ("pktRcvUndecrypt", ctypes.c_int), ("byteSent", ctypes.c_uint64),
        ("byteRecv", ctypes.c_uint64), ("byteRcvLoss", ctypes.c_uint64), ("byteRetrans", ctypes.c_uint64),
        ("byteSndDrop", ctypes.c_uint64), ("byteRcvDrop", ctypes.c_uint64), ("byteRcvUndecrypt", ctypes.c_uint64),
        ("usPktSndPeriod", ctypes.c_double), ("pktFlowWindow", ctypes.c_int), ("pktCongestionWindow", ctypes.c_int),
        ("pktFlightSize", ctypes.c_int), ("msRTT", ctypes.c_double), ("mbpsBandwidth", ctypes.c_double),
    ]


def load_libsrt():
    for name in ("srt-openssl", "srt", "srt-gnutls"):
        path = ctypes.util.find_library(name)
        if path:
            return ctypes.CDLL(path)
    for path in sorted(glob.glob("/usr/lib/*/libsrt*.so.1*")) + sorted(glob.glob("/usr/local/lib/libsrt*.so*")):
        return ctypes.CDLL(path)
    raise SystemExit("libsrt not found (install TSDuck or libsrt1.5-openssl)")


srt = load_libsrt()
srt.srt_create_socket.restype = ctypes.c_int32
srt.srt_setsockflag.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
srt.srt_getsockflag.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
srt.srt_bind.argtypes = [ctypes.c_int32, ctypes.c_void_p, ctypes.c_int]
srt.srt_listen.argtypes = [ctypes.c_int32, ctypes.c_int]
srt.srt_accept.argtypes = [ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
srt.srt_accept.restype = ctypes.c_int32
srt.srt_sendmsg2.argtypes = [ctypes.c_int32, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
srt.srt_close.argtypes = [ctypes.c_int32]
srt.srt_getlasterror.argtypes = [ctypes.c_void_p]
srt.srt_getlasterror_str.restype = ctypes.c_char_p
srt.srt_setrejectreason.argtypes = [ctypes.c_int32, ctypes.c_int]
srt.srt_getsockstate.argtypes = [ctypes.c_int32]
srt.srt_bstats.argtypes = [ctypes.c_int32, ctypes.c_void_p, ctypes.c_int]
LISTEN_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_int32, ctypes.c_int, ctypes.c_void_p,
                             ctypes.c_char_p)
srt.srt_listen_callback.argtypes = [ctypes.c_int32, LISTEN_CB, ctypes.c_void_p]


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def last_error():
    return srt.srt_getlasterror_str().decode(errors="replace")


def set_int(sock, opt, value):
    v = ctypes.c_int(value)
    return srt.srt_setsockflag(sock, opt, ctypes.byref(v), ctypes.sizeof(v))


def set_int64(sock, opt, value):
    v = ctypes.c_int64(value)
    return srt.srt_setsockflag(sock, opt, ctypes.byref(v), ctypes.sizeof(v))


def set_str(sock, opt, value):
    b = value.encode()
    return srt.srt_setsockflag(sock, opt, ctypes.c_char_p(b), len(b))


def get_streamid(sock):
    buf = ctypes.create_string_buffer(600)
    n = ctypes.c_int(600)
    if srt.srt_getsockflag(sock, SRTO_STREAMID, buf, ctypes.byref(n)) < 0:
        return ""
    return buf.raw[:n.value].decode(errors="replace")


def peer_str(addr_ptr):
    if not addr_ptr:
        return "?"
    raw = ctypes.string_at(addr_ptr, 28)
    family = struct.unpack_from("<H", raw)[0]
    port = struct.unpack_from(">H", raw, 2)[0]
    if family == socket.AF_INET:
        return f"{socket.inet_ntop(socket.AF_INET, raw[4:8])}:{port}"
    if family == socket.AF_INET6:
        return f"[{socket.inet_ntop(socket.AF_INET6, raw[8:24])}]:{port}"
    return "?"


# --------------------------------------------------------------------------- config / stream ids

class Routes:
    """streamid -> (channel, variant, multicast group, muxrate, passphrase), from channels.json."""

    def __init__(self):
        self.lock = threading.Lock()
        self.mtime = None
        self.cfg = {}
        self.reload()

    def reload(self):
        try:
            m = os.path.getmtime(CONFIG)
            if m == self.mtime:
                return
            with open(CONFIG, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            with self.lock:
                self.cfg, self.mtime = cfg, m
        except Exception as e:  # keep the last good config
            log(f"config error (keeping previous): {e}")

    @property
    def srt_cfg(self):
        s = dict(self.cfg.get("srt", {}))
        s.setdefault("latency_ms", self.cfg.get("srt_latency_ms", 200))
        s.setdefault("passphrase", self.cfg.get("srt_passphrase", ""))
        return s

    def resolve(self, streamid):
        sid = (streamid or "").strip()
        if sid.startswith("#!::"):
            kv = dict(p.split("=", 1) for p in sid[4:].split(",") if "=" in p)
            sid = kv.get("r", "")
        for prefix in ("read:", "live/"):
            if sid.lower().startswith(prefix):
                sid = sid[len(prefix):]
        sid = sid.strip("/").lower()
        variant = "srt"
        for suffix in ("/mp2", ".mp2", ":mp2"):
            if sid.endswith(suffix):
                sid, variant = sid[:-len(suffix)], "mp2"
        with self.lock:
            cfg = self.cfg
        m = cfg.get("multiplexes", {}).get(sid)
        if m and m.get("enabled", True) and variant == "srt":
            chans = cfg.get("channels", {})
            mp2 = m.get("variant", "mp2") == "mp2"
            rate = int(m.get("muxrate") or sum(
                int(chans[k].get("http_muxrate", chans[k]["muxrate"]) if mp2 else chans[k]["muxrate"])
                for k in m["channels"] if k in chans))
            return {"channel": sid, "variant": "mux", "group": m["mcast"], "muxrate": rate,
                    "passphrase": m.get("srt_passphrase", self.srt_cfg.get("passphrase", "")),
                    "name": m.get("name", sid)}
        c = cfg.get("channels", {}).get(sid)
        if not c or not c.get("enabled", True):
            return None
        http_on = cfg.get("http", {}).get("enabled", True) and c.get("http_mcast")
        if c.get("audio_tracks", cfg.get("audio_tracks")):
            # one combined feed (MP2 + AC-3 + AAC ...): both ids give the same stream
            group, rate = (c["http_mcast"] if http_on else c["udp_mcast"]), int(c["muxrate"])
        elif variant == "mp2":
            if not http_on:
                return None
            group, rate = c["http_mcast"], int(c.get("http_muxrate", c["muxrate"]))
        else:
            group, rate = c["udp_mcast"], int(c["muxrate"])
        pw = c.get("srt_passphrase", self.srt_cfg.get("passphrase", ""))
        return {"channel": sid, "variant": variant, "group": group, "muxrate": rate, "passphrase": pw,
                "name": c.get("service_name", sid)}


# --------------------------------------------------------------------------- fan-out

class Client:
    def __init__(self, sock, peer, streamid, route):
        self.sock, self.peer, self.streamid, self.route = sock, peer, streamid, route
        self.since = time.time()
        self.full_drops = 0
        self.alive = True


class Fanout(threading.Thread):
    """One loopback multicast group -> all SRT clients that asked for it."""

    def __init__(self, server, group):
        super().__init__(daemon=True, name=f"fanout-{group}")
        self.server, self.group = server, group
        self.clients = []
        self.lock = threading.Lock()

    def add(self, client):
        with self.lock:
            self.clients.append(client)

    def run(self):
        host, port = self.group.rsplit(":", 1)
        us = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        us.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        us.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        us.bind((host, int(port)))
        us.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                      socket.inet_aton(host) + socket.inet_aton("127.0.0.1"))
        us.settimeout(1.0)
        buf = bytearray(1500)
        cbuf = (ctypes.c_char * 1500).from_buffer(buf)
        log(f"joined {self.group}")
        try:
            while True:
                with self.lock:
                    clients = [c for c in self.clients if c.alive]
                    self.clients = clients
                    if not clients:
                        break
                try:
                    n = us.recv_into(buf)
                except socket.timeout:
                    continue
                for c in clients:
                    if srt.srt_sendmsg2(c.sock, cbuf, n, None) < 0:
                        if srt.srt_getlasterror(None) == SRT_EASYNCSND:
                            c.full_drops += 1          # this client is too slow: drop for it only
                        else:
                            self.server.drop(c, last_error())
        finally:
            us.close()
            self.server.fanout_done(self)
            log(f"left {self.group}")


class Server:
    def __init__(self):
        self.routes = Routes()
        self.lock = threading.Lock()
        self.fanouts = {}
        self.clients = []
        self.cb = LISTEN_CB(self.on_listen)  # keep a reference

    # called by libsrt during the handshake, before accept()
    def on_listen(self, opaque, ns, hsversion, peeraddr, streamid):
        try:
            self.routes.reload()
            sid = (streamid or b"").decode(errors="replace")
            route = self.routes.resolve(sid)
            peer = peer_str(peeraddr)
            if route is None:
                log(f"reject {peer}: unknown streamid {sid!r}")
                srt.srt_setrejectreason(ns, REJ_NOTFOUND)
                return -1
            maxc = int(self.routes.srt_cfg.get("max_clients", 50))
            with self.lock:
                n = len(self.clients)
            if n >= maxc:
                log(f"reject {peer}: server full ({n}/{maxc})")
                srt.srt_setrejectreason(ns, REJ_OVERLOAD)
                return -1
            if route["passphrase"]:
                set_str(ns, SRTO_PASSPHRASE, route["passphrase"])
                set_int(ns, SRTO_PBKEYLEN, 16)
            return 0
        except Exception as e:
            log(f"listen callback error: {e}")
            return -1

    def drop(self, client, reason=""):
        if not client.alive:
            return
        client.alive = False
        srt.srt_close(client.sock)
        with self.lock:
            if client in self.clients:
                self.clients.remove(client)
        log(f"disconnected {client.peer} ({client.streamid}) after {int(time.time() - client.since)} s"
            + (f": {reason}" if reason else ""))

    def fanout_done(self, fo):
        with self.lock:
            if self.fanouts.get(fo.group) is fo:
                del self.fanouts[fo.group]
            orphans = [c for c in fo.clients if c.alive]
        for c in orphans:  # raced with the thread exiting: start a new one
            self.attach(c)

    def attach(self, client):
        with self.lock:
            fo = self.fanouts.get(client.route["group"])
            if fo is None or not fo.is_alive():
                fo = Fanout(self, client.route["group"])
                self.fanouts[client.route["group"]] = fo
                fo.add(client)
                fo.start()
            else:
                fo.add(client)

    def status_loop(self, path):
        st = (ctypes.c_char * 4096)()
        stats = Stats.from_buffer(st)
        while True:
            time.sleep(2)
            with self.lock:
                clients = list(self.clients)
            rows = []
            for c in clients:
                if srt.srt_getsockstate(c.sock) != SRTS_CONNECTED:
                    self.drop(c, "connection closed")
                    continue
                srt.srt_bstats(c.sock, st, 0)
                rows.append({
                    "peer": c.peer, "streamid": c.streamid, "channel": c.route["channel"],
                    "variant": c.route["variant"], "connected_since": int(c.since),
                    "mbps": round(stats.mbpsSendRate, 2), "rtt_ms": round(stats.msRTT, 1),
                    "retransmitted": stats.pktRetransTotal, "lost": stats.pktSndLossTotal,
                    "dropped_late": stats.pktSndDropTotal, "dropped_slow": c.full_drops,
                    "bytes_sent": stats.byteSentTotal,
                })
            data = json.dumps({"updated": int(time.time()), "port": self.port, "clients": rows}, indent=1)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                f.write(data)
            os.replace(tmp, path)

    def run(self):
        cfg = self.routes.srt_cfg
        self.port = int(cfg.get("shared_port") or 0)
        if not self.port:
            raise SystemExit("srt.shared_port is not set in channels.json")
        srt.srt_startup()
        lsn = srt.srt_create_socket()
        set_int(lsn, SRTO_LATENCY, int(cfg.get("latency_ms", 200)))
        set_int(lsn, SRTO_PAYLOADSIZE, 1316)
        addr = struct.pack("<H", socket.AF_INET) + struct.pack(">H", self.port) + bytes(12)
        if srt.srt_bind(lsn, addr, len(addr)) < 0:
            raise SystemExit(f"cannot bind UDP port {self.port}: {last_error()}")
        srt.srt_listen_callback(lsn, self.cb, None)
        if srt.srt_listen(lsn, 64) < 0:
            raise SystemExit(f"listen failed: {last_error()}")
        runtime = self.routes.cfg.get("runtime_dir", "/run/lulzycast-ts")
        os.makedirs(runtime, exist_ok=True)
        threading.Thread(target=self.status_loop, args=(os.path.join(runtime, "srt_clients.json"),),
                         daemon=True).start()
        log(f"SRT shared port {self.port} listening (latency {cfg.get('latency_ms', 200)} ms, "
            f"max {cfg.get('max_clients', 50)} clients)")
        while True:
            addrbuf = ctypes.create_string_buffer(128)
            alen = ctypes.c_int(128)
            sock = srt.srt_accept(lsn, addrbuf, ctypes.byref(alen))
            if sock < 0:
                log(f"accept failed: {last_error()}")
                time.sleep(0.5)
                continue
            sid = get_streamid(sock)
            route = self.routes.resolve(sid)
            peer = peer_str(ctypes.addressof(addrbuf))
            if route is None:  # config changed between handshake and accept
                srt.srt_close(sock)
                continue
            set_int(sock, SRTO_SNDSYN, 0)                       # never block the fan-out
            set_int64(sock, SRTO_INPUTBW, route["muxrate"] // 8)
            set_int(sock, SRTO_OHEADBW, 25)
            set_int64(sock, SRTO_MAXBW, 0)                      # = input rate + 25 % for retransmissions
            client = Client(sock, peer, sid, route)
            with self.lock:
                self.clients.append(client)
            log(f"connected {peer} streamid={sid!r} -> {route['name']} ({route['variant']}, {route['group']})")
            self.attach(client)


if __name__ == "__main__":
    Server().run()
