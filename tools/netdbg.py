#!/usr/bin/env python3
"""
netdbg.py - read the psxnet debug block from running PCSX-Redux instances (WebServer enabled).

  python netdbg.py [--ports 8081,8082] --map PSXDOOM-RE/PSXDOOM/main.map [--watch SEC]

Symbol addresses come from the linker map, so rebuilding the game needs no edits here.
"""
import argparse
import os
import re
import struct
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DBG_FIELDS = ("magic tx_hello tx_start tx_tics tx_drops rx_hello rx_start rx_tics rx_abort "
              "connect_loops connect_vbl err_count err_code err_frame err_epoch err_my_cs "
              "err_peer_cs err_cs_frame epoch frame rem_next loc_next peer_ack role delay "
              "phase barrier_vbl").split()
STATS_FIELDS = "rtt_vbl delay stalls stall_vbls packets_tx packets_rx crc_errors".split()
WORDS = ("sio_irq_count", "sio_rx_bytes", "sio_rx_overflow", "sio_line_errors",
         "consoleplayer", "netgame", "gametic", "ticon")
ERR = {0: "-", 1: "CANCEL", 2: "TIMEOUT", 3: "DESYNC", 4: "ABORTED"}
PHASE = {0: "idle", 1: "connect", 2: "barrier", 3: "wait-frame", 4: "end-loop"}


def load_map(path):
    syms = {}
    for line in open(path, encoding="latin-1"):
        m = re.match(r"\s*([0-9A-Fa-f]{8})\s+(\w+)\s*$", line)
        if m:
            syms[m.group(2)] = int(m.group(1), 16)
    return syms


def ram(port):
    with urllib.request.urlopen("http://127.0.0.1:%d/api/v1/cpu/ram/raw" % port, timeout=20) as r:
        return r.read()


def u32(mem, addr, n=1):
    off = addr & 0x1FFFFF
    return struct.unpack_from("<%dI" % n, mem, off)


def snapshot(port, syms):
    mem = ram(port)
    d = dict(zip(DBG_FIELDS, u32(mem, syms["net_debug"], len(DBG_FIELDS))))
    s = dict(zip(STATS_FIELDS, struct.unpack_from("<7i", mem, syms["net_stats"] & 0x1FFFFF)))
    w = {k: u32(mem, syms[k])[0] for k in WORDS if k in syms}
    tb = u32(mem, syms["ticbuttons"], 2)
    vb = u32(mem, syms["vblsinframe"], 2)
    return d, s, w, tb, vb


def show(port, syms):
    try:
        d, s, w, tb, vb = snapshot(port, syms)
    except Exception as e:
        print(":%d  unreachable (%s)" % (port, e))
        return
    print(":%d player %d  phase %-10s epoch %d frame %d rem %d loc %d ack %d delay %d rtt %d" % (
        port, w.get("consoleplayer", -1), PHASE.get(d["phase"], d["phase"]), d["epoch"], d["frame"],
        d["rem_next"], d["loc_next"], d["peer_ack"], d["delay"], s["rtt_vbl"]))
    print("       connect: loops %d vbl %d | tx hello %d start %d tics %d drops %d | rx hello %d start %d tics %d abort %d" % (
        d["connect_loops"], d["connect_vbl"], d["tx_hello"], d["tx_start"], d["tx_tics"], d["tx_drops"],
        d["rx_hello"], d["rx_start"], d["rx_tics"], d["rx_abort"]))
    print("       errors %d last %s @epoch %d frame %d (cs mine %02x peer %02x @%d) | stalls %d (%d vbl) crc %d" % (
        d["err_count"], ERR.get(d["err_code"], d["err_code"]), d["err_epoch"], d["err_frame"],
        d["err_my_cs"], d["err_peer_cs"], d["err_cs_frame"], s["stalls"], s["stall_vbls"], s["crc_errors"]))
    print("       sio irq %d rx %d overflow %d line_err %d | gametic %d ticon %d | ticbuttons %04x %04x vbls %d %d" % (
        w.get("sio_irq_count", 0), w.get("sio_rx_bytes", 0), w.get("sio_rx_overflow", 0),
        w.get("sio_line_errors", 0), w.get("gametic", 0), w.get("ticon", 0), tb[0] & 0xFFFF, tb[1] & 0xFFFF, vb[0], vb[1]))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ports", default="8081,8082")
    ap.add_argument("--map", required=True, help="main.map do build do PSXDOOM-RE (PSXDOOM/main.map)")
    ap.add_argument("--watch", type=float, default=0)
    a = ap.parse_args()
    syms = load_map(a.map)
    ports = [int(p) for p in a.ports.split(",")]
    while True:
        print(time.strftime("%H:%M:%S"))
        for p in ports:
            show(p, syms)
        if not a.watch:
            break
        time.sleep(a.watch)


if __name__ == "__main__":
    main()
