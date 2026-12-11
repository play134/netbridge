"""Twisted Metal III role test: real bridges (and matchserver) with fake consoles on TCP that send
the game's line beacons. Each console must be told its role (frame 'H' 9 role), 1 on one side and 2
on the other, before any data from the peer; other games must never get that frame.

usage: test_tm3_role.py"""
import importlib.util
import pathlib
import socket
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).absolute().parents[1]
spec = importlib.util.spec_from_file_location("nb", ROOT / "netbridge.py")
nb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nb)
procs = []


def free_port():
    for _ in range(100):        # a port free for both TCP and UDP
        with socket.socket() as t, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
            t.bind(("127.0.0.1", 0))
            try:
                u.bind(t.getsockname())
                return t.getsockname()[1]
            except OSError:
                pass
    raise RuntimeError("no free port")


def spawn(script, *args):
    p = subprocess.Popen([sys.executable, str(ROOT / script), *args],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    procs.append(p)
    return p


class Console:
    """Fake console behind a bridge of its own: sends line beacons, records the frames it gets."""

    def __init__(self, tag, sid, *args):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        srv.settimeout(15)
        self.beacon = nb.hdlc_frame(bytes((0x4C, sid, tag << 2 | 3)))
        self.bridge = spawn("netbridge.py", "--tcp-connect", "127.0.0.1:%d" % srv.getsockname()[1],
                            "--stats", "0", *args)
        self.sock = srv.accept()[0]
        self.sock.settimeout(0.02)
        self.buf, self.got = bytearray(), []

    def step(self):
        self.sock.sendall(self.beacon)
        try:
            self.buf += self.sock.recv(4096)
        except socket.timeout:
            pass
        while True:
            i = self.buf.find(b"\x7e")
            j = self.buf.find(b"\x7e", i + 1)
            if i < 0 or j < 0:
                break
            f = nb.hdlc_unstuff(bytes(self.buf[i:j + 1]))
            del self.buf[:j if j == i + 1 else j + 1]
            if len(f) >= 4:
                assert nb.crc16(f[:-2]) == (f[-2] << 8 | f[-1]), "bad CRC " + f.hex()
                self.got.append(f[:-2])

    def roles(self):
        return [f[2] for f in self.got if f[0] == 0x48 and f[1] == 9]

    def peer_frames(self):
        return [f for f in self.got if f[0] == 0x4C]


def run(consoles, done, secs):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        for c in consoles:
            c.step()
        if done():
            return True
        time.sleep(0.03)
    return False


def paired(a, b):
    return lambda: all(len(c.roles()) >= 3 and c.peer_frames() for c in (a, b))


def check_pair(name, a, b):
    ra, rb = set(a.roles()), set(b.roles())
    assert len(ra) == len(rb) == 1 and ra | rb == {1, 2}, (name, ra, rb)
    print("PASS %s: roles %s / %s" % (name, ra, rb))


def main():
    port = free_port()
    server = "127.0.0.1:%d" % port
    spawn("matchserver.py", "--bind", server, "--stats", "0")
    time.sleep(1)
    for transport in ("udp", "tcp"):
        net = ("--server", server, "--transport", transport)
        a, b = Console(9, 7, *net), Console(9, 8, *net)
        assert run((a, b), paired(a, b), 20), "TM3 did not pair over " + transport
        check_pair("server " + transport, a, b)
        for c in (a, b):
            assert c.got[0][0] == 0x48, "peer data came before the role"
        # the first console's player leaves and another one arrives: roles must still differ
        a.bridge.kill()
        b.got.clear()
        c = Console(9, 9, *net)
        assert run((b, c), lambda: len(c.roles()) >= 3 and c.peer_frames(), 40), "no new match"
        b.got.clear()
        assert run((b, c), lambda: len(b.roles()) >= 3, 5)
        check_pair("new opponent " + transport, b, c)
        b.bridge.kill()
        c.bridge.kill()
    net = ("--server", server, "--transport", "udp")
    a, b = Console(6, 7, *net), Console(6, 8, *net)
    assert run((a, b), lambda: a.peer_frames() and b.peer_frames(), 20), "SF Rush did not pair"
    run((a, b), lambda: False, 1.5)
    assert not [f for c in (a, b) for f in c.got if f[0] == 0x48], "role sent to another game"
    print("PASS SF Rush: no role frame")
    pa, pb = free_port(), free_port()
    a = Console(9, 7, "--udp-bind", "127.0.0.1:%d" % pa, "--peer", "127.0.0.1:%d" % pb, "--tm3-role", "1")
    b = Console(9, 8, "--udp-bind", "127.0.0.1:%d" % pb, "--peer", "127.0.0.1:%d" % pa, "--tm3-role", "2")
    assert run((a, b), paired(a, b), 10), "direct connection failed"
    check_pair("direct", a, b)


if __name__ == "__main__":
    try:
        main()
    finally:
        for p in procs:
            p.kill()
