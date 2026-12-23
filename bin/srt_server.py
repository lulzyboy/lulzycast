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

Geoblocking: a stream with "geoblock": true (or, when it's left out, with
"srt": {"geoblock": true}) only lets in viewers from its "geo_countries", or
the Access tab's countries when it has none; the Access tab's whitelisted IPs
always get in. Others are refused in the handshake (1403). The country comes
from the GeoIP2 database ("geoip_db", default GeoLite2-Country) through the
python3-maxminddb package; without them geoblocked streams refuse everyone
except whitelisted IPs. Config, access list and database are re-read live.

A geoblocked channel's own SRT port (srt_port, normally its own listener) is
served here too while it's geoblocked, so it's checked the same way: this
server opens the port once the channel's own listener has let go of it (apply
stops that one) and closes it again when the channel is no longer geoblocked.
Any streamid is accepted there, as on the channel's own listener.

Each channel's loopback multicast is joined only while it has clients and is
fanned out to all of them (non-blocking sends: a slow client loses its own
packets, never the others'). Connected clients and their SRT statistics are
written to <runtime_dir>/srt_clients.json every 2 s (`lulzycastctl clients`).
Uses libsrt (installed with TSDuck) through ctypes; no extra dependencies.
"""

import ctypes
import ctypes.util
import glob
import ipaddress
import json
import os
import socket
import struct
import sys
import threading
import time

CONFIG = os.environ.get("LULZYCAST_CONFIG", "/etc/lulzycast/channels.json")
ACCESS = os.environ.get("LULZYCAST_ACCESS", os.path.join(os.path.dirname(CONFIG), "access.json"))
GEOIP_DB = "/usr/share/GeoIP/GeoLite2-Country.mmdb"

# srt.h (libsrt 1.5)
SRTO_SNDSYN, SRTO_MAXBW, SRTO_LATENCY, SRTO_INPUTBW, SRTO_OHEADBW = 1, 16, 23, 24, 25
SRTO_PASSPHRASE, SRTO_PBKEYLEN, SRTO_STREAMID, SRTO_PAYLOADSIZE = 26, 27, 46, 49
SRT_EASYNCSND = 6001
SRTS_CONNECTED = 5
REJ_NOTFOUND, REJ_OVERLOAD, REJ_FORBIDDEN = 1404, 1402, 1403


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


# --------------------------------------------------------------------------- geoblocking

def geo_rule(s, global_on):
    """None = open to everyone, [] = the Access tab's countries, [codes] = these countries
    (same rule as the ctl's geo_rule)."""
    on = s.get("geoblock", global_on)
    return list(s.get("geo_countries") or []) if on else None


class Geo:
    """Country of an IP (GeoIP2 database) and the Access tab's list, both re-read on change."""

    def __init__(self):
        self.lock = threading.Lock()
        self.db, self.db_key = None, None
        self.access, self.access_mtime = {"countries": [], "nets": []}, None
        self.warned = set()

    def warn(self, msg):
        if msg not in self.warned:
            self.warned.add(msg)
            log(msg)

    def _access(self):
        try:
            m = os.path.getmtime(ACCESS)
        except OSError:
            m = None
        if m != self.access_mtime:
            a = {"countries": [], "nets": []}
            if m is not None:
                try:
                    with open(ACCESS, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    a["countries"] = [str(c).upper() for c in raw.get("countries", [])]
                    a["nets"] = [ipaddress.ip_network(e["ip"], strict=False) for e in raw.get("ips", [])]
                except Exception as e:
                    self.warn(f"geoblock: cannot read {ACCESS}: {e}")
            self.access, self.access_mtime = a, m
        return self.access

    def country(self, ip, path):
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            self.warn(f"geoblock: no GeoIP database at {path}: geoblocked streams refuse everyone not whitelisted")
            return None
        if key != self.db_key:
            try:
                import maxminddb
                self.db = maxminddb.open_database(path)
                self.db_key = key
            except ImportError:
                self.warn("geoblock: python3-maxminddb is not installed: geoblocked streams refuse everyone not whitelisted")
                return None
            except Exception as e:
                self.warn(f"geoblock: cannot open {path}: {e}")
                return None
        try:
            rec = self.db.get(ip) or {}
        except Exception:
            return None
        return ((rec.get("country") or rec.get("registered_country") or {}).get("iso_code"))

    def check(self, rule, ip, path):
        """(allowed, country) for a viewer of a stream with this geo rule."""
        if rule is None:
            return True, None
        with self.lock:
            a = self._access()
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                return False, None
            if any(addr in n for n in a["nets"]):
                return True, "whitelisted"
            cc = self.country(ip, path)
        return (cc is not None and cc in (rule or a["countries"])), cc


def takeover_ports(cfg):
    """{srt_port: channel} for the channels whose own SRT port this server serves: always-on
    channels with per-channel ports that are geoblocked for SRT (same rule as the ctl)."""
    srt_c = cfg.get("srt", {})
    if not srt_c.get("enabled", True) or not srt_c.get("per_channel_ports", True):
        return {}
    out = {}
    for ch, c in cfg.get("channels", {}).items():
        if c.get("enabled", True) and not c.get("on_demand") and c.get("srt_port") \
                and geo_rule(c, bool(srt_c.get("geoblock"))) is not None:
            out[int(c["srt_port"])] = ch
    return out


def peer_ip(peer):
    """'1.2.3.4:5000' / '[::1]:5000' -> the address."""
    host = peer.rsplit(":", 1)[0]
    return host[1:-1] if host.startswith("[") else host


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
                    "name": m.get("name", sid), "geo": geo_rule(m, bool(self.srt_cfg.get("geoblock")))}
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
                "name": c.get("service_name", sid), "geo": geo_rule(c, bool(self.srt_cfg.get("geoblock")))}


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
        self.geo = Geo()
        self.lock = threading.Lock()
        self.extra = {}            # srt_port -> {"channel", "lsn"}: geoblocked channels' own ports
        self.busy_logged = set()
        self.fanouts = {}
        self.clients = []
        self.cb = LISTEN_CB(self.on_listen)  # keep a reference

    # called by libsrt during the handshake, before accept()
    def on_listen(self, opaque, ns, hsversion, peeraddr, streamid):
        try:
            self.routes.reload()
            sid = (streamid or b"").decode(errors="replace")
            fixed = self.extra.get(opaque) if opaque else None   # a channel's own port: its channel
            route = self.routes.resolve(fixed["channel"] if fixed else sid)
            peer = peer_str(peeraddr)
            if route is None:
                log(f"reject {peer}: unknown streamid {sid!r}")
                srt.srt_setrejectreason(ns, REJ_NOTFOUND)
                return -1
            if route["geo"] is not None:
                ok, cc = self.geo.check(route["geo"], peer_ip(peer), self.routes.cfg.get("geoip_db") or GEOIP_DB)
                if not ok:
                    log(f"reject {peer}: {route['channel']} is not available in {cc or 'an unknown country'} (geoblock)")
                    srt.srt_setrejectreason(ns, REJ_FORBIDDEN)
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

    def listener(self, port, latency, opaque=None):
        """Bound + listening SRT socket on UDP <port>, or None (port busy)."""
        lsn = srt.srt_create_socket()
        set_int(lsn, SRTO_LATENCY, int(latency))
        set_int(lsn, SRTO_PAYLOADSIZE, 1316)
        addr = struct.pack("<H", socket.AF_INET) + struct.pack(">H", port) + bytes(12)
        if srt.srt_bind(lsn, addr, len(addr)) < 0:
            err = last_error()
            srt.srt_close(lsn)
            return None, err
        srt.srt_listen_callback(lsn, self.cb, opaque)
        if srt.srt_listen(lsn, 64) < 0:
            err = last_error()
            srt.srt_close(lsn)
            return None, err
        return lsn, None

    def manage_loop(self):
        """Open/close the geoblocked channels' own ports as the config changes (every 2 s)."""
        while True:
            try:
                self.routes.reload()
                with self.routes.lock:
                    cfg = self.routes.cfg
                want = takeover_ports(cfg)
                for port, e in list(self.extra.items()):
                    if want.get(port) != e["channel"]:
                        self.extra.pop(port, None)
                        srt.srt_close(e["lsn"])
                        log(f"port {port} ({e['channel']}) handed back: no longer geoblocked")
                for port, ch in want.items():
                    if port in self.extra:
                        continue
                    c = cfg["channels"][ch]
                    lat = c.get("srt_latency_ms", self.routes.srt_cfg.get("latency_ms", 200))
                    self.extra[port] = {"channel": ch, "lsn": None}   # before listen: the callback looks it up
                    lsn, err = self.listener(port, lat, port)
                    if lsn is None:
                        self.extra.pop(port, None)
                        if port not in self.busy_logged:
                            self.busy_logged.add(port)
                            log(f"port {port} ({ch}) is geoblocked but still busy ({err}); retrying until its own listener stops")
                        continue
                    self.busy_logged.discard(port)
                    self.extra[port]["lsn"] = lsn
                    log(f"port {port} ({ch}) taken over: geoblocked, viewers checked here")
                    threading.Thread(target=self.accept_loop, args=(lsn, port), daemon=True).start()
            except Exception as e:
                log(f"port manager error: {e}")
            time.sleep(2)

    def accept_loop(self, lsn, port=None):
        while True:
            addrbuf = ctypes.create_string_buffer(128)
            alen = ctypes.c_int(128)
            sock = srt.srt_accept(lsn, addrbuf, ctypes.byref(alen))
            if sock < 0:
                if port is not None and (self.extra.get(port) or {}).get("lsn") != lsn:
                    return            # port handed back
                log(f"accept failed: {last_error()}")
                time.sleep(0.5)
                continue
            fixed = self.extra.get(port) if port is not None else None
            sid = get_streamid(sock)
            route = self.routes.resolve(fixed["channel"] if fixed else sid)
            peer = peer_str(ctypes.addressof(addrbuf))
            if route is None:  # config changed between handshake and accept
                srt.srt_close(sock)
                continue
            if fixed:
                sid = f"port {port}" + (f" ({sid})" if sid else "")
            set_int(sock, SRTO_SNDSYN, 0)                       # never block the fan-out
            set_int64(sock, SRTO_INPUTBW, route["muxrate"] // 8)
            set_int(sock, SRTO_OHEADBW, 25)
            set_int64(sock, SRTO_MAXBW, 0)                      # = input rate + 25 % for retransmissions
            client = Client(sock, peer, sid, route)
            with self.lock:
                self.clients.append(client)
            log(f"connected {peer} streamid={sid!r} -> {route['name']} ({route['variant']}, {route['group']})")
            self.attach(client)

    def run(self):
        cfg = self.routes.srt_cfg
        self.port = int(cfg.get("shared_port") or 0)
        with self.routes.lock:
            full = self.routes.cfg
        if not self.port and not takeover_ports(full):
            raise SystemExit("srt.shared_port is not set in channels.json (and no geoblocked channel ports)")
        srt.srt_startup()
        runtime = full.get("runtime_dir", "/run/lulzycast-ts")
        os.makedirs(runtime, exist_ok=True)
        threading.Thread(target=self.status_loop, args=(os.path.join(runtime, "srt_clients.json"),),
                         daemon=True).start()
        threading.Thread(target=self.manage_loop, daemon=True).start()
        if not self.port:
            log("no shared port: serving geoblocked channels' own ports only")
            while True:
                time.sleep(3600)
        lsn, err = self.listener(self.port, int(cfg.get("latency_ms", 200)))
        if lsn is None:
            raise SystemExit(f"cannot listen on UDP port {self.port}: {err}")
        log(f"SRT shared port {self.port} listening (latency {cfg.get('latency_ms', 200)} ms, "
            f"max {cfg.get('max_clients', 50)} clients)")
        self.accept_loop(lsn)

if __name__ == "__main__":
    Server().run()
