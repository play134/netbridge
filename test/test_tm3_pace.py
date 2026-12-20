"""TM3 auto pacing, complete TCP byte stream and Windows timer lifetime."""
import importlib.util
import pathlib
import socket
import threading
import time
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).absolute().parents[1]
spec = importlib.util.spec_from_file_location("nb", ROOT / "netbridge.py")
nb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(nb)


class Timer:
    def __init__(self, result=0):
        self.result, self.calls = result, []

    def timeBeginPeriod(self, n):
        self.calls.append(("begin", n))
        return self.result

    def timeEndPeriod(self, n):
        self.calls.append(("end", n))


class RecordingSocket:
    def __init__(self, sock):
        self.sock, self.writes = sock, []

    def sendall(self, data):
        self.writes.append((time.perf_counter(), bytes(data)))
        self.sock.sendall(data)


def main():
    api = Timer()
    timer = nb.WindowsTimer(api)
    assert timer.active
    timer.close()
    timer.close()
    assert api.calls == [("begin", 1), ("end", 1)]
    api = Timer(1)
    timer = nb.WindowsTimer(api)
    timer.close()
    assert not timer.active and api.calls == [("begin", 1)]
    api = Timer()
    timer = nb.WindowsTimer(api, enabled=False)
    timer.close()
    assert not timer.active and not api.calls
    for tag, expected in ((9, True), (8, True), (6, False), (5, False), (10, False)):
        b = nb.Bridge.__new__(nb.Bridge)
        b.link = SimpleNamespace(pace=None)
        b.auto_pace(nb.hdlc_frame(bytes((ord("L"), 7, tag << 2))), True)
        assert b.link.pace is expected, tag

    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        link = nb.TcpLink(connect="127.0.0.1:%d" % server.getsockname()[1], pace=None)
        connection, _ = server.accept()
        with connection:
            connection.settimeout(10)
            recording = RecordingSocket(link.sock)
            link.sock = recording
            b = nb.Bridge.__new__(nb.Bridge)
            b.link = link
            b.args = SimpleNamespace(hdlc=True, raw=True, pace="auto")
            b.server = None
            b.console_role = 1
            b.role_sent = -1e9
            b.role_warned = False
            b.tm3_timer = None
            b.tm3_timer_allowed = True
            b.tm3_paced = False
            b.rx_lock = threading.Lock()
            beacon = nb.hdlc_frame(bytes((ord("L"), 7, 9 << 2)))
            b.auto_pace(beacon, True)
            b.check_tag(beacon, True)
            assert link.pace and not link.pace_min_gap
            assert link.pace_chunk == 2 and link.pace_gap == .00025
            first_timer = b.tm3_timer
            b.check_tag(beacon, True)
            assert b.tm3_timer is first_timer
            frames = [nb.hdlc_frame(b"P\x07" + bytes((i,)) + bytes(range(60))) for i in range(12)]
            expected = nb.hdlc_frame(b"H\x09\x01") + b"".join(frames)
            for frame in frames:
                link.write(frame)
            got = bytearray()
            while len(got) < len(expected):
                part = connection.recv(4096)
                assert part, "TCP side closed"
                got += part
            assert bytes(got) == expected
            assert all(len(data) <= 2 for _, data in recording.writes)
            assert not link.pace_drops
            b.check_tag(nb.hdlc_frame(bytes((ord("L"), 7, 6 << 2))), True)
            assert b.tm3_timer is None and not first_timer.active
            assert not link.pace and not link.pace_min_gap
            assert link.pace_chunk == link.PACE_CHUNK and link.pace_gap == link.PACE_GAP
            print("PASS TM3 pacing: %d bytes, max2/write, CRC stream intact, timer balanced" % len(got))


if __name__ == "__main__":
    main()
