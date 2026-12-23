#!/usr/bin/env python3
"""
netbridge.py - serial <-> UDP bridge for the PSX Doom tolerant netcode (psxnet.c).

Each PlayStation is wired to a PC through a USB-UART on its serial port. One bridge runs
next to each console; the two bridges exchange UDP datagrams over the internet/VPN.

  PS1 A --serial-- bridge A ==UDP== bridge B --serial-- PS1 B

Framed mode (default): the bridge understands the psxnet framing (A5 5A type len payload
crc16). Every valid frame becomes exactly one UDP datagram, so a lost datagram loses a whole
game packet (which the protocol tolerates) instead of corrupting the byte stream.

Raw mode (--raw): tunnels the byte stream as-is plus the RTS/DTR control lines, for testing
the ORIGINAL lockstep netcode (libcomb) over a short, lossless path. Not loss tolerant.

The serial side can also be a TCP socket (--tcp-listen / --tcp-connect), used by the PC test
harness (test/nettest) and by emulators that expose SIO1 over TCP. With --tcp-connect (the
emulator is the TCP server, e.g. PCSX-Redux SIO1 server in Raw mode) the bytes towards the
console are paced by default (--pace): PCSX-Redux drops a frame that arrives all at once.

Server mode (--server HOST:PORT [--game NAME]): instead of a fixed --peer, the bridge talks only
to matchserver.py with outgoing UDP, so no port has to be opened on the player's side. While the
console produces link traffic (it is in the game's link screen) the bridge queues for its game;
the server pairs it with another bridge queued for the same game and relays the datagrams. When
the console goes quiet for --idle seconds the bridge leaves, and it queues again on new traffic.

Game tag: the patched drivers name their game in bits the peer console ignores (GAME_TAGS
below): the Doom HELLO flags byte (bits 2-7), the Duke presence frame 'P' (bits 1-7) and the
Rush/WipEout line frame 'L' (bits 2-7). The bridge reads it and picks the queue by itself;
--game is only needed for images built before the tag, and the tag wins when both exist.

  PS1 A --serial-- bridge A --UDP/TCP--> matchserver <--UDP/TCP-- bridge B --serial-- PS1 B

--transport picks how the bridge reaches the server: udp, tcp, or auto (default: UDP, and TCP
when UDP gets no answer for 5 s, e.g. a network or firewall that blocks UDP). Over TCP every
datagram is sent as length:2 + datagram. TCP adds delay on packet loss, so UDP is preferred.

IPv6: the server name is resolved to all its IPv6 and IPv4 addresses (--ip 4 or 6 restricts
it). The bridge tries them in the system's preference order and moves to the next address,
then to the next transport, when one gets no answer. IPv6 literals are written [ADDR]:PORT.

Auto mode (no --hdlc / --raw): the bridge looks at the console's first bytes and picks framed
(psxnet A5 5A frames: Doom, Final Doom), hdlc (7E-delimited frames: Duke, Rush, WipEout) or
descent (AA 00-terminated packets with a good Fletcher checksum; one packet per datagram, with
redundancy, queue key descent[.r]/hdlc/1, --idle 300 since its menus are silent) or nfs
(The Need for Speed at 19200 baud: its CRC-checked bd 64 / bd 43 frames, one per datagram, and its
link menu's 'a'/'b' beacons, condensed; queue key nfs.r/hdlc/1, --idle 300 for its loading
screens; writes to the console 8 bytes at a time, unless sio1pb --credit 8 sits in front).
Nothing is sent or queued before that. The original netcode (--raw) cannot be detected.

Twisted Metal III (hdlc) also needs to be told which console is player 1 and which is 2: over a
network both would elect themselves 2 and wait for each other forever. The bridge passes on the
role the server gave in the pairing; without a server, use --tm3-role 1 on one side and 2 on the
other. Its queue uses --idle 300 (loading screens).

Redundancy (hdlc, --redundancy N, default 2): every datagram also carries the N previous link
frames, so a lost datagram is recovered from the next one (~1 game frame later) instead of
waiting for the console's own retransmission timeout. The receiving bridge delivers each frame
once, in order, and accepts both formats. With --server the queue key differs, so bridges only
pair with bridges using redundancy too (--redundancy 0 turns it off).

Fault injection (--sim-delay/--sim-jitter/--sim-loss/--sim-dup) is applied to datagrams this
bridge sends, so latency can be tested on Windows without netem.

Requires: Python 3.8+, pyserial (only for --serial).
"""
import argparse
import atexit
import collections
import heapq
import select
import random
import socket
import struct
import sys
import threading
import time

MAGIC = b"PD"           # every datagram starts with this
VER = 1
K_FRAME = 1             # one psxnet frame
K_RAW = 2               # raw byte chunk
K_CTRL = 3              # raw mode: control lines (bit0 = RTS, bit1 = DTR)
K_KEEP = 4              # keepalive / address learning
# matchmaking with matchserver.py (--server mode); payload formats are documented there
K_QUEUE, K_WAIT, K_MATCH, K_UNMATCH, K_LEAVE, K_CHALLENGE = 5, 6, 7, 8, 9, 10
TOKEN_LEN = 8
RED_TAG = 0x01          # --redundancy body: tag sid:4 seq:4 count, then count x (len:2 frame)
RED_MAX_BODY = 1200
DESCENT_IDLE = 300      # Descent's link menus are silent until a player acts
# The Need for Speed (libcomb at 19200): see nfs_items(). Towards the console the bytes go 8 at a
# time (its receive unit), spaced apart; menu beacons are forwarded at most every NFS_BEACON_GAP.
# After each 8-byte read the game switches its receiver off (and lowers RTS/DTR) until it posts the
# next read, usually within a few ms but at times a whole video frame later; what arrives meanwhile
# is lost, so the spacing has to cover that frame. Measured on emulators fed at 19600 baud: 7 ms got
# 20-40% of the frames through at the first try (links stalled or dropped), 17 ms + wire time 75%,
# 22 ms + wire time 100%. That leaves ~310 bytes/s; a race takes ~275
NFS_GAP = 0.022         # plus, on a serial port, the time 8 bytes take on the wire
# the PS1 runs libcomb's "115200" at 117600 and "19200" at 19600 (libcomb divides 2073600 Hz, the
# SIO clock is 2116800 Hz); 2% off is enough for the console to reject a good share of what it
# receives. A USB adapter (FTDI) gets 117647 / 19608. The patched NFS image runs 115200; 19200 is
# an older image
NFS_SERIAL_BAUDS = {115200: 117647, 19200: 19600}
NFS_BEACON_GAP = 0.1
# towards the console: a frame already waiting, or written less than NFS_DEDUP seconds ago, is not
# written again. The game resends an unacked frame after 400 ms; at ~300 bytes/s one delay is enough
# for the resends to fill the queue and keep every later frame over 400 ms too, for good
NFS_DEDUP = 0.35
NFS_QUEUE = 1024        # bytes waiting for the console; beyond, the oldest frames go
# serial auto mode: rates the games use (Doom/Duke/Rush/WipEout 117600 = 115200 or 117647 on the
# PC side, Descent 38400, The Need for Speed 19200); after this many unrecognised bytes the bridge tries the next one
BAUDS = (115200, 38400, 19200)     # NFS: 115200 (patched image), 19200 (older image)
BAUD_SWITCH_BYTES = 128
# --pace auto: games whose driver loses frames PCSX-Redux's SIO1 delivers in one piece (THPS);
# Duke and the others were tested with whole-frame writes and keep them
PACE_GAMES = ("thps", "thps2", "thps3", "thps4", "gt2", "twistedmetal3")
TM3_PACE_CHUNK, TM3_PACE_GAP = 2, 0.00025  # cadence validated with the real PS1
# 117600 is 2% away from 115200: frames still get through, but long ones fail their CRC. Once the
# link layer is known the bridge measures the CRC error rate at each of these rates and keeps the
# better one. Only once, at the start: a switch in the middle of a match would lose a run of
# frames, which the games can take for a lost link
FINE_BAUDS = (115200, 117647)
TUNE_FRAMES = 120
# games whose link layer (after DUKE-NET: 'D' seq data, 'A' next seq, 'B' boot id) the bridge helps
# on the console's side, see LocalArq; on a serial port also the PS1's real rate and 8-byte steps
# (its receive FIFO: a longer burst is lost if the game keeps interrupts off for 0.7 ms)
ARQ_GAMES = ("thps", "thps2", "thps3", "thps4", "gt2")
ARQ_CHUNK, ARQ_GAP = 8, 0.002
# Twisted Metal III: its patch (TM3-NET/patch/tm_link.c) takes the console's role from the bridge,
# frame 'H' tag role(1/2) crc:2. Repeated while the console sends its line beacons, because the
# game forgets it on a reboot
TM3, TM3_TAG = "twistedmetal3", 9
TM3_ROLE_GAP = 0.25
DEFAULT_IDLE = 15
MAX_SERVER_DG = 1400

SOF = b"\xA5\x5A"
MAXPAYLOAD = 120

TYPE_NAMES = {1: "HELLO", 2: "START", 3: "TICS", 4: "ABORT"}


# game tags sent by the drivers -> queue name (keep in step with the drivers and NETCODE.md)
GAME_TAGS = {1: "doom", 2: "finaldoom", 3: "duke", 4: "duke-ds", 5: "wipeoutxl", 6: "sfrush",
             7: "descent",     # descent: named by its link layer itself (see aa_packets)
             8: "thps", 9: "twistedmetal3",
             10: "nfs",        # nfs: named by its link layer itself (see nfs_items)
             11: "thps2",      # THPS2-NET/patch/thps2_link.c (same link layer as thps)
             12: "thps3",      # THPS3-NET/patch/thps3_link.c (same link layer as thps)
             13: "thps4",       # THPS4-NET/patch/thps4_link.c (same link layer as thps)
             14: "gt2"}        # GT2-NET/patch/gt2_link.c (same link layer as thps)


def hdlc_unstuff(frame: bytes) -> bytes:
    """7E-delimited link frame -> its bytes without flags and escapes (7D x -> x ^ 20)."""
    out = bytearray()
    esc = False
    for b in frame[1:-1]:
        if esc:
            out.append(b ^ 0x20)
            esc = False
        elif b == 0x7D:
            esc = True
        else:
            out.append(b)
    return bytes(out)


def game_tag(frame: bytes, hdlc: bool):
    """Queue name carried by a console frame, or None (not a tag frame, bad CRC, old image)."""
    if hdlc:
        if len(frame) < 6 or frame[1] not in (0x50, 0x4C):      # 'P' or 'L', never escaped
            return None
        f = hdlc_unstuff(frame)
        if crc16(f[:-2]) != (f[-2] << 8 | f[-1]):
            return None
        if f[0] == 0x50 and len(f) == 4:        # Duke presence: type val crc:2
            return GAME_TAGS.get(f[1] >> 1)
        if f[0] == 0x4C and len(f) == 5:        # Rush/WipEout lines: type sid lines crc:2
            return GAME_TAGS.get(f[2] >> 2)
        return None
    # psxnet frame A5 5A type len payload crc:2; HELLO (type 1) flags byte is payload[9]
    if frame[2] != 1 or frame[3] < 10:
        return None
    return GAME_TAGS.get(frame[13] >> 2)


def fletcher255(data: bytes) -> int:
    """Descent's netmisc_calc_checksum: two running sums mod 255, (s1 << 8) + s2."""
    s1 = s2 = 0
    for b in data:
        s1 += b
        if s1 >= 255:
            s1 -= 255
        s2 += s1
    return (s1 << 8) + s2 % 255


AA = bytes((0xAA,))


def aa_packets(buf):
    """Descent serial packets in buf: AA AA = literal AA, AA + other byte = end of packet.
    Returns ([escaped packet incl. its AA xx terminator], index of the unparsed rest)."""
    out, start, j = [], 0, 0
    while True:
        j = buf.find(AA, j)
        if j < 0 or j + 1 >= len(buf):
            return out, start
        if buf[j + 1] == 0xAA:
            j += 2
            continue
        out.append(bytes(buf[start:j + 2]))
        start = j = j + 2


def aa_valid(pkt):
    """An escaped Descent packet [msg .. seq][checksum lo hi] AA 00 with a good checksum."""
    if len(pkt) < 6 or pkt[-1] != 0:
        return False
    p = pkt[:-2].replace(AA + AA, AA)
    return len(p) >= 4 and fletcher255(p[:-2]) == (p[-2] | p[-1] << 8)


# The Need for Speed's link frames: CRC-16/ARC table, initial value 0xFBEA, computed over the whole
# frame with its CRC field (bytes 4-5, little endian) zeroed
NFS_T = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ (0xA001 if _c & 1 else 0)
    NFS_T.append(_c)
NFS_LEN = {0x64: 12, 0x43: 6}       # bd 64 seq ack crc:2 data:6 / bd 43 nak ack crc:2
NFS_BEACONS = (0x61, 0x62)          # 'a' / 'b': the link menu's handshake bytes


def nfs_frame_ok(f):
    c = 0xFBEA
    for x in f[:4] + b"\0\0" + f[6:]:
        c = NFS_T[(x ^ c) & 0xFF] ^ (c >> 8)
    return c == (f[4] | f[5] << 8)


def nfs_items(buf):
    """Split the console's stream into link items: each good frame padded with FE to a multiple of
    8 bytes, as the console sends it; runs of beacon bytes ('b', or the beacon char repeated);
    other bytes (rare) as they are. FE filler is dropped. Returns ([(kind, bytes)], rest index);
    kind is 'f' frame, 'b' beacon, 'x' other."""
    out, i, n = [], 0, len(buf)
    while i < n:
        b = buf[i]
        if b == 0xFE:
            i += 1
            continue
        if b == 0xBD:
            if i + 1 >= n:
                break
            ln = NFS_LEN.get(buf[i + 1])
            if ln:
                if i + ln > n:
                    break
                f = bytes(buf[i:i + ln])
                if nfs_frame_ok(f):
                    out.append(("f", f + b"\xfe" * (-ln % 8)))
                    i += ln
                    continue
        if b in NFS_BEACONS:
            j = i
            while j < n and buf[j] == b:
                j += 1
            out.append(("b", bytes(buf[i:j])))
            i = j
            continue
        out.append(("x", bytes((b,))))
        i += 1
    return out, i


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def hdlc_frame(body: bytes) -> bytes:
    """The opposite of hdlc_unstuff, adding the CRC."""
    c = crc16(body)
    out = bytearray(b"\x7e")
    for b in body + bytes((c >> 8, c & 0xFF)):
        out += bytes((0x7D, b ^ 0x20)) if b in (0x7E, 0x7D) else bytes((b,))
    return bytes(out + b"\x7e")


class FrameParser:
    """Same state machine as psxnet.c rx_byte()."""

    def __init__(self):
        self.buf = bytearray()
        self.crc_errors = 0
        self.junk = 0

    def feed(self, data: bytes):
        self.buf += data
        out = []
        while True:
            i = self.buf.find(SOF)
            if i < 0:
                keep = 1 if self.buf.endswith(b"\xA5") else 0
                self.junk += len(self.buf) - keep
                del self.buf[: len(self.buf) - keep]
                break
            if i:
                self.junk += i
                del self.buf[:i]
            if len(self.buf) < 4:
                break
            ln = self.buf[3]
            if ln > MAXPAYLOAD:
                del self.buf[:2]
                continue
            total = 6 + ln
            if len(self.buf) < total:
                break
            frame = bytes(self.buf[:total])
            if crc16(frame[2:4 + ln]) == (frame[4 + ln] << 8 | frame[5 + ln]):
                out.append(frame)
                del self.buf[:total]
            else:
                self.crc_errors += 1
                del self.buf[:2]
        return out


# ---------------------------------------------------------------- serial side transports

class SerialLink:
    def __init__(self, port, baud, latency_ms):
        import serial  # pyserial
        self.ser = serial.Serial(port, baud, timeout=0.001, write_timeout=1,
                                 rtscts=False, dsrdtr=False)
        self.ser.rts = True     # PS1 CTS: lets the console transmit
        self.ser.dtr = True     # PS1 DSR
        try:
            self.ser.set_low_latency_mode(True)     # Linux only
        except Exception:
            pass
        self.name = port
        self.baud = baud

    def start_pace(self, chunk, gap):
        """Write chunk bytes every gap seconds from a thread of its own (the console's UART FIFO
        holds 8 bytes; a game that reads only 8 at a time would lose a longer burst)."""
        if getattr(self, "pend", None) is not None:
            return
        self.pend = bytearray()
        self.cv = threading.Condition()
        self.chunk, self.gap = chunk, gap

        def feeder():
            while True:
                with self.cv:
                    while not self.pend:
                        self.cv.wait()
                    d = bytes(self.pend[:self.chunk])
                    del self.pend[:self.chunk]
                self.ser.write(d)
                time.sleep(self.gap)
        threading.Thread(target=feeder, daemon=True).start()

    def set_baud(self, baud):
        self.ser.baudrate = baud
        self.ser.reset_input_buffer()
        self.baud = baud

    def read(self):
        n = self.ser.in_waiting
        return self.ser.read(n if n else 1)

    def write(self, data):
        if getattr(self, "pend", None) is not None:
            with self.cv:
                self.pend += data
                if len(self.pend) > 4096:       # the console is not reading: keep the newest
                    del self.pend[:len(self.pend) - 4096]
                self.cv.notify()
            return
        self.ser.write(data)

    def control_in(self):
        # PS1 RTS arrives on our CTS, PS1 DTR on our DSR
        return (1 if self.ser.cts else 0) | (2 if self.ser.dsr else 0)

    def control_out(self, bits):
        self.ser.rts = bool(bits & 1)
        self.ser.dtr = bool(bits & 2)


class WindowsTimer:
    """A process-local 1ms request; every successful request is released once."""
    def __init__(self, api=None, enabled=True):
        self.api, self.active = api, False
        if not enabled or (api is None and sys.platform != "win32"):
            return
        try:
            if self.api is None:
                import ctypes
                self.api = ctypes.WinDLL("winmm")
            self.active = self.api.timeBeginPeriod(1) == 0
            if self.active:
                atexit.register(self.close)
            else:
                log("TM3 timer: 1ms request failed; continuing")
        except OSError as e:
            log("TM3 timer: %s; continuing" % e)

    def close(self):
        if self.active:
            self.active = False
            self.api.timeEndPeriod(1)


class TcpLink:
    """Serial side as a TCP stream (test harness, emulators)."""

    def __init__(self, listen=None, connect=None, lead_byte=False, pace=False):
        # lead_byte: send one 00 byte first on every new connection. Some antivirus network
        # filters (seen with Avast) block a TCP connection whose first data starts A5 5A, which
        # is exactly a psxnet frame. The consoles' framers skip a byte outside a frame; the
        # original netcode (--raw) would not, so it is off there.
        self.lead_byte = lead_byte
        self.sock = None
        self.lock = threading.Lock()
        # pace: PCSX-Redux's SIO1 throws away its whole receive queue when more than 8 bytes
        # are waiting at once, so a frame written in one piece is lost. Paced, the bytes go out
        # PACE_CHUNK at a time, PACE_GAP apart (8 KB/s, below a 115200 baud cable's 11.5 KB/s,
        # so no game sees less than a real cable gives it), from a thread of their own.
        self.pace = pace
        self.pace_drops = 0
        self.pace_chunk, self.pace_gap = self.PACE_CHUNK, self.PACE_GAP
        self.pace_min_gap = False
        self.pend_bytes = 0
        self.cv = None
        if pace is not False:       # None = decided later (auto), see Bridge.auto_pace
            self._start_feeder()
        if listen:
            host, port = parse_hostport(listen, "127.0.0.1")
            self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.srv.bind((host, port))
            self.srv.listen(1)
            self.name = "tcp-listen %s:%d" % (host, port) + (" paced" if pace else "")
            log("waiting for serial-side TCP client on %s:%d" % (host, port))
            self._accept()
        else:
            self.srv = None
            self.addr = parse_hostport(connect, "127.0.0.1")
            self.name = "tcp-connect %s:%d" % self.addr + (" paced" if pace else "")
            self._connect()

    def _start_feeder(self):
        self.pend = collections.deque()     # whole frames waiting
        self.pend_bytes = 0
        self.cv = threading.Condition()
        threading.Thread(target=self._feeder, daemon=True).start()

    def start_pace(self, chunk, gap, minimum_gap=False):
        """Pace from now on, chunk bytes every gap seconds (a game whose receive unit is known)."""
        self.pace_chunk, self.pace_gap = chunk, gap
        self.pace_min_gap = minimum_gap
        if self.cv is None:
            self._start_feeder()
        self.pace = True

    def _accept(self):
        s, a = self.srv.accept()
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(0.05)
        log("serial-side client connected from %s:%d" % a)
        self.sock = s
        self._lead()

    def _connect(self):
        while True:
            try:
                s = socket.create_connection(self.addr, timeout=2)
                break
            except OSError:
                time.sleep(0.5)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        s.settimeout(0.05)
        self.sock = s
        self._lead()

    def _lead(self):
        if self.lead_byte:
            try:
                self.sock.sendall(bytes(1))
            except OSError:
                pass

    def read(self):
        try:
            d = self.sock.recv(4096)
        except socket.timeout:
            return b""
        except OSError:
            d = b""
        if not d:
            log("serial-side TCP closed, waiting for a new one")
            if self.srv:
                self._accept()
            else:
                self._connect()
            return b""
        return d

    def write(self, data):
        if self.pace:
            with self.cv:
                # a console that sends faster than the pace would build an ever longer delay;
                # past PACE_BACKLOG the oldest whole frames go (the link layer resends them)
                self.pend.append(bytes(data))
                self.pend_bytes += len(data)
                while self.pend_bytes > self.PACE_BACKLOG and len(self.pend) > 1:
                    self.pend_bytes -= len(self.pend.popleft())
                    self.pace_drops += 1
                self.cv.notify()
            return
        self._send(data)

    def _send(self, data):
        with self.lock:
            try:
                self.sock.sendall(data)
            except OSError:
                pass

    PACE_CHUNK = 2
    PACE_GAP = 0.00025
    PACE_BACKLOG = 1024     # bytes, about 0.13 s at the pace

    def _feeder(self):
        nxt = time.perf_counter()
        cur, pos = b"", 0       # the frame being written is never dropped halfway
        while True:
            if pos >= len(cur):
                with self.cv:
                    while not self.pend:
                        self.cv.wait()
                        nxt = time.perf_counter()
                    cur, pos = self.pend.popleft(), 0
                    self.pend_bytes -= len(cur)
            d = cur[pos:pos + self.pace_chunk]
            pos += len(d)
            self._send(d)
            if self.pace_min_gap:
                # Never catch up with a second immediate burst after a late
                # wake-up: two 8-byte writes can overflow Redux's RX queue.
                time.sleep(self.pace_gap)
                continue
            nxt += self.pace_gap
            dt = nxt - time.perf_counter()
            if dt > 0:
                time.sleep(dt)
            else:
                nxt = time.perf_counter()

    def control_in(self):
        return 3

    def control_out(self, bits):
        pass


# ---------------------------------------------------------------- UDP side

def parse_hostport(s, default_host="0.0.0.0"):
    """'PORT', 'HOST:PORT', '[IPV6]:PORT' -> (host, port)."""
    if s.startswith("["):
        h, _, rest = s[1:].partition("]")
        if not rest.startswith(":"):
            raise ValueError("expected [IPV6]:PORT in %r" % s)
        return (h, int(rest[1:]))
    if s.count(":") > 1:
        raise ValueError("write IPv6 addresses as [ADDR]:PORT (%r)" % s)
    if ":" in s:
        h, p = s.rsplit(":", 1)
        return (h or default_host, int(p))
    return (default_host, int(s))


def fmt(addr):
    """Printable address: 1.2.3.4:5 or [2001:db8::1]:5."""
    h = addr[0]
    if h.startswith("::ffff:") and "." in h:
        h = h[7:]
    return ("[%s]:%d" if ":" in h else "%s:%d") % (h, addr[1])


def family_of(addr):
    return socket.AF_INET6 if ":" in addr[0] else socket.AF_INET


def resolve(host, port, ip_version="auto"):
    """All addresses of host, in the system's preference order (RFC 6724), as sockaddrs."""
    fam = {"4": socket.AF_INET, "6": socket.AF_INET6}.get(ip_version, socket.AF_UNSPEC)
    out = []
    for af, _, _, _, sa in socket.getaddrinfo(host, port, fam, socket.SOCK_DGRAM):
        if af in (socket.AF_INET, socket.AF_INET6) and sa not in out:
            out.append(sa)
    return out


def same_addr(a, b):
    return a is not None and b is not None and a[0] == b[0] and a[1] == b[1]


class BaudTuner:
    """Serial side: pick between FINE_BAUDS by the console's CRC error rate."""

    def __init__(self, bridge):
        self.br = bridge
        self.res = {}           # baud -> error rate measured
        self.done = False
        self.good = self.bad = 0

    def frames(self, good, bad):
        self.good += good
        self.bad += bad
        n = self.good + self.bad
        if self.done or n < TUNE_FRAMES:
            return
        rate, baud = self.bad / n, self.br.link.baud
        self.good = self.bad = 0
        self.res[baud] = rate
        if rate == 0 and len(self.res) == 1:
            self.done = True            # clean at the first rate: nothing to improve
            log("serial baud %d: no CRC errors in %d frames" % (baud, n))
            return
        left = [b for b in FINE_BAUDS if b not in self.res]
        if left:
            self.switch(left[0])
            return
        best = min(self.res, key=lambda b: (self.res[b], b != baud))
        log("serial baud: %s -> %d" % (", ".join("%d %.1f%% CRC errors" % (b, r * 100)
                                                 for b, r in sorted(self.res.items())), best))
        self.done = True
        if best != baud:
            self.switch(best)

    def switch(self, baud):
        self.br.link.set_baud(baud)
        self.br.hbuf.clear()
        self.br.parser.buf.clear()
        self.good = self.bad = 0


class NfsFeed:
    """Queue towards an NFS console: 8 bytes every gap seconds (NFS_GAP), nothing wasted.

    A resend replaces its copy still waiting (its ack number is newer), a new ACK replaces the one
    waiting, and the fe padding after each frame is only written when nothing follows: the game
    needs it to complete its 8-byte read, its parser takes frames back to back."""

    def __init__(self, write, gap):
        self.write, self.gap = write, gap
        self.cv = threading.Condition()
        self.q = collections.OrderedDict()      # key -> frame without padding
        self.done = {}                          # key -> time written
        self.bytes = self.dups = self.drops = 0
        threading.Thread(target=self.run, daemon=True).start()

    @staticmethod
    def key(f):
        if f[0] != 0xBD:
            return ("beacon",) if f[0] in NFS_BEACONS else ("other", f)
        if f[1] == 0x64:
            return "data", f[2], f[6:12]        # not the ack number, which a resend updates
        return ("ack",) if f[2] == 0xFF else ("nak", f[2])

    def put(self, f):
        if f[0] == 0xBD:
            f = f[:NFS_LEN[f[1]]]
        k, now = self.key(f), time.monotonic()
        with self.cv:
            old = self.q.get(k)
            if old is not None:
                self.bytes += len(f) - len(old)
                self.q[k] = f                   # keeps its place
                self.dups += k[0] == "data"
                return
            t = self.done.get(k if k[0] == "data" else f)
            if t is not None and now - t < NFS_DEDUP and f[0] == 0xBD:
                self.dups += 1
                return
            self.q[k] = f
            self.bytes += len(f)
            while self.bytes > NFS_QUEUE:
                self.bytes -= len(self.q.popitem(last=False)[1])
                self.drops += 1
            self.cv.notify()

    def nak(self, seq):
        """The console asks for this frame: let its resend through at once."""
        with self.cv:
            for k in [k for k in self.done if k[0] == "data" and k[1] == seq]:
                del self.done[k]

    def run(self):
        cur = b""
        while True:
            with self.cv:
                while not self.q and not cur:
                    self.cv.wait()
                now = time.monotonic()
                while len(cur) < 8 and self.q:
                    k, f = self.q.popitem(last=False)
                    self.bytes -= len(f)
                    self.done[k if k[0] == "data" else f] = now
                    cur += f
                if len(self.done) > 512:
                    self.done = {k: t for k, t in self.done.items() if now - t < NFS_DEDUP}
            self.write(cur[:8].ljust(8, b"\xfe"))
            cur = cur[8:]
            time.sleep(self.gap)


class LocalArq:
    """Repeat frames the console did not take, from here, instead of waiting for the other
    console to notice across the internet (a round trip and more, a visible stall in lockstep).

    The console answers every good 'D' frame with 'A' <next seq wanted>, and drops everything after
    a hole. We keep the last frames given to it; when one is not acknowledged in time, or a repeated
    ack points at it, we write it and the ones after it again and hold the repeated ack back (two of
    them make the other console resend its whole window). Frames and acks are never altered, and
    when the frame wanted never got here the ack goes through, so the consoles' own recovery works
    as before. The other bridge does not need to know."""
    KEEP = 16                   # the drivers' window is 15
    TRIES = 6

    def __init__(self, bridge):
        self.br = bridge
        self.lock = threading.RLock()
        self.ids = {}
        self.srtt, self.var = 0.030, 0.010
        self.back = 0               # doublings of the wait, after repeats without an answer
        self.st = dict(sent=0, again=0, held=0, missing=0)
        self.clear()
        threading.Thread(target=self.timer, daemon=True).start()

    def clear(self):
        self.buf = collections.OrderedDict()    # seq -> [frame, time written, times written]
        self.ack = None                         # the console's last ack
        self.tries = 0
        self.t_idle = time.monotonic()          # the last time bytes were still queued for it
        self.let_ack = False

    @staticmethod
    def parse(fr):
        f = hdlc_unstuff(fr)
        if len(f) < 4 or crc16(f[:-2]) != (f[-2] << 8 | f[-1]):
            return None, 0
        return chr(f[0]), f[1]

    def boot_id(self, side, v):
        if self.ids.get(side, v) != v:          # a console restarted: both number from 0 again
            self.clear()
        self.ids[side] = v

    def from_peer(self, fr):
        """A frame for the console."""
        with self.lock:
            t, v = self.parse(fr)
            if t == "B":
                self.boot_id("peer", v)
            elif t == "D":
                if self.ack is not None and 0 < (self.ack - v) & 0xFF <= self.KEEP:
                    self.let_ack = True         # it has this one: the peer may have missed the ack
                else:
                    self.store(v, fr)
                self.st["sent"] += 1
            self.br.to_console(fr)

    def store(self, v, fr):
        """Keep a frame for repeating. A frame of an older numbering must never stay: repeated
        when its number comes round again, the console would take it as new data."""
        old = self.buf.get(v)
        if old is None or old[0] != fr:
            # new here, so the peer sends all the later ones (again) after it
            for q in [q for q in self.buf if old is not None or (q - v) & 0xFF < 0x80]:
                del self.buf[q]
        self.buf.pop(v, None)
        if self.ack is None or (v - self.ack) & 0xFF < self.KEEP:
            self.buf[v] = [fr, time.monotonic(), 1]
        while len(self.buf) > self.KEEP:
            self.buf.popitem(last=False)

    def from_console(self, fr):
        """A frame from the console. False = do not pass it on."""
        with self.lock:
            t, v = self.parse(fr)
            if t == "B":
                self.boot_id("console", v)
            if t != "A":
                return True
            if self.ack is None or v != self.ack:
                n = (v - self.ack) & 0xFF if self.ack is not None else 0
                if self.ack is not None and n > self.KEEP:      # not a step forward: numbering restarted
                    self.clear()
                last = self.buf.get((v - 1) & 0xFF)
                if last and last[2] == 1 and not self.tries:    # written once: a clean time sample
                    d = min(max(time.monotonic() - last[1], 0.0), 0.2)
                    self.var += (abs(d - self.srtt) - self.var) / 8
                    self.srtt += (d - self.srtt) / 8
                    self.back = 0
                elif self.back:
                    self.back -= 1
                for q in [q for q in self.buf if (q - v) & 0xFF >= self.KEEP]:
                    del self.buf[q]         # taken, or from before the numbering came round
                self.ack, self.tries, self.let_ack = v, 0, False
                return True
            if self.let_ack:
                self.let_ack = False
                return True
            if v in self.buf:
                # the frame after the hole got there: repeat at once. Once repeated, only when an
                # answer to that is due (each repeated frame the console has brings one of these)
                e = self.buf[v]
                if self.tries == 0 and e[2] == 1 or time.monotonic() - e[1] > self.wait() * (1 << min(self.tries, 3)):
                    self.repeat()
                self.st["held"] += 1
                return False
            if self.buf:                # later frames came but this one never did
                self.st["missing"] += 1
                return True
            self.st["held"] += 1
            return False

    def wait(self):
        """How long an answer may take, from the ones measured."""
        return min(max(self.srtt + max(4 * self.var, 0.015), 0.030), 0.200)

    def repeat(self):
        """Write the frames from the console's ack on again."""
        if self.tries >= self.TRIES:
            return                      # it is not listening (loading): leave it to the consoles
        self.tries += 1
        now, q = time.monotonic(), self.ack
        while q in self.buf:
            e = self.buf[q]
            e[1], e[2] = now, e[2] + 1
            self.st["again"] += 1
            self.br.to_console(e[0])
            q = (q + 1) & 0xFF

    def timer(self):
        while self.br.running:
            time.sleep(0.004)
            with self.lock:
                now = time.monotonic()
                if self.br.console_backlog():
                    self.t_idle = now
                e = self.buf.get(self.ack) if self.ack is not None else None
                if e is None:
                    continue
                if now - max(e[1], self.t_idle) > min(self.wait() * (1 << self.back), 0.250):
                    self.back = min(self.back + 1, 3)
                    self.repeat()

    def report(self):
        s = self.st
        return " | console: %d frames, repeated here %d (%.1f%%), acks held %d, not received %d, answers in %.0f ms" % (
            s["sent"], s["again"], 100.0 * s["again"] / max(1, s["sent"]), s["held"], s["missing"],
            self.srtt * 1000)


class Bridge:
    def __init__(self, args, link):
        self.arq = None             # LocalArq, once the console names a game in ARQ_GAMES
        self.args = args
        self.link = link
        self.console_role = args.tm3_role   # 1 or 2 (Twisted Metal III); the server's MATCH sets it
        self.role_sent = -1e9
        self.role_warned = False
        self.tm3_timer = None
        self.tm3_timer_allowed = True
        self.tm3_paced = False
        self.mode_known = not args.auto     # auto: framed or hdlc, from the console's bytes
        self.sniff = bytearray()
        self.baud_bytes = 0
        # serial + auto mode: the rates to try, current first (only one = fixed)
        b0 = getattr(link, "baud", None)
        self.bauds = [b0] + [b for b in BAUDS if abs(b - b0) > b * 0.05]             if b0 and args.auto else [b0]
        # serial, no --baud given: fine-tune between 115200 and 117647 (see FINE_BAUDS)
        self.tuner = BaudTuner(self) if b0 and not args.baud_fixed else None
        self.peer = None
        self.server = None
        self.socks = {}             # address family -> UDP socket
        if args.server:
            h, p = parse_hostport(args.server)
            addrs = resolve(h, p, args.ip)
            if not addrs:
                raise SystemExit("cannot resolve %s for IPv%s" % (h, args.ip))
            for sa in addrs:        # one UDP socket per family; skip families this PC lacks
                if family_of(sa) not in self.socks:
                    try:
                        self.socks[family_of(sa)] = self.udp_socket(family_of(sa), args.udp_bind)
                    except OSError as e:
                        log("IPv%d unavailable here (%s): skipping %s"
                            % (6 if family_of(sa) == socket.AF_INET6 else 4, e, fmt(sa)))
            addrs = [sa for sa in addrs if family_of(sa) in self.socks]
            if not addrs:
                raise SystemExit("no usable address for %s" % h)
            transports = ["udp", "tcp"] if args.transport == "auto" else [args.transport]
            # routes are tried in order: every address over UDP, then every address over TCP
            self.routes = [(t, sa) for t in transports for sa in addrs]
            self.route_idx = 0
            self.transport, self.server = self.routes[0]
            self.route_error = False    # the current route failed locally (e.g. no IPv6 route)
            self.udp = self.socks[family_of(self.server)] if self.transport == "udp" \
                else next(iter(self.socks.values()))
            self.nonce = random.SystemRandom().randrange(1, 1 << 32)
            # queue key: None until the game is known (tag from the console, else --game)
            self.game = None
            self.key = None
            self.tag_seen = False
            if args.game or args.descent or args.nfs:
                self.set_game(args.game or ("descent" if args.descent else "nfs"), from_tag=False)
            self.matched = False
            self.last_console = 0.0     # monotonic time of the last byte from the console
            self.last_console_first = 0.0   # ... and of the first one
            self.last_server = 0.0      # monotonic time of the last datagram from the server
            self.waiting = None
            self.token = bytes(TOKEN_LEN)   # from the server's CHALLENGE; proves who we are
            self.transport = "tcp" if args.transport == "tcp" else "udp"
            self.tcp_sock = None
            self.tcp_lock = threading.Lock()
            self.tcp_fail_since = None  # first failed TCP connect of the current streak
            self.tcp_target = None      # address the open TCP connection goes to
        else:
            if args.peer:
                h, p = parse_hostport(args.peer)
                self.peer = resolve(h, p, args.ip)[0]
            if args.udp_bind:
                fam = family_of(parse_hostport(args.udp_bind))
            else:
                fam = family_of(self.peer) if self.peer else socket.AF_INET
                args.udp_bind = "[::]:5099" if fam == socket.AF_INET6 else "0.0.0.0:5099"
            self.udp = self.socks[fam] = self.udp_socket(fam, args.udp_bind)
        self.fixed_peer = self.peer is not None
        self.parser = FrameParser()
        self.hbuf = bytearray()
        self.rng = random.Random(args.seed)
        self.q = []                 # (due, seq, datagram) for simulated delay
        self.qlock = threading.Condition()
        self.seq = 0
        self.last_ctrl = None
        self.stats = dict(ser_frames=0, udp_tx=0, udp_rx=0, udp_bad=0, dropped=0,
                          ser_bytes_in=0, ser_bytes_out=0, types={})
        self.running = True
        self.rx_lock = threading.Lock()
        # --redundancy: our recent frames, and what the peer bridge's stream delivered so far
        self.red_sid = random.SystemRandom().randrange(1, 1 << 32)
        self.red_seq = 0
        self.red_hist = []          # last N frames sent, oldest first
        self.red_peer_sid = None
        self.red_peer_hi = 0        # highest peer frame number delivered to the console
        self.stats.update(red_recovered=0, red_lost=0, red_dup=0)
        self.nfs_beacon, self.nfs_beacon_t = None, 0.0
        self.nfs_feed = None        # NfsFeed, once the console is known to run NFS
        self.nfs_sent = {}          # without it (sio1pb): NFS frame -> time last written (NFS_DEDUP)
        self.stats["nfs_dup"] = 0
        self.dump = open(args.dump, "a", buffering=1) if args.dump else None
        self.dump_lock = threading.Lock()
        if args.nfs:
            self.nfs_pace()

    def set_game(self, game, from_tag=True):
        """Pick the queue. A tag from the console overrides --game; a new game leaves the match."""
        if from_tag:
            self.tag_seen = True
        if game == self.game:
            return
        old = self.game
        self.game = game
        a = self.args
        if a.idle_auto and not a.descent and not a.nfs:
            a.idle = DESCENT_IDLE if game == TM3 else DEFAULT_IDLE
        if old is not None:
            log("console says game %s (was %s): changing queue" % (game, old))
            if self.matched:
                self.server_control(K_LEAVE)
                self.unmatch()
            self.waiting = None
        elif from_tag:
            log("console says game %s" % game)
        self.update_key()

    def update_key(self):
        """Queue key, once both the game and the link layer are known (else None: not queued)."""
        if not self.server:
            return                  # direct --peer: no queue
        if self.game is None or not self.mode_known:
            self.key = None
            return
        # redundancy is a different datagram format: its own queue, so it never pairs with a
        # plain bridge. Marked in the game part, which the deployed server already accepts
        self.key = ("%s%s/%s/%d" % (self.game, ".r" if self.args.redundancy else "",
                                    self.mode_name(), VER)).encode("ascii")

    def sniff_mode(self, data):
        """Auto mode: find the console's link layer in its first bytes. Returns the bytes to
        process once it is known (everything sniffed so far), None while still unknown."""
        self.sniff += data
        del self.sniff[:-4096]
        self.baud_bytes += len(data)
        buf = bytes(self.sniff)
        mode = None
        if FrameParser().feed(buf):                     # A5 5A type len payload crc: psxnet
            mode = "framed"
        else:
            for part in buf.split(b"\x7e")[1:-1]:      # complete 7E-delimited frames
                f = hdlc_unstuff(b"\x7e" + part + b"\x7e")
                if len(f) >= 4 and crc16(f[:-2]) == (f[-2] << 8 | f[-1]):
                    mode = "hdlc"
                    break
            else:
                # Descent: AA-terminated packets with a Fletcher checksum (two in a row, so
                # random bytes never pass)
                if sum(map(aa_valid, aa_packets(buf)[0])) >= 2:
                    mode = "descent"
                # The Need for Speed: two good frames, or the link menu's beacon runs
                elif b"a" * 16 in buf or b"b" * 16 in buf or \
                        sum(k == "f" for k, _ in nfs_items(buf)[0]) >= 2:
                    mode = "nfs"
        if mode is None:
            if len(self.bauds) > 1 and self.baud_bytes >= BAUD_SWITCH_BYTES:
                # bytes that make no sense at this rate: the game may use another one
                self.bauds.append(self.bauds.pop(0))
                self.link.set_baud(self.bauds[0])
                log("console traffic not recognised at this baud rate: trying %d" % self.bauds[0])
                self.sniff.clear()
                self.baud_bytes = 0
            return None
        a = self.args
        if mode in ("hdlc", "descent", "nfs"):
            a.hdlc = a.raw = True       # one link packet per datagram, with redundancy
            a.descent = mode == "descent"
            a.nfs = mode == "nfs"
            if a.nfs:
                self.nfs_pace()
            if (a.descent or a.nfs) and a.idle_auto:
                a.idle = DESCENT_IDLE       # NFS: silent through its loading screens
        if a.redundancy is None:
            a.redundancy = 2 if a.hdlc else 0
        self.mode_known = True
        if len(self.bauds) > 1:
            log("serial baud: %d" % self.link.baud)
        log("console link layer: %s%s" % (mode, " (redundancy %d)" % a.redundancy
                                          if a.redundancy else ""))
        self.update_key()
        if a.descent and self.server:
            self.set_game("descent")    # the AA framing is Descent's own: no tag needed
        if a.nfs and self.server:
            self.set_game("nfs")        # likewise NFS's frames and beacons
        self.sniff.clear()
        return buf

    def dump_line(self, tag, data):
        """--dump: C> bytes from the console, <P bytes from the peer written to the console."""
        with self.dump_lock:
            self.dump.write("%.3f %s %s" % (time.time(), tag, bytes(data).hex(" ")) + chr(10))

    def nfs_pace(self):
        """NFS reads its port 8 bytes at a time and closes it in between: write to the console in
        8-byte steps, see NFS_GAP (a real PS1 or a raw emulator; behind sio1pb --credit the
        adapter paces itself)."""
        if isinstance(self.link, TcpLink) and self.link.srv is not None:
            return                  # --tcp-listen: sio1pb in front does the pacing
        if isinstance(self.link, SerialLink):
            for nominal, real in NFS_SERIAL_BAUDS.items():
                if abs(self.link.baud - nominal) < nominal * 0.05 and self.link.baud != real:
                    self.link.set_baud(real)
                    log("NFS: serial baud %d (the PS1's real rate for %d)" % (real, nominal))
            gap = NFS_GAP + 80.0 / self.link.baud       # 8 bytes, 10 bits each
        else:
            gap = NFS_GAP
        if self.nfs_feed is None:
            self.nfs_feed = NfsFeed(self.link.write, gap)
        log("NFS: writes to the console 8 bytes every %.0f ms" % (gap * 1000))

    def check_tag(self, frame, hdlc):
        if not self.args.hdlc and self.args.raw:
            return
        g = game_tag(frame, hdlc)
        if g is None:
            return
        if g != TM3 and self.tm3_timer is not None:
            self.tm3_timer.close()
            self.tm3_timer = None
            if self.tm3_paced:
                self.link.start_pace(self.link.PACE_CHUNK, self.link.PACE_GAP)
                self.link.pace = self.args.pace == "on" or (self.args.pace == "auto" and g in PACE_GAMES)
                self.tm3_paced = False
        if self.server:
            self.set_game(g)
        if g == TM3:
            if self.tm3_timer is None:
                self.tm3_timer = WindowsTimer(enabled=self.tm3_timer_allowed)
                log("Twisted Metal III: process timer1ms=%s" % self.tm3_timer.active)
            if isinstance(self.link, TcpLink) and self.link.pace and not self.tm3_paced:
                self.link.start_pace(TM3_PACE_CHUNK, TM3_PACE_GAP)
                self.tm3_paced = True
                log("Twisted Metal III: emulator writes %d bytes / %.2fms, timer1ms=%s"
                    % (TM3_PACE_CHUNK, TM3_PACE_GAP * 1000, self.tm3_timer.active))
            if self.console_role:
                if time.monotonic() - self.role_sent > TM3_ROLE_GAP:
                    with self.rx_lock:      # the network side writes to the console too
                        self.send_role()
            elif not self.server and not self.role_warned:
                self.role_warned = True
                log("WARNING: Twisted Metal III without --server needs --tm3-role 1 on one side "
                    "and --tm3-role 2 on the other")

    def send_role(self):
        """Tell Twisted Metal III which console it is. Call with rx_lock held."""
        role = self.console_role        # another thread may clear it when the peer leaves
        if role:
            self.role_sent = time.monotonic()
            self.link.write(hdlc_frame(bytes((ord("H"), TM3_TAG, role))))

    def mode_name(self):
        if not self.mode_known:
            return "auto"
        if self.args.hdlc:
            return "hdlc"           # descent too: same datagram format, the game part differs
        return "raw" if self.args.raw else "framed"

    def send_hdlc(self, frame):
        """One link frame; with --redundancy the previous frames ride along."""
        n = self.args.redundancy
        if not n:
            self.send(K_RAW, frame)
            return
        self.red_seq += 1
        frames = self.red_hist + [frame]
        while len(frames) > 1 and 10 + sum(2 + len(f) for f in frames) > RED_MAX_BODY:
            frames.pop(0)
        body = bytearray(struct.pack(">BIIB", RED_TAG, self.red_sid, self.red_seq, len(frames)))
        for f in frames:
            body += struct.pack(">H", len(f)) + f
        self.red_hist = (self.red_hist + [frame])[-n:]
        self.send(K_RAW, bytes(body))

    def recv_hdlc(self, body):
        """K_RAW from the peer bridge in --hdlc mode: list of link frames to give the console."""
        if not body or body[0] != RED_TAG:
            return [body]           # plain one-frame datagram
        if len(body) < 10:
            self.stats["udp_bad"] += 1
            return []
        sid, seq, count = struct.unpack(">IIB", body[1:10])
        frames, p = [], 10
        for _ in range(count):
            if p + 2 > len(body):
                break
            ln = struct.unpack(">H", body[p:p + 2])[0]
            frames.append(body[p + 2:p + 2 + ln])
            p += 2 + ln
        if len(frames) != count or p != len(body):
            self.stats["udp_bad"] += 1
            return []
        if sid != self.red_peer_sid:
            # a new peer bridge (or it restarted): its numbering starts over
            self.red_peer_sid = sid
            self.red_peer_hi = seq - count
        first = seq - count + 1
        out = []
        for i, f in enumerate(frames):
            n = first + i
            if n > self.red_peer_hi:    # older ones were delivered already
                out.append((n, f))
        if not out:
            self.stats["red_dup"] += 1
            return []
        if out[0][0] > self.red_peer_hi + 1:
            self.stats["red_lost"] += out[0][0] - self.red_peer_hi - 1
        self.stats["red_recovered"] += len(out) - 1
        self.red_peer_hi = out[-1][0]
        return [f for _, f in out]

    @staticmethod
    def udp_socket(family, bind):
        s = socket.socket(family, socket.SOCK_DGRAM)
        if bind and family_of(parse_hostport(bind)) == family:
            host, port = parse_hostport(bind)
        else:
            # server mode needs no fixed local port: the NAT maps whatever port we pick
            host, port = ("::" if family == socket.AF_INET6 else "0.0.0.0"), 0
        if family == socket.AF_INET6:
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        s.bind((host, port))
        s.setblocking(False)
        return s

    # --- outgoing with optional impairment
    def send(self, kind, payload):
        if not self.peer:
            return
        dg = MAGIC + bytes((VER, kind)) + payload
        a = self.args
        if kind in (K_FRAME, K_RAW) and a.sim_loss and self.rng.random() * 100 < a.sim_loss:
            self.stats["dropped"] += 1
            return
        copies = 2 if (a.sim_dup and self.rng.random() * 100 < a.sim_dup) else 1
        for _ in range(copies):
            delay = a.sim_delay / 1000.0
            if a.sim_jitter:
                delay += self.rng.uniform(0, a.sim_jitter / 1000.0)
            if delay <= 0:
                self._sendto(dg)
            else:
                with self.qlock:
                    self.seq += 1
                    # jitter varies the delay but keeps datagram order (real paths rarely
                    # reorder; independent random delays would reorder constantly)
                    due = max(time.monotonic() + delay, getattr(self, "last_due", 0.0))
                    self.last_due = due
                    heapq.heappush(self.q, (due, self.seq, dg))
                    self.qlock.notify()

    def _sendto(self, dg):
        peer = self.peer
        if peer is None:            # server mode: unpaired while the datagram sat in the delay queue
            return
        if self.server:
            self.server_send(dg)
            return
        try:
            self.udp.sendto(dg, peer)
            self.stats["udp_tx"] += 1
        except OSError as e:
            log("udp send error: %s" % e)

    def delay_thread(self):
        while self.running:
            with self.qlock:
                while not self.q:
                    self.qlock.wait(0.5)
                    if not self.running:
                        return
                due, _, dg = self.q[0]
                now = time.monotonic()
                if due > now:
                    self.qlock.wait(due - now)
                    continue
                heapq.heappop(self.q)
            self._sendto(dg)

    # --- console side help (ARQ_GAMES)
    def to_console(self, frame):
        a = self.args
        if a.sim_console_loss and self.rng.random() * 100 < a.sim_console_loss:
            self.stats["console_lost"] = self.stats.get("console_lost", 0) + 1
            return
        self.link.write(frame)

    def console_backlog(self):
        return getattr(self.link, "pend_bytes", 0) or len(getattr(self.link, "pend", None) or b"")

    def start_arq(self, fr):
        if game_tag(fr, True) not in ARQ_GAMES:
            return
        if isinstance(self.link, SerialLink):
            # the PS1's real rate: the tuner only sees errors from the console, not towards it. It
            # still checks this rate, and goes back if the adapter cannot do it
            if self.tuner and len(self.tuner.res) < 2 and self.link.baud == FINE_BAUDS[0]:
                self.tuner = BaudTuner(self)
                self.tuner.switch(FINE_BAUDS[1])
            self.link.start_pace(ARQ_CHUNK, ARQ_GAP)
            log("serial baud %d, %d bytes every %.0f ms" % (self.link.baud, ARQ_CHUNK, ARQ_GAP * 1000))
        self.arq = LocalArq(self)
        log("lost frames are repeated to the console from here")

    # --- serial -> UDP
    def auto_pace(self, fr, hdlc):
        """--pace auto on --tcp-connect: pace only the games that need it (by the game tag)."""
        t = game_tag(fr, hdlc)
        if t is None:
            return
        self.link.pace = t in PACE_GAMES
        log("console game %s: writes to the emulator %s" % (t, "paced" if self.link.pace else "whole"))

    def serial_thread(self):
        while self.running:
            data = self.link.read()
            if data and self.dump:
                self.dump_line("C>", data)
            if self.args.raw:
                ctrl = self.link.control_in()
                if ctrl != self.last_ctrl:
                    self.last_ctrl = ctrl
                    self.send(K_CTRL, bytes((ctrl,)))
            if not data:
                continue
            if self.server:
                self.last_console = time.monotonic()
                if not self.last_console_first:
                    self.last_console_first = self.last_console
            self.stats["ser_bytes_in"] += len(data)
            if not self.mode_known:
                data = self.sniff_mode(data)
                if data is None:
                    continue
            if self.args.nfs:
                # NFS: one datagram per frame; beacon runs condensed to 8 bytes, at most every
                # NFS_BEACON_GAP (the menu sends them non-stop, faster than a peer drains them)
                self.hbuf += data
                items, rest = nfs_items(self.hbuf)
                del self.hbuf[:rest]
                if len(self.hbuf) > 64:
                    self.hbuf.clear()
                now = time.monotonic()
                for k, it in items:
                    if k == "b":
                        if it[0] == self.nfs_beacon and now - self.nfs_beacon_t < NFS_BEACON_GAP:
                            continue
                        self.nfs_beacon, self.nfs_beacon_t = it[0], now
                        it = it[:1] * 8
                    elif k == "f" and it[1] == 0x43 and it[2] != 0xFF and self.nfs_feed:
                        self.nfs_feed.nak(it[2])
                    self.send_hdlc(it)
                    self.stats["ser_frames"] += 1
                    self.stats["types"][k] = self.stats["types"].get(k, 0) + 1
                continue
            if self.args.descent:
                # Descent: AA xx-terminated packets -> one datagram each
                self.hbuf += data
                pkts, rest = aa_packets(self.hbuf)
                del self.hbuf[:rest]
                if len(self.hbuf) > 4096:       # no terminator in sight: not packets after all
                    self.hbuf.clear()
                for pk in pkts:
                    self.send_hdlc(pk)
                    self.stats["ser_frames"] += 1
                continue
            if self.args.hdlc:
                # Duke link layer: 7E-delimited frames -> one datagram per complete frame, so a
                # lost datagram costs exactly one frame (which the link layer retransmits)
                self.hbuf += data
                while True:
                    i = self.hbuf.find(b"\x7e")
                    if i < 0:
                        self.hbuf.clear()
                        break
                    j = self.hbuf.find(b"\x7e", i + 1)
                    if j < 0:
                        del self.hbuf[:i]
                        break
                    if j == i + 1:          # end flag of a previous frame followed by a start flag
                        del self.hbuf[:j]
                        continue
                    fr = bytes(self.hbuf[i:j + 1])
                    if getattr(self.link, "pace", False) is None:
                        self.auto_pace(fr, True)
                    if self.tuner and not self.args.descent and                             any(abs(self.link.baud - b) < b * 0.05 for b in FINE_BAUDS):
                        f = hdlc_unstuff(fr)
                        ok = len(f) >= 4 and crc16(f[:-2]) == (f[-2] << 8 | f[-1])
                        self.tuner.frames(ok, not ok)
                        if not self.hbuf:       # the tuner switched rate (input dropped)
                            break
                    self.check_tag(fr, True)
                    del self.hbuf[:j + 1]
                    if self.arq is None and self.args.local_arq:
                        self.start_arq(fr)
                    if self.arq is None or self.arq.from_console(fr):
                        self.send_hdlc(fr)
                    self.stats["ser_frames"] += 1
                continue
            if self.args.raw:
                self.send(K_RAW, data)
                continue
            e0 = self.parser.crc_errors
            frs = self.parser.feed(data)
            if self.tuner and any(abs(self.link.baud - b) < b * 0.05 for b in FINE_BAUDS):
                self.tuner.frames(len(frs), self.parser.crc_errors - e0)
            for fr in frs:
                if getattr(self.link, "pace", False) is None:
                    self.auto_pace(fr, False)
                self.stats["ser_frames"] += 1
                t = TYPE_NAMES.get(fr[2], str(fr[2]))
                self.stats["types"][t] = self.stats["types"].get(t, 0) + 1
                if self.args.verbose:
                    log("ser->udp %s len=%d" % (t, fr[3]))
                self.check_tag(fr, False)
                self.send(K_FRAME, fr)

    # --- UDP -> serial
    def udp_thread(self):
        socks = list(self.socks.values())
        while self.running:
            try:
                ready, _, _ = select.select(socks, [], [], 0.2)
            except OSError:
                time.sleep(0.2)
                continue
            for sk in ready:
                try:
                    dg, addr = sk.recvfrom(2048)
                except OSError:
                    continue    # would block, or Windows ICMP port unreachable
                if self.server and not any(t == "udp" and same_addr(addr, sa)
                                           for t, sa in self.routes):
                    self.stats["udp_bad"] += 1
                    continue
                self.incoming(dg, addr)

    def incoming(self, dg, addr):
        """A datagram from the peer (P2P), or from the server (addr = server, or "tcp")."""
        with self.rx_lock:          # UDP and TCP receivers may both be alive in auto mode
            self._incoming(dg, addr)

    def _incoming(self, dg, addr):
        if len(dg) < 4 or dg[:2] != MAGIC or dg[2] != VER:
            self.stats["udp_bad"] += 1
            return
        if self.server:
            if not self.server_datagram(dg[3], dg[4:]):
                return
        elif self.fixed_peer and not same_addr(addr, self.peer):
            if addr[0] != self.peer[0]:
                self.stats["udp_bad"] += 1
                return
            self.peer = addr        # same host, NAT changed the port
        elif not self.fixed_peer and not same_addr(addr, self.peer):
            log("peer is %s" % fmt(addr))
            self.peer = addr
        self.stats["udp_rx"] += 1
        kind, body = dg[3], dg[4:]
        if kind == K_FRAME:
            if len(body) >= 6 and body[:2] == SOF and len(body) == 6 + body[3] \
                    and crc16(body[2:4 + body[3]]) == (body[-2] << 8 | body[-1]):
                self.link.write(body)
                self.stats["ser_bytes_out"] += len(body)
            else:
                self.stats["udp_bad"] += 1
        elif kind == K_RAW:
            # before our console has talked (auto mode), raw data from the peer is hdlc:
            # auto never picks the plain raw tunnel
            for f in (self.recv_hdlc(body) if self.args.hdlc or not self.mode_known else [body]):
                if self.nfs_feed:
                    for _, it in nfs_items(f)[0]:
                        self.nfs_feed.put(it)
                    if self.dump:
                        self.dump_line("<P", f)
                    self.stats["ser_bytes_out"] += len(f)
                    continue
                if self.args.nfs and f[:1] == b"\xbd":
                    now = time.monotonic()
                    if now - self.nfs_sent.get(f, -1.0) < NFS_DEDUP:
                        self.stats["nfs_dup"] += 1
                        continue
                    self.nfs_sent[f] = now
                    if len(self.nfs_sent) > 512:
                        self.nfs_sent = {k: t for k, t in self.nfs_sent.items() if now - t < NFS_DEDUP}
                if self.arq:
                    self.arq.from_peer(f)
                else:
                    self.to_console(f)
                if self.dump:
                    self.dump_line("<P", f)
                self.stats["ser_bytes_out"] += len(f)
        elif kind == K_CTRL and body:
            self.link.control_out(body[0])

    # --- server mode (matchserver.py)
    def server_datagram(self, kind, body):
        """Handle a datagram from the server. True = game data to deliver to the console."""
        self.last_server = time.monotonic()
        if kind in (K_FRAME, K_RAW, K_CTRL):
            return self.matched
        if kind == K_CHALLENGE and len(body) >= TOKEN_LEN:
            # first contact (or the server restarted): adopt the token and register right away
            self.token = bytes(body[:TOKEN_LEN])
            if not self.matched:
                self.server_control(K_QUEUE)
        elif kind == K_WAIT and body:
            if self.waiting != body[0]:
                self.waiting = body[0]
                log("queued for %s (%d waiting)" % (self.key.decode(), body[0]))
        elif kind == K_MATCH and len(body) >= 5:
            if not self.matched:
                peer_nonce, role = struct.unpack(">IB", body[:5])
                log("MATCH: paired with %08x (role %d), relaying through %s over %s"
                    % (peer_nonce, role, fmt(self.server), self.transport.upper()))
                self.waiting = None
                self.peer = self.server
                self.matched = True
                self.console_role = role + 1
                if self.game == TM3:
                    log("Twisted Metal III: this console is %d" % self.console_role)
                    self.send_role()        # before any frame from the peer
        elif kind == K_UNMATCH:
            if self.matched:
                log("peer left: back to the queue")
            self.unmatch()
        return False

    def unmatch(self):
        self.matched = False
        self.console_role = None
        self.peer = None            # send() drops game data until the next MATCH
        if self.args.raw:
            self.link.control_out(3)

    def server_control(self, kind):
        if kind == K_QUEUE and self.key is None:
            return                      # game not known yet: the matchmaker queues once it is
        payload = struct.pack(">I", self.nonce) + self.token
        if kind == K_QUEUE:
            payload += bytes((len(self.key),)) + self.key
        self.server_send(MAGIC + bytes((VER, kind)) + payload)

    def server_send(self, dg):
        if self.transport == "udp":
            try:
                self.socks[family_of(self.server)].sendto(dg, self.server)
                self.stats["udp_tx"] += 1
            except (BlockingIOError, InterruptedError):
                pass
            except OSError as e:
                if not self.route_error:
                    log("cannot send to %s: %s" % (fmt(self.server), e))
                self.route_error = True     # e.g. no IPv6 route here: try the next address
            return
        with self.tcp_lock:
            s = self.tcp_sock
            if s is None:
                return                  # tcp_thread is (re)connecting; control is resent anyway
            try:
                s.sendall(struct.pack(">H", len(dg)) + dg)
                self.stats["udp_tx"] += 1
            except OSError:
                self._tcp_close("send failed")

    def _tcp_close(self, why):
        """Caller holds tcp_lock."""
        if self.tcp_sock is not None:
            try:
                self.tcp_sock.close()
            except OSError:
                pass
            self.tcp_sock = None
            log("TCP connection to the server closed (%s)" % why)

    def tcp_thread(self):
        """Keeps one TCP connection to the server while the transport is TCP, and reads it."""
        backoff = 1.0
        rbuf = bytearray()
        while self.running:
            if self.transport != "tcp":
                with self.tcp_lock:
                    self._tcp_close("switched to UDP")
                time.sleep(0.2)
                continue
            if self.tcp_sock is not None and not same_addr(self.tcp_target, self.server):
                with self.tcp_lock:
                    self._tcp_close("switched to %s" % fmt(self.server))
            s = self.tcp_sock
            needed = self.matched or time.monotonic() - self.last_console < self.args.idle
            if s is None and not needed:
                # console idle: no connection (the server closes ones that never register)
                time.sleep(0.2)
                continue
            if s is None:
                target = self.server
                try:
                    s = socket.create_connection(target[:2], timeout=3)
                except OSError as e:
                    if self.tcp_fail_since is None:
                        self.tcp_fail_since = time.monotonic()
                        log("cannot connect to %s over TCP: %s" % (fmt(target), e))
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 8.0)
                    continue
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                s.settimeout(0.5)
                rbuf.clear()
                backoff = 1.0
                self.tcp_fail_since = None
                with self.tcp_lock:
                    self.tcp_sock = s
                    self.tcp_target = target
                log("connected to the server over TCP (%s)" % fmt(target))
                # (re)register at once: QUEUE when waiting, KEEP rebinds a running match
                if self.matched:
                    self.server_control(K_KEEP)
                elif time.monotonic() - self.last_console < self.args.idle:
                    self.server_control(K_QUEUE)
            try:
                data = s.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                data = b""
            if not data:
                with self.tcp_lock:
                    if self.tcp_sock is s:
                        self._tcp_close("closed by the server")
                continue
            rbuf += data
            while len(rbuf) >= 2:
                n = (rbuf[0] << 8) | rbuf[1]
                if n < 4 or n > MAX_SERVER_DG:
                    with self.tcp_lock:
                        if self.tcp_sock is s:
                            self._tcp_close("bad frame from the server")
                    rbuf.clear()
                    break
                if len(rbuf) < 2 + n:
                    break
                dg = bytes(rbuf[2:2 + n])
                del rbuf[:2 + n]
                self.incoming(dg, "tcp")

    def next_route(self, why):
        """Move to the next (transport, address) of the server."""
        self.route_idx = (self.route_idx + 1) % len(self.routes)
        if self.matched:
            self.unmatch()
        self.transport, self.server = self.routes[self.route_idx]
        self.route_error = False
        self.tcp_fail_since = None
        log("%s: trying %s over %s" % (why, fmt(self.server), self.transport.upper()))

    def route_list(self):
        return ", ".join("%s %s" % (t.upper(), fmt(sa)) for t, sa in self.routes)

    def matchmaker_thread(self):
        """QUEUE while the console is talking and unpaired, KEEP while paired, LEAVE when idle."""
        a = self.args
        last = 0.0
        idle_logged = True
        started = time.monotonic()
        quiet_console_warned = False
        queue_since = None          # when we started queueing without any answer yet
        no_answer_warned = False
        tag_warned = False
        tried = 0                   # routes tried in a row without an answer
        while self.running:
            time.sleep(0.1)
            now = time.monotonic()
            active = now - self.last_console < a.idle
            if not quiet_console_warned and self.last_console == 0.0 and now - started > 10:
                quiet_console_warned = True
                log("WARNING: nothing received from the console yet. Is the game in its link/"
                    "multiplayer screen, and are TX/RX/GND (and CTS) wired? Not queued until it talks")
            if active and self.key is None:
                # console talking, but no tag yet (and no --game): never queue under a guess
                if not tag_warned and now - self.last_console_first > 5:
                    tag_warned = True
                    if not self.mode_known:
                        log("WARNING: the console's link traffic is neither psxnet frames nor "
                            "7E-delimited frames. For the original netcode use --raw --game NAME")
                    elif self.game is None:
                        log("WARNING: the console sent no game tag. Images built before the tag "
                            "need --game NAME (one of: %s)" % ", ".join(sorted(GAME_TAGS.values())))
                continue
            if active and not self.matched:
                if queue_since is None:
                    queue_since = now
                answered = self.last_server > queue_since
                wait = 5 if self.transport == "udp" else 10
                if not answered and (self.route_error or now - queue_since > wait):
                    if len(self.routes) > 1:
                        tried += 1
                        if tried >= len(self.routes) and not no_answer_warned:
                            no_answer_warned = True
                            log("WARNING: the server answered on none of: %s. Check that "
                                "matchserver.py is running and that the port is open in the server "
                                "firewall / cloud security rules (for IPv6 too, if it has an "
                                "IPv6 address)" % self.route_list())
                        self.next_route("unreachable" if self.route_error
                                        else "no answer for %ds" % wait)
                        queue_since = now
                        continue
                    if not no_answer_warned:
                        no_answer_warned = True
                        log("WARNING: no answer from the server %s over %s. Check that "
                            "matchserver.py is running there and that the port is open for %s in "
                            "the server firewall / cloud security rules"
                            % (fmt(self.server), self.transport.upper(), self.transport.upper()))
                elif answered:
                    tried = 0
                    if no_answer_warned:
                        no_answer_warned = False
                        log("server answered on %s over %s"
                            % (fmt(self.server), self.transport.upper()))
            else:
                queue_since = None
            if self.matched and not active:
                log("console idle for %.0fs: leaving the match" % a.idle)
                self.server_control(K_LEAVE)
                self.unmatch()
            if self.matched and now - self.last_server > a.server_timeout:
                log("no answer from the server for %.0fs: re-queueing" % a.server_timeout)
                self.unmatch()
            if not active:
                if not idle_logged:
                    log("console idle: not queued")
                    idle_logged = True
                    self.waiting = None
                continue
            idle_logged = False
            # first QUEUE right away when the console wakes up, then once a second
            if now - last >= 1.0:
                last = now
                self.server_control(K_KEEP if self.matched else K_QUEUE)

    def keepalive_thread(self):
        while self.running:
            if self.peer:
                try:
                    self.udp.sendto(MAGIC + bytes((VER, K_KEEP)), self.peer)
                except OSError:
                    pass
            time.sleep(1.0)

    def stats_thread(self):
        while self.running:
            time.sleep(self.args.stats)
            s = self.stats
            red = ""
            if self.args.redundancy:
                red = " | redundancy: recovered %d, lost %d" % (s["red_recovered"], s["red_lost"])
            if self.args.nfs:
                q = self.nfs_feed
                red += " | nfs duplicates dropped %d" % (q.dups if q else s["nfs_dup"])
                if q:
                    red += " | queued %d B, dropped %d" % (q.bytes, q.drops)
            if getattr(self.link, "pace", False):
                red += " | paced: backlog %d, dropped %d" % (self.link.pend_bytes, self.link.pace_drops)
            if self.arq:
                red += self.arq.report()
            log("ser frames %d (%s) | udp tx %d rx %d bad %d | sim-dropped %d | crc err %d junk %d%s"
                % (s["ser_frames"], ",".join("%s:%d" % kv for kv in sorted(s["types"].items())),
                   s["udp_tx"], s["udp_rx"], s["udp_bad"], s["dropped"],
                   self.parser.crc_errors, self.parser.junk, red))

    def run(self):
        threads = [self.serial_thread, self.udp_thread, self.delay_thread,
                   self.matchmaker_thread if self.server else self.keepalive_thread]
        if self.server and any(t == "tcp" for t, _ in self.routes):
            threads.append(self.tcp_thread)
        if self.args.stats:
            threads.append(self.stats_thread)
        for t in threads:
            threading.Thread(target=t, daemon=True).start()
        if self.server:
            where = "server routes [%s] game %s" % (
                self.route_list(), self.key.decode() if self.key else "(from the console's tag)")
        else:
            where = "peer " + (fmt(self.peer) if self.peer else "(learn from first packet)")
        log("bridge up: serial=%s udp=%s %s mode=%s" % (
            self.link.name, " ".join(fmt(sk.getsockname()) for sk in self.socks.values()), where,
            self.mode_name() + (" x%d" % (self.args.redundancy + 1) if self.args.redundancy else "")))
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            if self.server:
                self.server_control(K_LEAVE)
            self.running = False
        finally:
            if self.tm3_timer is not None:
                self.tm3_timer.close()


def log(msg):
    sys.stderr.write(time.strftime("%H:%M:%S ") + msg + "\n")
    sys.stderr.flush()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--serial", metavar="PORT", help="COM3, /dev/ttyUSB0 ...")
    g.add_argument("--tcp-listen", metavar="[HOST:]PORT", help="serial side is a TCP server")
    g.add_argument("--tcp-connect", metavar="HOST:PORT", help="serial side is a TCP client")
    ap.add_argument("--baud", type=int, default=None,
                    help="fixed serial baud. Without it the bridge starts at 115200 and finds the "
                         "rate itself: 38400 (Descent) when the console's traffic makes no sense, "
                         "and 115200 or 117647 (the PS1 patches run 117600) by the CRC error rate, "
                         "measured once at the start")
    ap.add_argument("--udp-bind", default=None, metavar="[HOST:]PORT",
                    help="local UDP socket (default 0.0.0.0:5099; any free port with --server)")
    w = ap.add_mutually_exclusive_group()
    w.add_argument("--peer", metavar="HOST:PORT", help="other bridge; omit to learn it from the first packet")
    w.add_argument("--server", metavar="HOST:PORT",
                   help="matchserver.py: automatic pairing + relay, no port opened on this side")
    ap.add_argument("--game", metavar="NAME",
                    help="with --server: only pair with bridges of the same game (doom, finaldoom, "
                         "duke, duke-ds, wipeoutxl, sfrush). Not needed for images that send the "
                         "game tag (the console's tag wins); required with --raw")
    ap.add_argument("--ip", choices=("auto", "4", "6"), default="auto",
                    help="address family for --server/--peer (auto = IPv6 and IPv4, in the "
                         "system's preference order)")
    ap.add_argument("--transport", choices=("auto", "udp", "tcp"), default="auto",
                    help="with --server: how to reach it (auto = UDP, TCP if UDP is unanswered)")
    ap.add_argument("--idle", type=float, default=None, metavar="SEC",
                    help="with --server: console silent this long = left the link screen (default "
                         "15; Descent 300, its menus send nothing; NFS and Twisted Metal III 300, "
                         "for their loading screens)")
    ap.add_argument("--server-timeout", type=float, default=8, metavar="SEC",
                    help="with --server: nothing from the server this long while paired = re-queue")
    ap.add_argument("--raw", action="store_true", help="raw byte tunnel + control lines (original netcode)")
    ap.add_argument("--hdlc", action="store_true",
                    help="force the Duke/Rush/WipEout link layer: one 7E-delimited frame per "
                         "datagram. Without --hdlc/--raw the bridge detects framed or hdlc itself")
    ap.add_argument("--descent", action="store_true",
                    help="force the Descent link layer (AA-terminated packets, one per datagram). "
                         "Without it the bridge detects Descent itself")
    ap.add_argument("--nfs", action="store_true",
                    help="force The Need for Speed's link layer (19200 baud). Without it the bridge "
                         "detects NFS itself")
    ap.add_argument("--redundancy", type=int, default=None, metavar="N",
                    help="hdlc: each datagram also carries the N previous frames (0-4, default 2), "
                         "so a lost datagram is recovered by the next one. Both bridges need the "
                         "same setting")
    ap.add_argument("--pace", choices=("auto", "on", "off"), default="auto",
                    help="TCP console side: write to it a couple of bytes at a time, below the "
                         "cable's own rate (PCSX-Redux SIO1 drops a frame written at once). auto = "
                         "with --tcp-connect, only once the emulator's frames name a game in "
                         "PACE_GAMES (thps, thps2, thps3, thps4, twistedmetal3); other games keep whole-frame writes")
    ap.add_argument("--tm3-role", type=int, choices=(1, 2), default=None,
                    help="Twisted Metal III without --server: 1 on one side, 2 on the other "
                         "(with --server the pairing decides)")
    ap.add_argument("--no-local-arq", dest="local_arq", action="store_false",
                    help="THPS: do not repeat lost frames to the console from this bridge")
    ap.add_argument("--sim-console-loss", type=float, default=0, metavar="PCT",
                    help="lose this %% of the frames written to the console")
    ap.add_argument("--sim-delay", type=float, default=0, metavar="MS", help="extra one-way delay")
    ap.add_argument("--sim-jitter", type=float, default=0, metavar="MS", help="random extra delay 0..MS")
    ap.add_argument("--sim-loss", type=float, default=0, metavar="PCT", help="drop this %% of datagrams")
    ap.add_argument("--sim-dup", type=float, default=0, metavar="PCT", help="duplicate this %% of datagrams")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--dump", metavar="FILE",
                    help="log every byte from the console (C>) and to it (<P), with timestamps")
    ap.add_argument("--stats", type=float, default=5, metavar="SEC", help="stats interval (0 = off)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    args.baud_fixed = args.baud is not None
    if args.baud is None:
        args.baud = 115200
    args.auto = not (args.hdlc or args.raw or args.descent or args.nfs)
    if args.nfs:
        args.hdlc = True
    args.idle_auto = args.idle is None
    if args.idle is None:
        args.idle = DESCENT_IDLE if args.descent or args.nfs else DEFAULT_IDLE
    if args.descent:
        args.hdlc = True
    if args.hdlc:
        args.raw = True
    if args.redundancy is not None and not 0 <= args.redundancy <= 4:
        ap.error("--redundancy takes 0 to 4")
    if args.redundancy and args.raw and not args.hdlc:
        ap.error("--redundancy does not apply to --raw")
    if args.hdlc and args.redundancy is None:
        args.redundancy = 2
    if args.raw and not args.hdlc:
        args.redundancy = 0
    if args.server:
        import re
        longest = 24 if args.redundancy == 0 else 22    # the key adds ".r" with redundancy
        if args.raw and not args.hdlc and not args.game:
            ap.error("--server --raw needs --game NAME (raw mode carries no game tag)")
        if args.game is not None:
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,%d}" % longest, args.game):
                ap.error("--game NAME: letters, digits, _ . -, up to %d" % longest)
            args.game = args.game.lower()
        if args.tm3_role:
            ap.error("--tm3-role is for direct connections; the server assigns the roles")
    elif args.game:
        ap.error("--game only makes sense with --server")

    if args.pace == "on" and args.serial:
        ap.error("--pace is for the TCP console side (emulators)")
    if args.serial:
        link = SerialLink(args.serial, args.baud, 1)
    else:
        link = TcpLink(listen=args.tcp_listen, connect=args.tcp_connect,
                       lead_byte=args.hdlc or not args.raw,
                       pace={"on": True, "off": False}.get(args.pace,
                                                          None if args.tcp_connect else False))
    Bridge(args, link).run()


if __name__ == "__main__":
    main()
