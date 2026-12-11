#!/usr/bin/env python3
"""
matchserver.py - matchmaking + relay for netbridge.py (--server mode), over UDP and TCP.

Every bridge only makes OUTGOING connections to this server, so no player opens or forwards a
port. A bridge whose console is in the game's link screen sends QUEUE <game key>; the server
pairs it with the oldest bridge waiting on the same key and from then on forwards the pair's
datagrams to each other unchanged. The server never parses game traffic, so one server serves
every game and every bridge mode (framed / hdlc / raw).

  PS1 A -- bridge A --UDP or TCP-->  matchserver  <--UDP or TCP-- bridge B -- PS1 B
                                     (queue per game, then relay)

The same port is served over UDP and TCP; a UDP bridge can be paired with a TCP bridge. TCP is
the fallback for networks that block UDP (it adds head-of-line blocking on loss).

IPv6 and IPv4: the default bind [::] is dual-stack, one socket per transport that takes IPv6
clients and IPv4 clients (seen as ::ffff:a.b.c.d). The relay works at the application level,
so an IPv6 bridge is paired with an IPv4 bridge like any other pair. Bind 0.0.0.0 for IPv4 only.

Messages are the bridge's datagrams: "PD" ver kind payload. Over TCP each one is preceded by its
length (2 bytes, big endian). Control payloads:

  bridge -> server   QUEUE  nonce:4 token:8 keylen:1 key   in the link screen, every second
                     KEEP   nonce:4 token:8                liveness while paired
                     LEAVE  nonce:4 token:8                console left multiplayer / bridge exits
  server -> bridge   CHALLENGE token:8                     prove you receive at your address
                     WAIT   waiting:1                      queued; waiting = bridges in the queue
                     MATCH  peer_nonce:4 role:1            paired (role 0 = first in queue)
                     UNMATCH                               the peer left or went silent
                     KEEP                                  answer to KEEP

Security (see also --help):
  * Registration needs a cookie: the first QUEUE of an unknown nonce is answered with CHALLENGE,
    an HMAC of the sender's address under a per-run secret. Only a sender that really receives
    at that address can register (no spoofed-source clients), and no reply is larger than the
    request that caused it (no amplification).
  * The cookie becomes the client's secret token. KEEP / LEAVE / address changes (NAT rebinding,
    TCP reconnect) need it, so knowing a nonce is not enough to hijack or kick a client.
  * Limits: total clients, clients and TCP connections per IP, control messages per IP, relayed
    packets and bytes per client, message size, TCP registration timeout, TCP output buffer.
    For IPv6 "per IP" means per /64, the block one subscriber gets, so changing the interface
    address does not escape the limits.
  * Game keys are validated against a strict pattern; nothing from the network is evaluated.
  * Run it as an unprivileged user; it needs no root and writes nothing to disk.

Usage:
  python matchserver.py [--bind [::]:51134] [--no-udp | --no-tcp]
Requires only the Python 3.8+ standard library.
"""
import argparse
import hashlib
import hmac
import ipaddress
import os
import re
import selectors
import socket
import struct
import sys
import time

MAGIC = b"PD"
VER = 1
# data kinds, forwarded verbatim between paired bridges
K_FRAME, K_RAW, K_CTRL, K_KEEP = 1, 2, 3, 4
DATA_KINDS = (K_FRAME, K_RAW, K_CTRL)
# matchmaking kinds
K_QUEUE, K_WAIT, K_MATCH, K_UNMATCH, K_LEAVE, K_CHALLENGE = 5, 6, 7, 8, 9, 10

TOKEN_LEN = 8
MAXDG = 1400                # largest message accepted (game datagrams are < 300 bytes)
KEY_RE = re.compile(r"[a-z0-9_.-]{1,24}/(framed|raw|hdlc)/[0-9]{1,3}")
MAX_IP_BUCKETS = 65536      # tracked source IPs for control rate limiting
TCP_WBUF_MAX = 64 * 1024    # a TCP reader slower than this is disconnected


def unmap(host):
    """'::ffff:1.2.3.4' (an IPv4 client on a dual-stack socket) -> '1.2.3.4'."""
    if host.startswith("::ffff:") and "." in host:
        return host[7:]
    return host


def fmt(addr):
    """Printable address: 1.2.3.4:5 or [2001:db8::1]:5."""
    h = unmap(addr[0])
    return ("[%s]:%d" if ":" in h else "%s:%d") % (h, addr[1])


def ip_key(addr):
    """What the per-IP limits count: the IPv4 address, or the IPv6 /64."""
    h = unmap(addr[0].split("%")[0])
    if ":" in h:
        try:
            return str(ipaddress.IPv6Network(h + "/64", strict=False))
        except ValueError:
            return h
    return h


def log(msg):
    sys.stderr.write(time.strftime("%H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


class Bucket:
    """Token bucket: rate per second, burst capacity."""
    __slots__ = ("rate", "burst", "tokens", "last")

    def __init__(self, rate, burst, now):
        self.rate, self.burst, self.tokens, self.last = rate, burst, burst, now

    def take(self, now, n=1.0):
        self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False


class TcpConn:
    __slots__ = ("sock", "addr", "rbuf", "wbuf", "opened", "client", "closed", "writing")

    def __init__(self, sock, addr, now):
        self.sock, self.addr = sock, addr
        self.rbuf, self.wbuf = bytearray(), bytearray()
        self.opened = now
        self.client = None
        self.closed = False
        self.writing = False


class Client:
    __slots__ = ("nonce", "token", "ep", "ip", "key", "peer", "seen", "since", "fwd", "role",
                 "pkts", "bytes", "limited")

    def __init__(self, nonce, token, key, now, pps, bps):
        self.nonce, self.token, self.key = nonce, token, key
        self.ep = None          # UDP address tuple, or TcpConn
        self.ip = None
        self.peer = None        # paired Client
        self.seen = now
        self.since = now        # queued at / paired at
        self.fwd = 0            # datagrams relayed from this client
        self.role = 0           # 0 = waited in the queue, 1 = arrived second
        self.pkts = Bucket(pps, pps * 2, now)
        self.bytes = Bucket(bps, bps * 2, now)
        self.limited = 0        # relayed datagrams dropped by the rate limit

    def name(self):
        if isinstance(self.ep, TcpConn):
            where = "tcp:" + fmt(self.ep.addr)
        elif self.ep:
            where = "udp:" + fmt(self.ep)
        else:
            where = "disconnected"
        return "%08x@%s" % (self.nonce, where)


def ep_addr(ep):
    return ep.addr if isinstance(ep, TcpConn) else ep


class MatchServer:
    def __init__(self, a):
        self.a = a
        self.secret = os.urandom(32)    # cookies and tokens die with the process
        self.sel = selectors.DefaultSelector()
        self.udp = self.tcp = None
        host, port = a.bind
        if ":" in host and not socket.has_ipv6:
            log("this system has no IPv6: serving IPv4 only")
            host = "0.0.0.0"
        self.family = socket.AF_INET6 if ":" in host else socket.AF_INET
        if not a.no_udp:
            self.udp = self.listen_socket(socket.SOCK_DGRAM, host, port)
            self.udp.setblocking(False)
            self.sel.register(self.udp, selectors.EVENT_READ, "udp")
        if not a.no_tcp:
            self.tcp = self.listen_socket(socket.SOCK_STREAM, host, port)
            self.tcp.listen(128)
            self.tcp.setblocking(False)
            self.sel.register(self.tcp, selectors.EVENT_READ, "listen")
        self.by_nonce = {}      # nonce -> Client
        self.by_udp = {}        # UDP addr -> Client
        self.conns = set()      # open TcpConn
        self.ip_clients = {}    # ip -> registered clients
        self.ip_conns = {}      # ip -> open TCP connections
        self.ip_buckets = {}    # ip -> Bucket for control messages
        self.queues = {}        # key -> [Client] in arrival order
        self.matches = 0
        self.cnt = dict(bad=0, ctl_limited=0, rejected=0, relay_limited=0, tcp_closed=0)
        self.last_full_log = 0.0
        stack = "IPv4 only"
        if self.family == socket.AF_INET6:
            stack = "IPv6 only" if a.ipv6_only else "IPv6 + IPv4 (dual-stack)"
        log("matchserver on %s (%s, %s), silence timeout %.0fs, max %d clients, %d per IP"
            % (fmt((host, port)), "+".join(t for t, s in (("udp", self.udp), ("tcp", self.tcp)) if s),
               stack, a.timeout, a.max_clients, a.max_per_ip))

    def listen_socket(self, kind, host, port):
        s = socket.socket(self.family, kind)
        if kind == socket.SOCK_STREAM:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if self.family == socket.AF_INET6:
            # 0 = also accept IPv4 (as ::ffff:a.b.c.d) on the same socket
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1 if self.a.ipv6_only else 0)
        s.bind((host, port))
        return s

    # ------------------------------------------------------------------ sending
    def send(self, ep, kind, payload=b""):
        self.send_dg(ep, MAGIC + bytes((VER, kind)) + payload)

    def send_dg(self, ep, dg):
        if ep is None:
            return
        if isinstance(ep, TcpConn):
            self.tcp_write(ep, struct.pack(">H", len(dg)) + dg)
        else:
            try:
                self.udp.sendto(dg, ep)
            except OSError:
                pass

    def tcp_write(self, conn, data):
        if conn.closed:
            return
        if len(conn.wbuf) + len(data) > TCP_WBUF_MAX:
            self.close_conn(conn, "output buffer full (reader too slow)")
            return
        conn.wbuf += data
        self.tcp_flush(conn)

    def tcp_flush(self, conn):
        try:
            while conn.wbuf:
                n = conn.sock.send(conn.wbuf)
                if n <= 0:
                    break
                del conn.wbuf[:n]
        except (BlockingIOError, InterruptedError):
            pass
        except OSError:
            self.close_conn(conn, "send error")
            return
        want = selectors.EVENT_READ | (selectors.EVENT_WRITE if conn.wbuf else 0)
        if conn.writing != bool(conn.wbuf):
            conn.writing = bool(conn.wbuf)
            self.sel.modify(conn.sock, want, conn)

    # ------------------------------------------------------------------ bookkeeping
    def cookie(self, ep, nonce):
        addr = ep_addr(ep)
        ip, port = addr[0], addr[1]
        tag = b"t" if isinstance(ep, TcpConn) else b"u"
        msg = tag + ip.encode() + b"|" + str(port).encode() + b"|" + struct.pack(">I", nonce)
        return hmac.new(self.secret, msg, hashlib.sha256).digest()[:TOKEN_LEN]

    def bind(self, c, ep):
        """Attach client c to endpoint ep (first bind, NAT rebinding or TCP reconnect)."""
        old = c.ep
        if old is ep or (old is not None and not isinstance(old, TcpConn)
                         and not isinstance(ep, TcpConn) and old == ep):
            return
        if old is not None:
            log("%s -> %s%s (rebound)" % (c.name(), "tcp:" if isinstance(ep, TcpConn) else "udp:",
                                          fmt(ep_addr(ep))))
        self.unbind(c)
        if isinstance(ep, TcpConn):
            if ep.client is not None and ep.client is not c:
                self.drop(ep.client, "replaced on its connection")
            ep.client = c
        else:
            other = self.by_udp.get(ep)
            if other is not None and other is not c:
                self.drop(other, "replaced on its address")
            self.by_udp[ep] = c
        c.ep = ep
        c.ip = ip_key(ep_addr(ep))
        self.ip_clients[c.ip] = self.ip_clients.get(c.ip, 0) + 1

    def unbind(self, c):
        ep = c.ep
        if ep is None:
            return
        if isinstance(ep, TcpConn):
            if ep.client is c:
                ep.client = None
                if not ep.closed:
                    self.close_conn(ep, "client moved")
        elif self.by_udp.get(ep) is c:
            del self.by_udp[ep]
        n = self.ip_clients.get(c.ip, 1) - 1
        if n > 0:
            self.ip_clients[c.ip] = n
        else:
            self.ip_clients.pop(c.ip, None)
        c.ep = None

    def dequeue(self, c):
        q = self.queues.get(c.key)
        if q and c in q:
            q.remove(c)
            if not q:
                del self.queues[c.key]

    def unpair(self, c, why):
        p = c.peer
        if not p:
            return
        c.peer = p.peer = None
        log("unpair %s <-> %s [%s] (%s, %.0fs, %d/%d relayed, %d/%d rate-limited)"
            % (c.name(), p.name(), c.key, why, time.monotonic() - c.since, c.fwd, p.fwd,
               c.limited, p.limited))
        self.send(p.ep, K_UNMATCH)
        self.send(c.ep, K_UNMATCH)

    def drop(self, c, why):
        if self.by_nonce.get(c.nonce) is not c:
            return
        self.unpair(c, why)
        self.dequeue(c)
        del self.by_nonce[c.nonce]
        self.unbind(c)
        log("drop %08x (%s)" % (c.nonce, why))

    def close_conn(self, conn, why):
        if conn.closed:
            return
        conn.closed = True
        try:
            self.sel.unregister(conn.sock)
        except (KeyError, ValueError):
            pass
        try:
            conn.sock.close()
        except OSError:
            pass
        self.conns.discard(conn)
        ip = ip_key(conn.addr)
        n = self.ip_conns.get(ip, 1) - 1
        if n > 0:
            self.ip_conns[ip] = n
        else:
            self.ip_conns.pop(ip, None)
        self.cnt["tcp_closed"] += 1
        c = conn.client
        if c is not None:
            # keep the client until its silence timeout: the bridge may reconnect and rebind
            conn.client = None
            if c.ep is conn:
                n = self.ip_clients.get(c.ip, 1) - 1
                if n > 0:
                    self.ip_clients[c.ip] = n
                else:
                    self.ip_clients.pop(c.ip, None)
                c.ep = None
            log("%08x lost its TCP connection (%s)" % (c.nonce, why))

    def ip_allows_control(self, ip, now):
        b = self.ip_buckets.get(ip)
        if b is None:
            if len(self.ip_buckets) >= MAX_IP_BUCKETS:
                self.prune_buckets(now)
                if len(self.ip_buckets) >= MAX_IP_BUCKETS:
                    return False
            b = self.ip_buckets[ip] = Bucket(self.a.ctl_rate, self.a.ctl_rate * 2, now)
        return b.take(now)

    def prune_buckets(self, now):
        for ip, b in list(self.ip_buckets.items()):
            if now - b.last > 60:
                del self.ip_buckets[ip]

    # ------------------------------------------------------------------ requests
    def handle(self, dg, ep, now):
        if len(dg) < 4 or len(dg) > MAXDG or dg[:2] != MAGIC or dg[2] != VER:
            self.cnt["bad"] += 1
            return
        kind, body = dg[3], dg[4:]
        if kind in DATA_KINDS:
            c = ep.client if isinstance(ep, TcpConn) else self.by_udp.get(ep)
            if c is None or c.peer is None:
                return
            c.seen = now
            if not (c.pkts.take(now) and c.bytes.take(now, len(dg))):
                c.limited += 1
                self.cnt["relay_limited"] += 1
                return
            c.fwd += 1
            self.send_dg(c.peer.ep, dg)
            return
        if not self.ip_allows_control(ip_key(ep_addr(ep)), now):
            self.cnt["ctl_limited"] += 1
            return
        if len(body) < 4 + TOKEN_LEN:
            self.cnt["bad"] += 1
            return
        nonce = struct.unpack(">I", body[:4])[0]
        token = bytes(body[4:4 + TOKEN_LEN])
        rest = body[4 + TOKEN_LEN:]
        if kind == K_QUEUE:
            if not rest or rest[0] == 0 or len(rest) < 1 + rest[0]:
                self.cnt["bad"] += 1
                return
            try:
                key = rest[1:1 + rest[0]].decode("ascii")
            except UnicodeDecodeError:
                key = ""
            if not KEY_RE.fullmatch(key):
                self.cnt["bad"] += 1
                return
            self.on_queue(ep, nonce, token, key, now)
        elif kind == K_KEEP:
            c = self.by_nonce.get(nonce)
            if c is None:
                self.send(ep, K_UNMATCH)        # unknown (server restart / timeout): re-queue
            elif hmac.compare_digest(token, c.token):
                self.bind(c, ep)
                c.seen = now
                self.send(ep, K_KEEP if c.peer else K_UNMATCH)
        elif kind == K_LEAVE:
            c = self.by_nonce.get(nonce)
            if c is not None and hmac.compare_digest(token, c.token):
                self.drop(c, "left")
        else:
            self.cnt["bad"] += 1

    def on_queue(self, ep, nonce, token, key, now):
        c = self.by_nonce.get(nonce)
        if c is not None:
            if not hmac.compare_digest(token, c.token):
                return                          # someone else using this nonce: ignore
            self.bind(c, ep)                    # NAT rebinding / TCP reconnect
        else:
            expected = self.cookie(ep, nonce)
            if not hmac.compare_digest(token, expected):
                self.send(ep, K_CHALLENGE, expected)
                return
            ip = ip_key(ep_addr(ep))
            if len(self.by_nonce) >= self.a.max_clients or \
                    self.ip_clients.get(ip, 0) >= self.a.max_per_ip:
                self.cnt["rejected"] += 1
                if now - self.last_full_log > 10:
                    self.last_full_log = now
                    log("rejecting new clients (server or per-IP limit reached, last from %s)" % ip)
                return
            c = Client(nonce, token, key, now, self.a.relay_pps, self.a.relay_bps)
            self.by_nonce[nonce] = c
            self.bind(c, ep)
            log("new %s [%s]" % (c.name(), key))
        c.seen = now
        if c.peer:                              # our MATCH was lost: say it again
            self.send_match(c)
            return
        if c.key != key:
            self.dequeue(c)
            c.key = key
        q = self.queues.get(key, [])
        if c not in q:
            partner = None
            for p in list(q):                   # oldest live bridge waiting on this key
                if now - p.seen > self.a.timeout:
                    q.remove(p)
                    self.drop(p, "stale in queue")
                elif p.ep is not None:          # (a reconnecting TCP bridge keeps its place)
                    q.remove(p)
                    partner = p
                    break
            if not q:
                self.queues.pop(key, None)
            if partner is not None:
                self.pair(partner, c, now)
                return
            q = self.queues.setdefault(key, [])
            q.append(c)
            c.since = now
        self.send(ep, K_WAIT, bytes((min(len(q), 255),)))

    def pair(self, first, second, now):
        first.peer, second.peer = second, first
        first.since = second.since = now
        first.fwd = second.fwd = first.limited = second.limited = 0
        first.role, second.role = 0, 1
        self.matches += 1
        log("MATCH %s <-> %s [%s]" % (first.name(), second.name(), first.key))
        self.send_match(first)
        self.send_match(second)

    def send_match(self, c):
        # most games negotiate their own player 1/2; Twisted Metal III takes it from this role
        self.send(c.ep, K_MATCH, struct.pack(">IB", c.peer.nonce, c.role))

    # ------------------------------------------------------------------ sockets
    def on_udp(self, now):
        for _ in range(256):                    # bounded, so TCP is served too under load
            try:
                dg, addr = self.udp.recvfrom(2048)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                continue                        # Windows: ICMP port unreachable
            self.handle(dg, addr, now)

    def on_accept(self, now):
        for _ in range(64):
            try:
                s, addr = self.tcp.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            ip = ip_key(addr)
            if self.ip_conns.get(ip, 0) >= self.a.max_per_ip or \
                    len(self.conns) >= self.a.max_clients:
                self.cnt["rejected"] += 1
                s.close()
                continue
            s.setblocking(False)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            conn = TcpConn(s, addr, now)
            self.conns.add(conn)
            self.ip_conns[ip] = self.ip_conns.get(ip, 0) + 1
            self.sel.register(s, selectors.EVENT_READ, conn)

    def on_conn(self, conn, events, now):
        if events & selectors.EVENT_WRITE:
            self.tcp_flush(conn)
            if conn.closed:
                return
        if not events & selectors.EVENT_READ:
            return
        try:
            data = conn.sock.recv(4096)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            data = b""
        if not data:
            self.close_conn(conn, "closed by peer")
            return
        conn.rbuf += data
        while len(conn.rbuf) >= 2 and not conn.closed:
            n = (conn.rbuf[0] << 8) | conn.rbuf[1]
            if n < 4 or n > MAXDG:
                self.cnt["bad"] += 1
                self.close_conn(conn, "bad frame length %d" % n)
                return
            if len(conn.rbuf) < 2 + n:
                break
            dg = bytes(conn.rbuf[2:2 + n])
            del conn.rbuf[:2 + n]
            self.handle(dg, conn, now)

    def sweep(self, now):
        for c in list(self.by_nonce.values()):
            if now - c.seen > self.a.timeout:
                self.drop(c, "silent for %.0fs" % self.a.timeout)
        for conn in list(self.conns):
            if conn.client is None and now - conn.opened > self.a.hello_timeout:
                self.close_conn(conn, "did not register in time")

    def run(self):
        last_sweep = last_stats = last_prune = time.monotonic()
        while True:
            for key, events in self.sel.select(timeout=0.5):
                now = time.monotonic()
                if key.data == "udp":
                    self.on_udp(now)
                elif key.data == "listen":
                    self.on_accept(now)
                else:
                    self.on_conn(key.data, events, now)
            now = time.monotonic()
            if now - last_sweep >= 1.0:
                last_sweep = now
                self.sweep(now)
            if now - last_prune >= 30:
                last_prune = now
                self.prune_buckets(now)
            if self.a.stats and now - last_stats >= self.a.stats:
                last_stats = now
                pairs = sum(1 for c in self.by_nonce.values() if c.peer) // 2
                waiting = ", ".join("%s:%d" % (k, len(q)) for k, q in sorted(self.queues.items()))
                log("clients %d | tcp %d | pairs %d | matches %d | waiting [%s] | dropped: "
                    "bad %d, ctl-limited %d, rejected %d, relay-limited %d"
                    % (len(self.by_nonce), len(self.conns), pairs, self.matches, waiting,
                       self.cnt["bad"], self.cnt["ctl_limited"], self.cnt["rejected"],
                       self.cnt["relay_limited"]))


def parse_hostport(s, default_host="::"):
    """'PORT', 'HOST:PORT', '[IPV6]:PORT' -> (host, port)."""
    if s.startswith("["):
        h, _, rest = s[1:].partition("]")
        if not rest.startswith(":"):
            raise ValueError("expected [IPV6]:PORT")
        return (h, int(rest[1:]))
    if s.count(":") > 1:
        raise ValueError("write IPv6 addresses as [ADDR]:PORT")
    if ":" in s:
        h, p = s.rsplit(":", 1)
        return (h or default_host, int(p))
    return (default_host, int(s))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bind", default="[::]:51134", metavar="[HOST:]PORT",
                    help="address and port for UDP and TCP (default [::]:51134 = IPv6 + IPv4; "
                         "0.0.0.0:PORT = IPv4 only)")
    ap.add_argument("--ipv6-only", action="store_true",
                    help="with an IPv6 bind, do not accept IPv4 clients")
    t = ap.add_mutually_exclusive_group()
    t.add_argument("--no-udp", action="store_true", help="serve TCP only")
    t.add_argument("--no-tcp", action="store_true", help="serve UDP only")
    ap.add_argument("--timeout", type=float, default=10, metavar="SEC",
                    help="forget a bridge silent for this long (its peer is unpaired)")
    ap.add_argument("--max-clients", type=int, default=500, help="registered bridges in total")
    ap.add_argument("--max-per-ip", type=int, default=8,
                    help="registered bridges and open TCP connections per source IP")
    ap.add_argument("--ctl-rate", type=float, default=20, metavar="MSG/S",
                    help="control messages per source IP (burst 2x)")
    ap.add_argument("--relay-pps", type=float, default=200, metavar="PKT/S",
                    help="relayed datagrams per bridge (burst 2x; games use ~30-60)")
    ap.add_argument("--relay-bps", type=float, default=32768, metavar="BYTES/S",
                    help="relayed bytes per bridge (burst 2x; games use ~1-5 KB/s)")
    ap.add_argument("--hello-timeout", type=float, default=5, metavar="SEC",
                    help="a TCP connection must register within this time")
    ap.add_argument("--stats", type=float, default=30, metavar="SEC", help="status log interval (0 = off)")
    a = ap.parse_args()
    try:
        a.bind = parse_hostport(a.bind)
    except ValueError as e:
        ap.error("--bind: %s" % e)
    if a.max_clients < 2 or a.max_per_ip < 1 or a.ctl_rate <= 0 or a.relay_pps <= 0 or a.relay_bps <= 0:
        ap.error("limits must be positive (max-clients >= 2)")
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        log("WARNING: running as root is not needed; use an unprivileged user")
    MatchServer(a).run()


if __name__ == "__main__":
    main()
