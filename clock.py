"""Correct time for candle boundaries (user, 2026-12-22: results must match the real clock).

The computer's own clock can be off (this PC ran 0.67 s fast). clock.now() is time.time() plus the
offset measured from internet time servers (SNTP, UDP port 123), refreshed every 15 minutes.
If no time server answers, the offset stays at its last value (0 at the start).
"""

import socket
import statistics
import struct
import threading
import time

SERVERS = ("time.google.com", "time.cloudflare.com", "pool.ntp.org", "time.windows.com")
REFRESH = 15 * 60
NTP_EPOCH = 2208988800          # seconds from 1900-01-01 to 1970-01-01

_offset = 0.0
_checked = {"at": 0.0, "servers": 0, "error": None}
_started = False


def now():
    return time.time() + _offset


def _ask(server):
    """Offset (true time - local time) from one SNTP server, or None."""
    packet = b"\x23" + 47 * b"\0"             # version 4, client mode
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(2)
        t0 = time.time()
        s.sendto(packet, (server, 123))
        data, _ = s.recvfrom(48)
        t3 = time.time()
    if len(data) < 48:
        return None
    sec, frac = struct.unpack("!II", data[32:40])     # receive timestamp
    t1 = sec - NTP_EPOCH + frac / 2 ** 32
    sec, frac = struct.unpack("!II", data[40:48])     # transmit timestamp
    t2 = sec - NTP_EPOCH + frac / 2 ** 32
    return ((t1 - t0) + (t2 - t3)) / 2


def sync():
    global _offset
    found = []
    for server in SERVERS:
        try:
            off = _ask(server)
            if off is not None and abs(off) < 300:
                found.append(off)
        except OSError:
            continue
    if found:
        _offset = statistics.median(found)
        _checked.update(at=time.time(), servers=len(found), error=None)
    else:
        _checked["error"] = "no time server answered"


def start():
    global _started
    if _started:
        return
    _started = True
    sync()

    def loop():
        while True:
            time.sleep(REFRESH)
            sync()
    threading.Thread(target=loop, daemon=True, name="clock-sync").start()


def status():
    return {"offset": round(_offset, 3), "servers": _checked["servers"], "error": _checked["error"]}
