"""LocalArq test: two bridges in auto mode on fake COM ports; each has a console model of THPS-NET's
link layer (thps_link.c) that also loses receive bytes as a PS1 does: 8-byte FIFO, interrupts off
for blackout_ms every 60 ms. Checks that what each console accepts is the other's data, in order.

usage: test_localarq.py old|new blackout_ms secs [reboot_every_s] [extra bridge args]
(old = --no-local-arq; reboot: the first console restarts every so many seconds, 0 = never)"""
import sys, pathlib, types, threading, time, random, importlib.util, collections

mode, black, secs = sys.argv[1], float(sys.argv[2]) / 1000, float(sys.argv[3])
reboot = float(sys.argv[4]) if len(sys.argv) > 4 else 0
extra = sys.argv[5:]
PERIOD = 0.060
clock = time.perf_counter


class Serial:
    made = {}

    def __init__(self, port, baud, **k):
        self.baudrate = baud or 115200
        self.inb, self.l = bytearray(), threading.Lock()
        self.free, self.rx = 0, collections.deque()     # rx: (arrival time, byte) to the console
        self.cts = self.dsr = True
        Serial.made[port] = self

    @property
    def in_waiting(self):
        return len(self.inb)

    def read(self, n):
        if not self.inb:
            time.sleep(0.001)
        with self.l:
            d = bytes(self.inb[:n])
            del self.inb[:n]
        return d

    def reset_input_buffer(self):
        with self.l:
            self.inb.clear()

    def write(self, d):
        t = max(clock(), self.free)
        for b in d:
            t += 10 / self.baudrate
            self.rx.append((t, b))
        self.free = t


m = types.ModuleType("serial")
m.Serial = Serial
sys.modules["serial"] = m
spec = importlib.util.spec_from_file_location(
    "nb", pathlib.Path(__file__).absolute().parents[1] / "netbridge.py")
nb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nb)


def frame(t, v, p=b""):
    b = bytes((ord(t), v)) + p
    c = nb.crc16(b)
    o = bytearray(b"\x7e")
    for x in b + bytes((c >> 8, c & 255)):
        o += bytes((0x7D, x ^ 0x20)) if x in (0x7E, 0x7D) else bytes((x,))
    return bytes(o + b"\x7e")


class Console(threading.Thread):
    def __init__(self, port, bid, reboots):
        super().__init__(daemon=True)
        self.port, self.bid, self.reboots = port, bid, reboots
        self.peer, self.stop = None, False
        self.win, self.sentat, self.lat = {}, {}, []
        self.ep, self.eps = 0, []       # our numbering's serial number; what each one accepted
        self.total = self.retx = self.lost = self.bad = 0
        self.prog = 0
        self.reset()

    def reset(self):                    # link_reset()
        self.seq = self.una = self.exp = self.dup = self.n = 0
        self.ep += 1
        self.eps.append([])

    def out(self, f):
        with self.p.l:
            self.p.inb += f

    def flight(self):
        return (self.seq - self.una) & 255

    def resend(self):
        self.retx += 1
        self.prog = clock()
        for q in range(self.flight()):
            self.out(self.win[(self.una + q) & 255])

    def handle(self, f, now):
        t, v = chr(f[0]), f[1]
        if t == "B" and v != self.peer:
            self.peer = v
            self.reset()
            self.beat = 0
        elif t == "D" and self.peer is not None:
            if v == self.exp:
                self.eps[-1].append((f[2] << 8 | f[3], f[4] << 8 | f[5]))
                self.exp = (self.exp + 1) & 255
            self.out(frame("A", self.exp))
        elif t == "A":
            inf, adv = self.flight(), (v - self.una) & 255
            if adv == 0:
                if inf:
                    self.dup += 1
                    if self.dup >= 2:
                        self.dup = -inf - 2
                        self.resend()
            elif adv <= inf:
                self.dup, self.una, self.prog = 0, v, now
                self.lat.append(now - self.sentat[(v - 1) & 255])

    def run(self):
        while self.port not in Serial.made:
            time.sleep(0.01)
        self.p = Serial.made[self.port]
        buf, nxt, fifo, w = bytearray(), 0, 0, -1
        self.beat = 0
        st = rb = clock()
        rnd = random.Random(self.bid)
        while True:
            now = clock()
            if self.reboots and reboot and now - rb > reboot and not self.stop:
                rb, self.peer = now, None
                self.bid = self.bid + 2
                buf.clear()
                self.reset()
                self.beat = 0
            while self.p.rx and self.p.rx[0][0] <= now - 0.004:
                t, b = self.p.rx.popleft()
                k = int(t / PERIOD)
                if t - k * PERIOD < black:
                    if k != w:
                        w, fifo = k, 0
                    fifo += 1
                    if fifo > 8:
                        self.lost += 1
                        continue
                buf.append(b)
            while True:
                i = buf.find(b"\x7e")
                j = buf.find(b"\x7e", i + 1) if i >= 0 else -1
                if j < 0:
                    break
                if j == i + 1:
                    del buf[:j]
                    continue
                f = nb.hdlc_unstuff(bytes(buf[i:j + 1]))
                if len(f) < 4 or nb.crc16(f[:-2]) != (f[-2] << 8 | f[-1]):
                    self.bad += 1
                    del buf[:j]         # its end flag may be the next one's start
                    continue
                del buf[:j + 1]
                self.handle(f, now)
            if now - self.beat > 0.25:
                self.beat = now
                self.out(frame("P", 1 | 8 << 1))
                self.out(frame("B", self.bid))
            if self.flight() and now - self.prog > 0.333:
                self.resend()
            if now - st > 3 and self.peer is not None and not self.stop \
                    and now - nxt > 1 / 30 and self.flight() < 15:
                nxt = now
                f = frame("D", self.seq, self.ep.to_bytes(2, "big") + self.n.to_bytes(2, "big")
                          + rnd.randbytes(rnd.choice((4, 6, 6, 24))))
                if not self.flight():
                    self.prog = now
                self.win[self.seq], self.sentat[self.seq] = f, now
                self.seq = (self.seq + 1) & 255
                self.n += 1
                self.total += 1
                self.out(f)
            time.sleep(0.0005)


cs = [Console("COMA", 5, True), Console("COMB", 8, False)]
for c in cs:
    c.start()
for i, c in enumerate(cs):
    argv = ["nb", "--serial", c.port, "--udp-bind", "127.0.0.1:%d" % (6831 + i),
            "--peer", "127.0.0.1:%d" % (6832 - i), "--sim-delay", "25", "--stats", "5"] + extra \
        + (["--no-local-arq"] if mode == "old" else [])

    def go(a=argv):
        sys.argv = a
        nb.main()
    threading.Thread(target=go, daemon=True).start()
    time.sleep(0.4)
time.sleep(secs)
for c in cs:
    c.stop = True
time.sleep(4)
fail = False
for c, o in zip(cs, cs[::-1]):
    bad = [(k, x, e[max(0, x - 1):x + 2]) for k, e in enumerate(c.eps) for x in range(len(e))
           if e[x] != (e[0][0], x)]
    last = c.eps[-1]
    ok = not bad and len(last) == o.n and (not last or last[0][0] == o.ep)
    fail |= not ok
    l = sorted(c.lat)
    print("%s %s: %s | sent %d, resent by the console %d | rx bytes lost %d, bad crc %d | ack ms "
          "median %.0f p99 %.0f max %.0f" % (mode, c.port, "ok" if ok else "WRONG DATA", c.total,
          c.retx, c.lost, c.bad, l[len(l) // 2] * 1e3, l[int(len(l) * .99)] * 1e3, l[-1] * 1e3))
    if not ok:
        print("   wrong:", bad[:2], "last numbering: got", len(last), "of", o.n)
sys.exit(fail)
