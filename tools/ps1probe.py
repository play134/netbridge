#!/usr/bin/env python3
"""
ps1probe.py - test the PS1 <-> USB-UART wiring with only the PC and the console.

  python ps1probe.py COM3 [--baud 117647]

Run it with the patched Duke Nukem at the MAIN MENU on the PS1 (no bridge, no second console).

  * Every 0.3 s it sends the driver's presence message (0x7E 0x00) to the PS1.
      -> If FTDI TXD -> PS1 RXD works, MULTIPLAYER lights up on the PS1 within ~1 s,
         and goes grey ~2 s after you stop this script (Ctrl+C).
  * It prints whatever the PS1 sends.
      -> At the main menu the patched driver sends 7E 00 about 3 times per second.
         If you see "7e 00" lines, PS1 TXD -> FTDI RXD works (and CTS is not blocking TX).
"""
import argparse
import sys
import time

import serial  # pyserial


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port")
    ap.add_argument("--baud", type=int, default=117647, help="PS1 runs at 117600 (FTDI: 117647; others: 115200)")
    ap.add_argument("--rts", type=int, default=1, help="RTS level to drive (only matters if wired to PS1 CTS)")
    a = ap.parse_args()

    s = serial.Serial(a.port, a.baud, timeout=0.05)
    s.rts = bool(a.rts)
    s.dtr = True
    print("open %s @ %d, sending 7E 00 every 0.3 s; Ctrl+C to stop" % (a.port, a.baud))
    rx_total = 0
    beacons = 0
    last_tx = 0.0
    last_report = time.time()
    try:
        while True:
            now = time.time()
            if now - last_tx >= 0.3:
                s.write(b"\x7e\x00")
                last_tx = now
            data = s.read(256)
            if data:
                rx_total += len(data)
                beacons += data.count(b"\x7e")
                print("%s  rx %s" % (time.strftime("%H:%M:%S"), data.hex(" ")))
            if now - last_report >= 3:
                last_report = now
                print("-- last 3 s: received %d bytes total so far, %d presence messages; CTS=%d DSR=%d" % (
                    rx_total, beacons, s.cts, s.dsr))
    except KeyboardInterrupt:
        pass
    finally:
        s.close()


if __name__ == "__main__":
    sys.exit(main())
