#!/usr/bin/env python3
"""
test_matchserver.py - rules and protections of matchserver.py, with fake bridges on localhost.

Covers pairing (per game key, FIFO, UDP, TCP and UDP<->TCP), relay, LEAVE, silence timeout,
NAT rebinding, TCP reconnect, server restart, and the security checks: cookie/challenge,
hijack and kick attempts with a known nonce, no amplification, per-IP and control rate limits,
relay rate limit, bad keys, oversized and malformed TCP frames, TCP registration timeout.
No console or nettest.exe needed. Exit code 0 = all checks passed.
"""
import os
import socket
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "matchserver.py")
PORT = 7190
SRV = ("127.0.0.1", PORT)
MAGIC, VER = b"PD", 1
K_FRAME, K_KEEP, K_QUEUE, K_WAIT, K_MATCH, K_UNMATCH, K_LEAVE, K_CHALLENGE = 1, 4, 5, 6, 7, 8, 9, 10
LOG = os.path.join(HERE, "test_matchserver.log")


class Fake:
    """Speaks the bridge side of the protocol over UDP or TCP."""

    def __init__(self, nonce, key, tcp=False, srv=None):
        self.nonce, self.key, self.tcp = nonce, key.encode(), tcp
        self.srv = srv or SRV
        self.token = bytes(8)
        self.rbuf = bytearray()
        self.open()

    def open(self):
        fam = socket.AF_INET6 if ":" in self.srv[0] else socket.AF_INET
        if self.tcp:
            self.s = socket.create_connection(self.srv, timeout=2)
            self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        else:
            self.s = socket.socket(fam, socket.SOCK_DGRAM)
            self.s.bind(("::1" if fam == socket.AF_INET6 else "127.0.0.1", 0))
        self.s.settimeout(0.05)

    def reopen(self):
        self.s.close()
        self.rbuf.clear()
        self.open()

    def raw(self, dg):
        try:
            if self.tcp:
                self.s.sendall(struct.pack(">H", len(dg)) + dg)
            else:
                self.s.sendto(dg, self.srv)
        except OSError:
            pass

    def ctl(self, kind, token=None, nonce=None):
        tok = self.token if token is None else token
        extra = bytes((len(self.key),)) + self.key if kind == K_QUEUE else b""
        self.raw(MAGIC + bytes((VER, kind)) + struct.pack(">I", nonce or self.nonce) + tok + extra)

    def data(self, payload):
        self.raw(MAGIC + bytes((VER, K_FRAME)) + payload)

    def recv_all(self, wait=0.3):
        out, end = [], time.monotonic() + wait
        while time.monotonic() < end:
            try:
                if self.tcp:
                    d = self.s.recv(4096)
                    if not d:
                        out.append(("closed", b""))
                        break
                    self.rbuf += d
                    while len(self.rbuf) >= 2 and len(self.rbuf) >= 2 + (self.rbuf[0] << 8 | self.rbuf[1]):
                        n = self.rbuf[0] << 8 | self.rbuf[1]
                        dg = bytes(self.rbuf[2:2 + n])
                        del self.rbuf[:2 + n]
                        out.append((dg[3], dg[4:]))
                else:
                    dg, _ = self.s.recvfrom(2048)
                    out.append((dg[3], dg[4:]))
            except socket.timeout:
                pass
            except OSError:
                out.append(("closed", b""))
                break
        for k, body in out:
            if k == K_CHALLENGE:
                self.token = body[:8]
        return out

    def kinds(self, wait=0.3):
        return [k for k, _ in self.recv_all(wait)]

    def register(self):
        """QUEUE, answer the CHALLENGE, return what the second QUEUE produced."""
        self.ctl(K_QUEUE)
        first = self.kinds()
        if K_CHALLENGE not in first:
            return first
        self.ctl(K_QUEUE)
        return self.kinds()


failures = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)


def start_server(*extra, bind="127.0.0.1:%d" % PORT):
    p = subprocess.Popen([sys.executable, SERVER, "--bind", bind, "--stats", "0"]
                         + list(extra), stderr=open(LOG, "a"))
    time.sleep(0.7)
    return p


def main():
    open(LOG, "w").close()
    # every fake bridge comes from 127.0.0.1, so per-IP limits are relaxed for the functional part
    srv = start_server("--timeout", "6", "--hello-timeout", "1.5", "--ctl-rate", "1000",
                       "--max-per-ip", "50")
    try:
        # ---------------- registration and pairing over UDP
        a = Fake(0xA, "doom/framed/1")
        a.ctl(K_QUEUE)
        r = a.recv_all()
        check("unknown bridge gets a CHALLENGE, not a queue slot",
              [k for k, _ in r] == [K_CHALLENGE] and len(r[0][1]) == 8)
        a.ctl(K_QUEUE)
        check("answering the challenge registers (WAIT)", K_WAIT in a.kinds())

        bad = Fake(0xF, "doom/framed/1")
        bad.ctl(K_QUEUE, token=b"\x01" * 8)
        check("wrong cookie only gets a fresh CHALLENGE", bad.kinds() == [K_CHALLENGE])

        x = Fake(0xE, "duke/hdlc/1")
        check("other game does not pair", K_WAIT in x.register() and K_MATCH not in a.kinds())

        b = Fake(0xB, "doom/framed/1")
        rb = b.register()
        ra = a.recv_all()
        check("same game pairs", K_MATCH in rb and K_MATCH in [k for k, _ in ra])
        ma = [body for k, body in ra if k == K_MATCH]
        check("MATCH carries peer nonce and role", ma and struct.unpack(">IB", ma[0][:5]) == (0xB, 0))

        a.data(b"from-a")
        b.data(b"from-b")
        check("relay a->b", (K_FRAME, b"from-a") in b.recv_all())
        check("relay b->a", (K_FRAME, b"from-b") in a.recv_all())
        x.data(b"intruder")
        check("unpaired bridge is not relayed", not any(k == K_FRAME for k, _ in a.recv_all() + b.recv_all()))

        # ---------------- hijack / kick attempts by someone who knows a's nonce
        evil = Fake(0xA, "doom/framed/1")
        evil.ctl(K_QUEUE)                       # gets a cookie for ITS address
        evil.recv_all()
        evil.ctl(K_QUEUE)                       # valid cookie for evil's address, but nonce taken
        evil.ctl(K_KEEP)
        evil.ctl(K_LEAVE)
        evil.recv_all()
        b.data(b"still-a")
        check("known nonce cannot hijack: relay still goes to a", (K_FRAME, b"still-a") in a.recv_all())
        check("known nonce cannot hijack: nothing reaches the attacker",
              not any(k == K_FRAME for k, _ in evil.recv_all()))
        check("known nonce cannot kick: b still paired", K_UNMATCH not in b.kinds(0.1))

        # ---------------- rebinding with the right token
        a.reopen()
        a.ctl(K_KEEP)
        check("KEEP with token from a new port is answered", K_KEEP in a.kinds())
        b.data(b"after-rebind")
        check("relay follows NAT rebinding", (K_FRAME, b"after-rebind") in a.recv_all())

        a.ctl(K_LEAVE)
        check("LEAVE with token sends UNMATCH to the peer", K_UNMATCH in b.kinds())

        # ---------------- TCP and mixed pairing
        t1 = Fake(0x71, "duke-ds/hdlc/1", tcp=True)
        check("TCP bridge registers", K_WAIT in t1.register())
        u1 = Fake(0x72, "duke-ds/hdlc/1")
        ru = u1.register()
        check("UDP bridge pairs with the waiting TCP bridge", K_MATCH in ru and K_MATCH in t1.kinds())
        t1.data(b"tcp->udp")
        u1.data(b"udp->tcp")
        check("relay TCP -> UDP", (K_FRAME, b"tcp->udp") in u1.recv_all())
        check("relay UDP -> TCP", (K_FRAME, b"udp->tcp") in t1.recv_all())

        t1.reopen()                             # TCP reconnect keeps the match
        t1.ctl(K_KEEP)
        check("TCP reconnect + KEEP rebinds", K_KEEP in t1.kinds())
        u1.data(b"after-reconnect")
        check("relay follows the new TCP connection", (K_FRAME, b"after-reconnect") in t1.recv_all())

        t2 = Fake(0x73, "wipeoutxl/hdlc/1", tcp=True)
        t3 = Fake(0x74, "wipeoutxl/hdlc/1", tcp=True)
        t2.register()
        check("TCP <-> TCP pairs", K_MATCH in t3.register() and K_MATCH in t2.kinds())

        # ---------------- malformed input
        k1 = Fake(0x81, "Doom Bad Key!/framed/1")
        k1.ctl(K_QUEUE)
        check("invalid game key is ignored", k1.kinds() == [])
        big = Fake(0x82, "doom/framed/1", tcp=True)
        big.s.sendall(struct.pack(">H", 60000) + b"x" * 100)
        check("oversized TCP frame closes the connection", "closed" in big.kinds(0.5))
        idle = Fake(0x83, "doom/framed/1", tcp=True)
        check("TCP that never registers is closed", "closed" in idle.kinds(2.5))

        # ---------------- no amplification: every reply is smaller than its request
        probe = Fake(0x91, "doom/framed/1")
        q = MAGIC + bytes((VER, K_QUEUE)) + struct.pack(">I", 0x91) + bytes(8) + bytes((13,)) + b"doom/framed/1"
        probe.raw(q)
        rep = probe.recv_all()
        kp = MAGIC + bytes((VER, K_KEEP)) + struct.pack(">I", 0x92) + bytes(8)
        probe.raw(kp)
        rep2 = probe.recv_all()
        check("CHALLENGE reply smaller than QUEUE", rep and all(4 + len(b) < len(q) for _, b in rep))
        check("UNMATCH reply smaller than KEEP", rep2 and all(4 + len(b) < len(kp) for _, b in rep2))

        # ---------------- silence timeout (6 s): s1 keeps alive, s2 goes silent
        s1 = Fake(0x95, "timeout/framed/1")
        s2 = Fake(0x96, "timeout/framed/1", tcp=True)
        s1.register()
        check("pair for the timeout test", K_MATCH in s2.register())
        s1.recv_all(0.1)
        unmatched = False
        for _ in range(20):
            s1.ctl(K_KEEP)
            if K_UNMATCH in s1.kinds(0.4):
                unmatched = True
                break
        check("silent peer times out and the other is unpaired", unmatched)
    finally:
        srv.kill()
        srv.wait()

    # ---------------- limits (fresh server with small limits)
    srv = start_server("--max-per-ip", "3", "--ctl-rate", "5", "--relay-pps", "20")
    try:
        many = [Fake(0x100 + i, "sfrush/hdlc/1") for i in range(5)]
        got = [f.register() for f in many]
        registered = sum(1 for r in got if K_WAIT in r or K_MATCH in r)
        check("per-IP client limit (3) holds", registered == 3)
    finally:
        srv.kill()
        srv.wait()

    srv = start_server("--ctl-rate", "5", "--relay-pps", "20")
    try:
        flood = Fake(0x200, "doom/framed/1")
        for _ in range(100):
            flood.ctl(K_QUEUE, token=bytes(8))
        n = flood.kinds(0.5).count(K_CHALLENGE)
        check("control rate limit per IP (5/s, burst 10): %d replies to 100" % n, 0 < n <= 12)

        time.sleep(2.5)                         # let the control bucket refill
        p1 = Fake(0x301, "finaldoom/framed/1")
        p2 = Fake(0x302, "finaldoom/framed/1")
        p1.register()
        p2.register()
        p1.recv_all()
        for i in range(200):
            p1.data(b"%d" % i)
        got = sum(1 for k, _ in p2.recv_all(0.6) if k == K_FRAME)
        check("relay rate limit (20/s, burst 40): %d of 200 relayed" % got, 0 < got <= 45)
    finally:
        srv.kill()
        srv.wait()

    # ---------------- server restart
    srv = start_server()
    try:
        r1 = Fake(0x401, "doom/framed/1")
        r2 = Fake(0x402, "doom/framed/1")
        r1.register()
        r2.register()
        srv.kill()
        srv.wait()
        srv = start_server()
        r1.ctl(K_KEEP)
        check("after a server restart KEEP gets UNMATCH", K_UNMATCH in r1.kinds())
        check("old token is refused, a new CHALLENGE re-registers", K_WAIT in r1.register())
    finally:
        srv.kill()
        srv.wait()

    # ---------------- IPv6 + IPv4 on one dual-stack server
    v6 = ("::1", PORT)
    srv = start_server("--ctl-rate", "1000", bind="[::]:%d" % PORT)
    try:
        s6 = Fake(0x601, "dual/framed/1", srv=v6)
        s4 = Fake(0x602, "dual/framed/1")
        check("IPv6 bridge registers on the dual-stack server", K_WAIT in s6.register())
        check("IPv4 bridge pairs with the IPv6 bridge", K_MATCH in s4.register() and K_MATCH in s6.kinds())
        s6.data(b"v6->v4")
        s4.data(b"v4->v6")
        check("relay IPv6 -> IPv4", (K_FRAME, b"v6->v4") in s4.recv_all())
        check("relay IPv4 -> IPv6", (K_FRAME, b"v4->v6") in s6.recv_all())
        t6 = Fake(0x603, "dual/hdlc/1", tcp=True, srv=v6)
        t4 = Fake(0x604, "dual/hdlc/1", tcp=True)
        t6.register()
        check("TCP over IPv6 pairs with TCP over IPv4", K_MATCH in t4.register() and K_MATCH in t6.kinds())
        t4.data(b"tcp4->tcp6")
        check("relay TCP/IPv4 -> TCP/IPv6", (K_FRAME, b"tcp4->tcp6") in t6.recv_all())
        e6 = Fake(0x601, "dual/framed/1", srv=v6)          # hijack attempt over IPv6
        e6.register()
        s4.data(b"still-s6")
        check("IPv6: known nonce cannot hijack", (K_FRAME, b"still-s6") in s6.recv_all()
              and not any(k == K_FRAME for k, _ in e6.recv_all(0.1)))
    finally:
        srv.kill()
        srv.wait()

    srv = start_server("--max-per-ip", "2", bind="[::]:%d" % PORT)
    try:
        # ::1 is one /64: IPv6 clients are limited per /64, IPv4 ones per address
        many6 = [Fake(0x700 + i, "lim/framed/1", srv=v6) for i in range(4)]
        n6 = sum(1 for f in many6 if set(f.register()) & {K_WAIT, K_MATCH})
        many4 = [Fake(0x710 + i, "lim/framed/1") for i in range(4)]
        n4 = sum(1 for f in many4 if set(f.register()) & {K_WAIT, K_MATCH})
        check("per-IP limit counts the IPv6 /64 and IPv4 separately (2 of 4 each): %d, %d"
              % (n6, n4), n6 == 2 and n4 == 2)
    finally:
        srv.kill()
        srv.wait()

    srv = start_server("--ipv6-only", bind="[::]:%d" % PORT)
    try:
        o6 = Fake(0x801, "only/framed/1", srv=v6)
        o4 = Fake(0x802, "only/framed/1")
        o6.ctl(K_QUEUE)
        o4.ctl(K_QUEUE)
        check("--ipv6-only: IPv6 answered", K_CHALLENGE in o6.kinds())
        r4 = o4.kinds()     # Windows reports ICMP port-unreachable as a reset ("closed")
        check("--ipv6-only: IPv4 not answered (%s)" % (r4 or "silence"),
              not any(k in (K_CHALLENGE, K_WAIT) for k in r4))
    finally:
        srv.kill()
        srv.wait()

    print("ALL PASS" if not failures else "%d FAILED: %s" % (len(failures), ", ".join(failures)))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
