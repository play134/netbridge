#!/usr/bin/env python3
"""
run_test.py - two nettest "consoles" talking through two netbridge.py instances on localhost.

  nettest A --tcp-- bridge A ==UDP (delay/jitter/loss)== bridge B --tcp-- nettest B

With --server the UDP leg goes through matchserver.py (automatic pairing, game "nettest").

Passes when both sides print identical loop hashes (and, with --desync, both report an error).
"""
import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.join(HERE, "..", "netbridge.py")
SERVER = os.path.join(HERE, "..", "matchserver.py")
EXE = os.path.join(HERE, "nettest.exe" if os.name == "nt" else "nettest")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay", type=float, default=0, help="one-way ms added by each bridge")
    ap.add_argument("--jitter", type=float, default=0)
    ap.add_argument("--loss", type=float, default=0)
    ap.add_argument("--dup", type=float, default=0)
    ap.add_argument("--loops", type=int, default=3)
    ap.add_argument("--frames", type=int, default=200)
    ap.add_argument("--desync", action="store_true", help="inject a desync in loop 1")
    ap.add_argument("--base", type=int, default=7000, help="base port")
    ap.add_argument("--server", action="store_true",
                    help="pair the bridges through matchserver.py instead of --peer")
    ap.add_argument("--transport", default="udp", metavar="A[,B]",
                    help="with --server: bridge transport(s): udp, tcp or auto; 'udp,tcp' = mixed")
    ap.add_argument("--server-args", default="", help="extra matchserver.py arguments, e.g. --no-udp")
    ap.add_argument("--server-bind", default="127.0.0.1", help="matchserver bind host, e.g. [::]")
    ap.add_argument("--server-host", default="127.0.0.1", metavar="A[,B]",
                    help="host each bridge uses for the server, e.g. '[::1],127.0.0.1' or localhost")
    a = ap.parse_args()
    tr = a.transport.split(",")
    tr = tr * 2 if len(tr) == 1 else tr
    hosts = a.server_host.split(",")
    hosts = hosts * 2 if len(hosts) == 1 else hosts

    sim = ["--sim-delay", str(a.delay), "--sim-jitter", str(a.jitter),
           "--sim-loss", str(a.loss), "--sim-dup", str(a.dup), "--stats", "2"]
    b = a.base
    procs = []
    try:
        if a.server:
            procs.append(subprocess.Popen(
                [sys.executable, SERVER, "--bind", "%s:%d" % (a.server_bind, b + 100), "--stats", "5"]
                + a.server_args.split(),
                stderr=open(os.path.join(HERE, "matchserver.log"), "w")))
        for i, (me, other, tcp, seed) in enumerate(((b + 101, b + 102, b + 1, 11),
                                                    (b + 102, b + 101, b + 2, 22))):
            route = (["--server", "%s:%d" % (hosts[i], b + 100), "--game", "nettest",
                      "--transport", tr[i]] if a.server
                     else ["--udp-bind", "127.0.0.1:%d" % me, "--peer", "127.0.0.1:%d" % other])
            procs.append(subprocess.Popen(
                [sys.executable, BRIDGE, "--tcp-listen", "127.0.0.1:%d" % tcp,
                 "--seed", str(seed)] + route + sim,
                stderr=open(os.path.join(HERE, "bridge_%d.log" % tcp), "w")))
        time.sleep(1.0)
        extra = [str(a.loops), str(a.frames)] + (["1"] if a.desync else [])
        t0 = time.time()
        games = [subprocess.Popen([EXE, str(b + 1), "11"] + extra, stdout=subprocess.PIPE, text=True),
                 subprocess.Popen([EXE, str(b + 2), "22"] + extra, stdout=subprocess.PIPE, text=True)]
        outs = [g.communicate(timeout=600)[0] for g in games]
        dt = time.time() - t0
    finally:
        for p in procs:
            p.kill()

    for name, o in zip("AB", outs):
        print("---- console %s" % name)
        print(o.strip())
    hashes = [[l for l in o.splitlines() if l.startswith("loop")] for o in outs]
    print("---- %.1fs" % dt)
    if a.desync:
        ok = all(any("net error" in l for l in h) for h in hashes)
        print("PASS: desync detected on both sides" if ok else "FAIL: desync not detected")
    else:
        ok = hashes[0] == hashes[1] and len(hashes[0]) == a.loops and not any("error" in o for o in outs)
        print("PASS: identical simulation on both consoles" if ok else "FAIL: simulations differ")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
