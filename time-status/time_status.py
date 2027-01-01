#!/usr/bin/env python3
"""Public status page for a GNSS-disciplined NTP server (gpsd + ts2phc/phc2sys + chrony).

Python 3 stdlib only. See README.md for setup, data sources and security notes.
"""
# One file on purpose: the unit runs it with `python3 -I`, which rules out a module of its own next to it.
# pylint: disable=too-many-lines

import base64
import collections
import csv
import datetime
import email.utils
import functools
import hashlib
import html
import io
import ipaddress
import itertools
import json
import math
import os
import re
import select
import socket
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

BIND = os.environ.get("DASH_BIND", "")
PORT = int(os.environ.get("DASH_PORT", "80"))
TITLE = os.environ.get("DASH_TITLE", os.uname().nodename)
RETENTION_DAYS = int(os.environ.get("DASH_RETENTION", "90"))
REFCLOCK = os.environ.get("DASH_REFCLOCK", "")  # refid of chrony's GPS refclock, for servers with no PHC
GPSD = ("127.0.0.1", int(os.environ.get("DASH_GPSD_PORT", "2947")))
DB_PATH = os.environ.get("DASH_DB", os.path.join(os.environ.get("STATE_DIRECTORY", "."), "time-status.db"))
POLL = 15           # seconds between chrony/systemd polls
STALE = 10          # seconds before a servo or GNSS reading counts as stale
SKY_STALE = 60      # seconds before gpsd's satellite list counts as stale
REFRESH = 30        # seconds between precomputing DB-backed API results
ADEV_EVERY = 600    # seconds between Allan deviation updates
ADEV_BRIDGE = 10    # missing minutes bridged by holding the last frequency, instead of splitting the data
MAX_CONN = 32       # concurrent HTTP connections; extras are dropped
MAX_LINE = 1 << 16  # longest gpsd line accepted
MAX_SATS = 256
BUCKET = 30         # seconds of servo and chrony history per stored row
WINDOWS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}  # the stability table's columns
RANGES = {"10m": 600, "30m": 1800, "1h": 3600, "6h": 6 * 3600, **WINDOWS}  # what the charts can show
HISTORY_QUERIES = {f"range={k}": v for k, v in RANGES.items()}
GNSS_IDS = range(8)
GALMON_URL = os.environ.get("DASH_GALMON_URL", "https://galmon.eu/svs.json")
GALMON_EVERY = 900  # seconds; svs.json is ~420 KB uncompressed and the broadcast offsets change every few hours at most
CIRT_URL = os.environ.get("DASH_CIRT_URL", "https://webtai.bipm.org/ftp/pub/tai/Circular-T/cirt/")
CIRT_EVERY = 6 * 3600  # seconds; Circular T is published monthly
CIRT_ROW = re.compile(r"(\d{4})[ -](\d\d)[ -](\d\d)\s+(\d{5})\b")
CIRT_COLS = {"gps": (18, 26), "glo": (27, 35), "gal": (36, 44), "bds": (45, 53)}  # Section 4, per BIPM cirt_format_v0.3
# Galmon svs.json (gnssid, field) behind each offset; order matches the galmon table.
GALMON_KEYS = {"gps_utc": (0, "delta-utc"), "gst_utc": (2, "delta-utc"), "glo_utc": (6, "delta-utc"),
               "bds_utc": (3, "delta-utc"), "gst_gps": (2, "delta-gps"), "glo_gps": (6, "delta-gps")}

# linuxptp servo lines, e.g. "/dev/ptp0 offset -3 s2 freq +1234" or "CLOCK_REALTIME phc offset 5 s2 freq -12 delay 456".
OFFSET_RE = re.compile(r"offset\s+(-?\d{1,12})\s+s([0-2])\s+freq\s+([+-]?\d{1,12})")
SERVO_SRC = {"ts2phc": "phc", "phc2sys": "sys"}
HOSTNAME_RE = re.compile(r"[A-Za-z0-9.-]{1,64}")
GPS_TIME_RE = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(\.\d{1,9})?Z")  # gpsd's "time", always UTC

# Detail sections (DASH_DETAIL=1): chrony's tracking values, NTP load, network throughput, an event log, what the
# GNSS receiver says about each satellite, and CSV export of the stored history.
# They say more about the host than a public page should, so they are off unless asked for.
DETAIL = os.environ.get("DASH_DETAIL", "").lower() in ("1", "true", "yes", "on")
NTP_STATS = os.environ.get("DASH_NTP_STATS", "/run/time-status-ntp/stats.json")  # left by the --ntp-stats helper
NET_IFACES = os.environ.get("DASH_IFACE", "").replace(",", " ").split()  # empty: every interface except lo
CLIENT_ACTIVE = 3600  # seconds since a client's last request for it to count as active
RATE_WINDOW = 300     # seconds the live request and throughput rates are averaged over
# chrony's defaults for choosing and combining sources (chrony.conf(5)); this setup's chrony.conf changes none.
MAX_DISTANCE, MAX_JITTER = 3.0, 1.0           # maxdistance and maxjitter, in s
COMBINE_LIMIT, RESELECT_DIST = 3.0, 1e-4      # combinelimit; reselectdist in s
STRATUM_WEIGHT, MAX_CLOCK_ERROR = 1e-3, 1e-6  # stratumweight in s per stratum; maxclockerror as a fraction
COMBINED = "(combined)"  # the name the combined offset's history is stored under, beside the servers' own
GRACE = 90            # seconds after start before a status change is logged as an event
START = time.time()
# Where the receiver is stays out of the detail sections unless asked for separately (DASH_POSITION=1).
POSITION = DETAIL and os.environ.get("DASH_POSITION", "").lower() in ("1", "true", "yes", "on")
# Viewers that can watch pulses live; 0: none. Never more than half the connections, so the page itself stays reachable.
PULSE_STREAMS = min(MAX_CONN // 2, max(0, int(os.environ.get("DASH_PULSE_STREAMS", "8"))))
PULSE_PER_ADDR = max(1, PULSE_STREAMS // 2)  # of those, the most to one address
PULSE_LIFE = 600  # seconds a pulse stream lasts before the browser has to reconnect
PULSE_IDLE = 15   # seconds without a pulse before a stream sends a keep-alive
# `chronyc -c tracking` fields 4-12, in order.
TRACK_KEYS = ("sys", "last", "rms", "freq", "resid", "skew", "rdelay", "rdisp", "interval")
DETAIL_MEANS = ("sel", "combined", "last", "rms", "freq", "resid", "skew", "rdelay", "rdisp", "err", "nmea", "nmea_sd",
                "temp")
DETAIL_COLS = ("sel", "combined", "last", "last_min", "last_max", "rms", "freq", "resid", "skew", "rdelay", "rdisp",
               "err", "nmea", "nmea_sd", "req", "drop_rate", "clients", "active", "rx", "tx", "temp")
STARTING_RE = re.compile(r"chronyd version \S+ starting")
STEPPED_RE = re.compile(r"System clock was stepped by (-?\d{1,9}\.\d{1,9}) seconds")
SELECTED_RE = re.compile(r"Selected source (\S{1,64})")

lock = threading.Lock()
live = {"gnss": {}, "sats": [], "servo": {}, "chrony": None, "peers": [], "mix": None,
        "adev": {}, "galmon": {}, "cirt": None,
        "adev_info": {}, "detail": None}
acc = {}  # (bucket start, src) -> servo accumulator for that BUCKET
# DASH_REFCLOCK state: when chrony took the sample recorded last, and each minute's polls as [locked, all].
ref = {"rx": 0.0, "polls": {}}
# Detail state: per-bucket accumulators, counter windows for live rates, and what the last event said.
det = {"acc": {}, "ntp": collections.deque(), "net": collections.deque(), "selected": None, "status": None}
db_lock = threading.Lock()
cache = {}  # precomputed by refresher()
state = {"db": None, "page": b"", "csp": ""}
pulse = {"n": 0, "last": None}  # GPS pulses as ts2phc logs them, for the /api/pulse streams
pulse_cv = threading.Condition()
pulse_streams = collections.Counter()  # open /api/pulse streams by viewer address; guarded by pulse_cv
polls = {}  # minute -> [status polls, those that found the headline status ok]; flush_minute() takes them


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def finite(x, lo=-1e12, hi=1e12):
    """Return x as a float if it's a finite number within [lo, hi], else None."""
    if isinstance(x, bool) or not isinstance(x, (int, float, str)):
        return None
    try:
        x = float(x)
    except (ValueError, OverflowError):  # not a number, or an integer too large to be a float
        return None
    return x if math.isfinite(x) and lo <= x <= hi else None


# ---------------------------------------------------------------- sources ----

def gps_time(text):
    """gpsd's time of a report, e.g. "2026-12-30T21:42:34.000Z", as epoch seconds; None if it isn't one."""
    m = GPS_TIME_RE.fullmatch(text) if isinstance(text, str) else None
    if not m:
        return None
    try:
        day = datetime.datetime(*map(int, m.groups()[:6]), tzinfo=datetime.timezone.utc)
    except ValueError:  # no such date or time of day
        return None
    return finite(day.timestamp() + float(m[7] or 0), 0, 1e11)


def tpv_position(m):
    """Where a TPV report puts the receiver, in degrees and metres, and how sure it is; None for what it leaves out."""
    alt = finite(m.get("altMSL"), -1e3, 1e5)
    return {"lat": finite(m.get("lat"), -90, 90), "lon": finite(m.get("lon"), -180, 180),
            "alt": finite(m.get("alt"), -1e3, 1e5) if alt is None else alt,  # before gpsd 3.20 there is only "alt"
            "eph": finite(m.get("eph"), 0, 1e5), "epv": finite(m.get("epv"), 0, 1e5)}


def satellite(s):
    """One entry of gpsd's sky list: constellation, signal and use; with DETAIL also number, direction and health."""
    out = {"g": int(finite(s.get("gnssid"), 0, 7) or 0), "ss": finite(s.get("ss"), 0, 99) or 0,
           "u": s.get("used") is True}
    if DETAIL:
        num = finite(s.get("svid"), 1, 999) or finite(s.get("PRN"), 1, 999)
        out.update(id=int(num) if num else None, az=finite(s.get("az"), 0, 360), el=finite(s.get("el"), -90, 90),
                   h=int(finite(s.get("health"), 0, 2) or 0))
    return out


def handle_gpsd(m):
    """Keep what the page shows of a gpsd report, and nothing else.

    Always: fix mode, leap seconds, PDOP and TDOP, and each satellite's constellation, signal strength and whether
    it is used. Without the detail sections that is all: never position, satellite numbers, azimuth or elevation,
    which would give away where the antenna is. With them (DETAIL) also the receiver's reported time, HDOP, VDOP
    and GDOP, and each satellite's number, azimuth, elevation and health. With POSITION as well, also latitude,
    longitude, altitude above mean sea level and the receiver's horizontal and vertical error estimates.
    """
    if not isinstance(m, dict):
        return
    with lock:
        g = live["gnss"]
        if m.get("class") == "TPV":
            mode = finite(m.get("mode"), 0, 3)
            leap = finite(m.get("leapseconds"), 0, 100)
            g.update(mode=int(mode or 0), ts=time.time())
            if leap is not None:
                g["leap"] = int(leap)
            if DETAIL:
                g["time"] = gps_time(m.get("time"))
            if POSITION:
                g["pos"] = tpv_position(m)
        elif m.get("class") == "SKY":
            for k in ("pdop", "tdop", "hdop", "vdop", "gdop") if DETAIL else ("pdop", "tdop"):
                if k in m:
                    g[k] = finite(m[k], 0, 100)
            sats = m.get("satellites")
            if isinstance(sats, list):
                live["sats"] = [satellite(s) for s in sats[:MAX_SATS] if isinstance(s, dict)]
                g["sky_ts"] = time.time()


def gpsd_reader():
    """Follow gpsd's JSON stream on localhost."""
    while True:
        try:
            with socket.create_connection(GPSD, timeout=30) as s, \
                    s.makefile("r", encoding="utf-8", errors="replace") as f:
                s.sendall(b'?WATCH={"enable":true,"json":true};\n')
                while line := f.readline(MAX_LINE):
                    if not line.endswith("\n"):  # oversized line; drop the connection
                        break
                    try:
                        handle_gpsd(json.loads(line))
                    except (ValueError, RecursionError):  # not JSON, or nested too deeply to parse
                        continue
        except OSError as e:
            log(f"gpsd: {e}")
        time.sleep(5)


def journal_reader():
    """Follow ts2phc/phc2sys servo lines from the journal, and chronyd's own lines for the event log."""
    units = ([] if REFCLOCK else ["-u", "ts2phc", "-u", "phc2sys"]) + (["-u", "chrony"] if DETAIL else [])
    cmd = ["journalctl", "-f", "-n", "0", "-o", "json", "--output-fields=MESSAGE,SYSLOG_IDENTIFIER", *units]
    while True:
        try:
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True) as p:
                for line in p.stdout:
                    try:
                        handle_journal(json.loads(line))
                    except (ValueError, sqlite3.Error):
                        continue
            log(f"journalctl exited ({p.returncode})")
        except OSError as e:
            log(f"journalctl: {e}")
        time.sleep(5)


def handle_journal(e):
    if not isinstance(e, dict) or not isinstance(e.get("MESSAGE"), str):
        return
    ident, msg = e.get("SYSLOG_IDENTIFIER"), e["MESSAGE"]
    if ident == "chronyd":
        chrony_event(msg)
    elif ident in SERVO_SRC and (m := OFFSET_RE.search(msg)):
        record(SERVO_SRC[ident], int(m[1]), int(m[2]), int(m[3]))
        if ident == "ts2phc":
            note_pulse(finite(e.get("__REALTIME_TIMESTAMP"), 0, 1e17), int(m[1]), int(m[2]))


def note_pulse(logged_us, offset_ns, servo_state):
    """Tell the /api/pulse streams about a GPS pulse: ts2phc logs a servo line for each one it timestamps."""
    with pulse_cv:
        pulse["n"] += 1
        pulse["last"] = {"t": round(logged_us / 1e6 if logged_us else time.time(), 6), "o": offset_ns, "s": servo_state}
        pulse_cv.notify_all()


def chrony_event(msg):
    """Log chronyd's restarts, clock steps and changes of selected source."""
    if STARTING_RE.search(msg):
        add_event("chrony restart")
    elif m := STEPPED_RE.search(msg):
        add_event("clock step", f"{float(m[1]):+.6f} s")
    elif "no selectable sources" in msg:
        with lock:
            det["selected"] = ""
        add_event("source", "none selectable")
    elif m := SELECTED_RE.search(msg):
        name = lan_safe(m[1])
        with lock:
            prev, det["selected"] = det["selected"], name
        if prev not in (None, name):  # None: not known yet, so not a change
            add_event("source", f"{prev} to {name}" if prev else name)


def lan_safe(addr):
    try:
        return "LAN server" if ipaddress.ip_address(addr).is_private else addr
    except ValueError:
        return addr


def record(src, offset_ns, servo_state, freq_ppb, via=None):
    now = time.time()
    with lock:
        live["servo"][src] = {"offset": offset_ns * 1e-9, "state": servo_state, "freq": freq_ppb, "ts": now,
                              "via": via or src}
        a = acc.setdefault((int(now) // BUCKET * BUCKET, src),
                           {"total": 0, "n": 0, "sum": 0.0, "sumsq": 0.0, "min": None, "max": None, "freq": 0.0})
        a["total"] += 1
        if servo_state == 2:  # only locked samples count toward statistics
            a["n"] += 1
            a["sum"] += offset_ns
            a["sumsq"] += offset_ns * offset_ns
            a["min"] = offset_ns if a["min"] is None else min(a["min"], offset_ns)
            a["max"] = offset_ns if a["max"] is None else max(a["max"], offset_ns)
            a["freq"] += freq_ppb


def fetch(url, limit):
    """HTTPS GET, capped at limit bytes; returns (body, Last-Modified header)."""
    if not url.startswith("https://"):
        raise ValueError(f"not https: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "time-status"})
    with urllib.request.urlopen(req, timeout=30) as r:  # nosec B310
        return r.read(limit), r.headers.get("Last-Modified")


def galmon_offsets(svs):
    """Median of each satellite's broadcast offset (ns), per GALMON_KEYS; drops stale and unhealthy satellites."""
    seen = {}
    for sv in svs.values() if isinstance(svs, dict) else ():
        if not isinstance(sv, dict) or sv.get("healthissue") or finite(sv.get("last-seen-s"), 0, 3600) is None:
            continue
        name = str(sv.get("fullName", "")).split("@", maxsplit=1)[0]  # one value per satellite, not per signal
        for k, (gnss, field) in GALMON_KEYS.items():
            if sv.get("gnssid") == gnss and isinstance(sv.get(field), str):
                v = finite(sv[field].split(" ")[0], -1e6, 1e6)
                if v is not None:
                    seen.setdefault(k, {}).setdefault(name, v)
    return {k: statistics.median(seen[k].values()) if k in seen else None for k in GALMON_KEYS}


def galmon_reader():
    """Poll galmon.eu for the system time offsets each constellation's satellites broadcast."""
    if not GALMON_URL:
        return
    while True:
        try:
            vals = galmon_offsets(json.loads(fetch(GALMON_URL, 1 << 23)[0]))
            if any(v is not None for v in vals.values()):
                now = int(time.time())
                with lock:
                    live["galmon"] = {**vals, "ts": now}
                db_exec("INSERT OR REPLACE INTO galmon VALUES (?,?,?,?,?,?,?)", (now, *vals.values()))
        except (OSError, ValueError, sqlite3.Error) as e:
            log(f"galmon: {e}")
        time.sleep(GALMON_EVERY)


def parse_cirt(text):
    """Last day in Circular T Section 4: (MJD, {system: UTC - bUTC_GNSS in ns})."""
    last, inside = None, False
    for line in text.splitlines():
        if line.startswith("4 -"):
            inside = True
        elif inside and re.match(r"\d+ -", line):
            break
        elif inside and (m := CIRT_ROW.match(line)):
            last = (int(m[4]), {k: finite(line[a:b].strip(), -1e6, 1e6) for k, (a, b) in CIRT_COLS.items()})
    return last


def cirt_reader():
    """Check BIPM for a new Circular T and keep its latest UTC - bUTC_GNSS values."""
    if not CIRT_URL:
        return
    while True:
        try:
            have = db_exec("SELECT MAX(issue) FROM cirt")[0][0] or 0
            issue = max(map(int, re.findall(rb"cirt\.(\d{1,4})\b", fetch(CIRT_URL, 1 << 20)[0])), default=0)
            if issue > have:
                body, modified = fetch(f"{CIRT_URL}cirt.{issue}", 1 << 22)
                if row := parse_cirt(body.decode("latin-1")):
                    published = email.utils.parsedate_to_datetime(modified).timestamp() if modified else time.time()
                    db_exec("INSERT OR REPLACE INTO cirt VALUES (?,?,?,?,?,?,?)",
                            (issue, int(published), row[0], *(row[1][k] for k in CIRT_COLS)))
                else:
                    log(f"circular t {issue}: no Section 4 rows")
            rows = db_exec("SELECT issue, published, mjd, gps, glo, gal, bds FROM cirt ORDER BY issue DESC LIMIT 1")
            with lock:
                live["cirt"] = dict(zip(("issue", "published", "mjd", *CIRT_COLS), rows[0])) if rows else None
        except (OSError, ValueError, TypeError, sqlite3.Error) as e:
            log(f"circular t: {e}")
        time.sleep(CIRT_EVERY)


def chronyc(*args):
    """Unprivileged chronyc over UDP to localhost (monitoring commands only, no admin socket)."""
    out = subprocess.run(["chronyc", "-h", "127.0.0.1", "-c", *args], capture_output=True, text=True,
                         timeout=5, check=False, stdin=subprocess.DEVNULL).stdout
    return [line.split(",") for line in out.splitlines() if line]


def refid_name(refid, name):
    if refid == "7F7F0101":  # chrony 'local' directive
        return "LOCL"
    try:
        text = bytes.fromhex(refid).rstrip(b"\0").decode("ascii")
        return text if text.isprintable() and text else name or refid
    except ValueError:
        return name or refid


def poll_chrony():
    """(tracking summary, sources, tracking values for the detail sections); (None, [], None) if chrony is down."""
    try:
        t = chronyc("tracking")[0]
        tracking = {"ref": refid_name(t[0], t[1])[:16], "stratum": int(t[2]), "leap": t[13][:16]}
        track = dict(zip(TRACK_KEYS, map(finite, t[4:13])))
        stats = {r[0]: r for r in chronyc("sourcestats") if len(r) >= 8}
        rows = [r for r in chronyc("sources")[:32] if len(r) >= 10]
        peers = []
        for r, label in zip(rows, source_labels(rows)):
            st = stats.get(r[2])
            peers.append({"mode": r[0][:1], "state": r[1][:1], "addr": r[2][:64], "name": label, "stratum": int(r[3]),
                          "poll": int(r[4]), "reach": r[5][:3],
                          "lastrx": int(r[6]) if r[6].isdigit() else 1 << 31,
                          "offset": finite(r[7]), "meas": finite(r[8]), "err": finite(r[9]),
                          "sd": finite(st[7]) if st else None,
                          # chrony's own estimate from its recent samples, and what it is built on
                          "est": finite(st[6]) if st else None, "np": int(st[1]) if st else 0,
                          "span": int(st[3]) if st else 0, "rfreq": finite(st[4]) if st else None,
                          "skew": finite(st[5]) if st else None})
        sel, nmea = next((p for p in peers if p["state"] == "*"), None), stats.get("NMEA")
        track.update(sel=float(bool(sel)), combined=float(sum(1 for p in peers if p["state"] == "+")),
                     err=sel["err"] if sel else None, ref=sel["name"] if sel else None,
                     reach=sel["reach"] if sel else None,
                     nmea=finite(nmea[6]) if nmea else None, nmea_sd=finite(nmea[7]) if nmea else None)
    except (OSError, subprocess.SubprocessError, IndexError, ValueError) as e:
        log(f"chronyc: {e}")
        return None, [], None
    return tracking, peers, track


def candidates(peers):
    """The NTP servers chrony could select, each with its root distance, and why it could not select the others."""
    ok, out = [], {}
    for p in peers:
        if p["mode"] != "^":
            continue
        if p["reach"] == "0":
            out[p["name"]] = "not answering"
        elif p["est"] is None or p["err"] is None or p["np"] < 3 or not 0 < p["stratum"] < 16:
            out[p["name"]] = "too few samples"  # the regression needs three
        else:
            # Root distance: half the round trip to the primary clock plus its dispersion, growing with the age of
            # the sample, and faster once the last sample is older than all of them span.
            last = p["lastrx"]
            dist = max(1e-9, p["err"] + (p["skew"] or 0) * 1e-6 * last + MAX_CLOCK_ERROR * max(0, last - p["span"]))
            if dist > MAX_DISTANCE:
                out[p["name"]] = "too distant"
            elif (p["sd"] or 0) > MAX_JITTER:
                out[p["name"]] = "too jittery"
            else:
                ok.append((p, dist))
    return ok, out


def agreeing(ok):
    """Those of the candidates whose error bounds agree with most of the others'; none without a majority.

    The stretch of offsets that the most servers' bounds share is found first, and more than half must share it.
    A server whose bounds neither cover that stretch nor lie inside it is a falseticker.
    """
    ends = sorted([(p["est"] - d, -1) for p, d in ok] + [(p["est"] + d, 1) for p, d in ok])
    depth = best = 0
    lo = hi = 0.0
    for x, tag in ends:
        if tag < 0:
            depth += 1
            if depth > best:
                best, lo = depth, x
        else:
            if depth == best:
                hi = x
            depth -= 1
    if best <= len(ok) // 2:
        return []
    return [(p, d) for p, d in ok if (p["est"] - d <= lo and p["est"] + d >= hi) or
            (p["est"] - d >= lo and p["est"] + d <= hi)]


def combine(peers):
    """The NTP servers put together the way chrony would if it followed them.

    chrony is told only to compare against these servers (`noselect`), so it never does this itself. The steps and
    the numbers are those of SRC_SelectSource and combine_sources in chrony 4.6's sources.c, fed with what `sources`
    and `sourcestats` report. Each server's offset is chrony's own estimate, from the regression over its recent
    samples, and not a single reading.

    Not modelled: the memory chrony keeps between updates (it stays with the selected source until another is
    clearly better, and a source found too distant stays out for a while), and a server that has stopped answering
    is left out at once. The error bounds are drawn around the estimate, where chrony uses its best single sample.

    Returns {"offset": s or None, "sel": the source it would follow, "used": [names], "out": {name: why left out}}.
    """
    ok, out = candidates(peers)
    good = agreeing(ok) if ok else []
    out.update({p["name"]: "falseticker" if good else "no majority" for p, _ in ok if all(p is not g for g, _ in good)})
    res = {"offset": None, "sel": None, "used": [], "out": out}
    if not good:
        return res
    # The one it would follow: the shortest distance, a higher stratum counting as 1 ms more each.
    floor = min(p["stratum"] for p, _ in good)
    sel, sel_d = min(good, key=lambda g: g[1] + (g[0]["stratum"] - floor) * STRATUM_WEIGHT)
    # The others join it unless they are over three times as distant or their frequencies disagree. Each counts
    # in proportion to 1 / its distance.
    total = weight = 0.0
    for p, d in good:
        apart = abs((sel["rfreq"] or 0) - (p["rfreq"] or 0)) * 1e-6
        if p is not sel and (d > COMBINE_LIMIT * (sel_d + RESELECT_DIST) or apart > COMBINE_LIMIT * (
                ((sel["skew"] or 0) + (p["skew"] or 0)) * 1e-6 + MAX_CLOCK_ERROR)):
            out[p["name"]] = "too distant to combine"
            continue
        total += p["est"] / d
        weight += 1 / d
        res["used"].append(p["name"])
    res.update(offset=total / weight, sel=sel["name"])
    return res


def public_mix(mix, names):
    """The combined offset as the API gives it: with the names the page shows, never an address."""
    return mix and {"offset": mix["offset"], "sel": names.get(mix["sel"]),
                    "used": [names[n] for n in mix["used"] if n in names],
                    "out": {names[n]: why for n, why in mix["out"].items() if n in names}}


def admin_chronyc(*args):
    """chronyc over chronyd's admin socket; only chrony's own user (or root) may use it. Raises if refused."""
    out = subprocess.run(["chronyc", "-c", *args], capture_output=True, text=True, timeout=5, check=True,
                         stdin=subprocess.DEVNULL).stdout
    return [line.split(",") for line in out.splitlines() if line]


def ntp_stats_writer():
    """The --ntp-stats helper: leave request and client counts where the status page can read them.

    `serverstats` and `clients` need chronyd's admin socket. This runs as chrony's user in a unit of its own,
    so the process serving HTTP never holds that access. Only counts are written, never client addresses.
    """
    while True:
        try:
            stats = admin_chronyc("serverstats")[0]
            last = [finite(r[5]) for r in admin_chronyc("-n", "clients")
                    if len(r) >= 6 and r[0] not in ("127.0.0.1", "::1") and r[1].isdigit() and int(r[1]) > 0]
            out = {"ts": time.time(), "rx": int(stats[0]), "drop": int(stats[1]), "clients": len(last),
                   "active": sum(1 for age in last if age is not None and age <= CLIENT_ACTIVE)}
            with open(NTP_STATS + ".tmp", "w", encoding="ascii") as f:
                json.dump(out, f)
            os.replace(NTP_STATS + ".tmp", NTP_STATS)
        except (OSError, subprocess.SubprocessError, IndexError, ValueError) as e:
            log(f"ntp stats: {e}")
        time.sleep(POLL - (time.time() + POLL / 2) % POLL)  # halfway between the page's own polls


def read_ntp_stats():
    """[ts, requests, drops, clients, active clients] from the helper, or None if it isn't running."""
    try:
        with open(NTP_STATS, encoding="ascii") as f:
            d = json.loads(f.read(4096))
        vals = [finite(d.get(k), 0, 1e15) for k in ("ts", "rx", "drop", "clients", "active")]
    except (OSError, ValueError, AttributeError):
        return None
    return None if None in vals or abs(time.time() - vals[0]) > 4 * POLL else vals


def read_net():
    """[now, bytes received, bytes sent] summed over NET_IFACES, or None."""
    try:
        rx = tx = 0
        with open("/proc/net/dev", encoding="ascii") as f:
            for line in f.readlines()[2:]:
                name, _, rest = line.partition(":")
                if name.strip() in NET_IFACES if NET_IFACES else name.strip() != "lo":
                    fields = rest.split()
                    rx, tx = rx + int(fields[0]), tx + int(fields[8])
        return [time.time(), rx, tx]
    except (OSError, ValueError, IndexError):
        return None


def rates(window, sample, totals, keys):
    """Per-second rates over RATE_WINDOW from cumulative counters [ts, *counters], or None until there are two.

    Each step is also added to the current bucket's `totals`, as [change, seconds] per key.
    """
    if not window or sample[0] > window[-1][0]:  # else the same reading as last time
        if window and any(a < b for a, b in zip(sample[1:], window[-1][1:])):
            window.clear()  # a counter went backwards: chronyd or the interface restarted
        for k, a, b in zip(keys, sample[1:], window[-1][1:] if window else ()):
            t = totals.setdefault(k, [0.0, 0.0])
            t[0], t[1] = t[0] + a - b, t[1] + sample[0] - window[-1][0]
        window.append(sample)
        while sample[0] - window[0][0] > RATE_WINDOW:
            window.popleft()
    dt = window[-1][0] - window[0][0]
    return [(a - b) / dt for a, b in zip(window[-1][1:], window[0][1:])] if dt > 0 else None


def record_detail(now, track):
    """Add this poll to the bucket's detail accumulator, and refresh the live detail values."""
    a = det["acc"].setdefault(int(now) // BUCKET * BUCKET, {"sums": {}, "lo": None, "hi": None, "totals": {}})
    vals = {**(track or {"sel": 0.0}), "temp": read_temp()}  # chrony not answering counts as nothing selected
    for k in DETAIL_MEANS:
        v = vals.get(k)
        if v is not None:
            s = a["sums"].setdefault(k, [0.0, 0])
            s[0], s[1] = s[0] + v, s[1] + 1
    if track and track["last"] is not None:
        a["lo"] = track["last"] if a["lo"] is None else min(a["lo"], track["last"])
        a["hi"] = track["last"] if a["hi"] is None else max(a["hi"], track["last"])
    out, ntp, net = {"track": track, "ntp": None, "net": None}, read_ntp_stats(), read_net()
    if ntp:
        r = rates(det["ntp"], ntp[:3], a["totals"], ("req", "drop_rate")) or (None, None)
        out["ntp"] = {"req": r[0], "drop": r[1], "clients": int(ntp[3]), "active": int(ntp[4])}
        a["clients"], a["active"] = ntp[3], ntp[4]
    if net:
        r = rates(det["net"], net, a["totals"], ("rx", "tx")) or (None, None)
        out["net"] = {"rx": r[0], "tx": r[1]}
    with lock:
        live["detail"] = out
        if det["selected"] is None and track and track["ref"]:
            det["selected"] = lan_safe(track["ref"])


def flush_detail():
    """Write the detail buckets that have ended to the DB."""
    rows, ended = [], int(time.time()) // BUCKET * BUCKET - BUCKET
    for ts in [ts for ts in det["acc"] if ts <= ended]:
        a = det["acc"].pop(ts)
        v = {k: s / n for k, (s, n) in a["sums"].items()}
        v.update({k: d / dt for k, (d, dt) in a["totals"].items() if dt > 0})
        v.update(last_min=a["lo"], last_max=a["hi"], clients=a.get("clients"), active=a.get("active"))
        rows.append((ts, *(v.get(k) for k in DETAIL_COLS)))
    db_exec("INSERT OR REPLACE INTO chrony VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows, many=True)


def add_event(kind, detail="", ts=None):
    db_exec("INSERT INTO events VALUES (?,?,?)", (int(ts or time.time()), kind, detail[:80]))
    log(f"event: {kind} {detail}".rstrip())


def note_boot():
    """Log a reboot if the kernel's boot ID changed since this last ran."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            boot = f.read().strip()
        with open("/proc/uptime", encoding="ascii") as f:
            booted = time.time() - float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return
    prev = db_exec("SELECT v FROM meta WHERE k='boot_id'")
    if prev and prev[0][0] != boot:
        add_event("reboot", ts=booted)
    db_exec("INSERT OR REPLACE INTO meta VALUES ('boot_id', ?)", (boot,))


def note_status(now, text):
    """Log a change of the headline status, e.g. losing or regaining GNSS lock."""
    if det["status"] not in (None, text) and now - START > GRACE:  # starting up isn't a change
        add_event("status", text)
    det["status"] = text


def source_labels(rows):
    """Configured hostnames for servers set up by name; IP addresses for everything else.

    `chronyc -N` prints names as written in chrony.conf. Pool members all print the pool's
    name, so a name that repeats (or a mismatched listing) falls back to the IP address.
    """
    ips = [r[2][:64] for r in rows]
    named = [r[2][:64] for r in chronyc("-N", "sources")[:32] if len(r) >= 10]
    if len(named) != len(ips):
        return ips
    return [n if named.count(n) == 1 and n != ip and HOSTNAME_RE.fullmatch(n) else ip
            for n, ip in zip(named, ips)]


def read_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", encoding="ascii") as f:
            return int(f.read()) / 1000
    except (OSError, ValueError):
        return None


def display_names(peers):
    """Hide private/LAN addresses of NTP sources from the public page."""
    names, lan = {}, 0
    for p in peers:
        try:
            private = ipaddress.ip_address(p["addr"]).is_private
        except ValueError:
            private = False
        if private:
            lan += 1
            names[p["name"]] = f"LAN server {lan}"
        else:
            names[p["name"]] = p["name"]
    return names


# --------------------------------------------------------------- storage ----

SCHEMA = """
CREATE TABLE IF NOT EXISTS offsets (  -- servo stats per BUCKET in ns (locked samples only)
  ts INTEGER, src TEXT, total INTEGER, n INTEGER, sum REAL, sumsq REAL, min REAL, max REAL, freq REAL,
  PRIMARY KEY (ts, src));
CREATE TABLE IF NOT EXISTS minutes (
  ts INTEGER PRIMARY KEY, locked INTEGER, used INTEGER, seen INTEGER, fix INTEGER, temp REAL);
CREATE TABLE IF NOT EXISTS peers (ts INTEGER, name TEXT, offset REAL);
CREATE INDEX IF NOT EXISTS peers_ts ON peers (ts);
CREATE TABLE IF NOT EXISTS galmon (  -- broadcast system time offsets in ns, from galmon.eu
  ts INTEGER PRIMARY KEY, gps_utc REAL, gst_utc REAL, glo_utc REAL, bds_utc REAL, gst_gps REAL, glo_gps REAL);
CREATE TABLE IF NOT EXISTS cirt (  -- last day of each BIPM Circular T's Section 4: UTC - bUTC_GNSS in ns
  issue INTEGER PRIMARY KEY, published INTEGER, mjd INTEGER, gps REAL, glo REAL, gal REAL, bds REAL);
CREATE TABLE IF NOT EXISTS chrony (  -- detail per BUCKET: s, ppm, requests/s, bytes/s, °C; columns as DETAIL_COLS
  ts INTEGER PRIMARY KEY, sel REAL, combined REAL, last REAL, last_min REAL, last_max REAL, rms REAL, freq REAL,
  resid REAL, skew REAL, rdelay REAL, rdisp REAL, err REAL, nmea REAL, nmea_sd REAL, req REAL, drop_rate REAL,
  clients REAL, active REAL, rx REAL, tx REAL, temp REAL);
CREATE TABLE IF NOT EXISTS events (ts INTEGER, kind TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""
DETAIL_SQL = ("SELECT ts/?*? AS b, AVG(sel), AVG(combined), AVG(last), MIN(last_min), MAX(last_max), AVG(rms), "
              "AVG(freq), AVG(resid), AVG(skew), AVG(rdelay), AVG(rdisp), AVG(err), AVG(nmea), AVG(nmea_sd), "
              "AVG(req), AVG(drop_rate), AVG(clients), AVG(active), AVG(rx), AVG(tx), AVG(temp) "
              "FROM chrony WHERE ts>=? GROUP BY b ORDER BY b")  # one per DETAIL_COLS, in order


def db_exec(sql, args=(), many=False):
    with db_lock:
        db = state["db"]
        cur = db.executemany(sql, args) if many else db.execute(sql, args)
        rows = cur.fetchall()
        db.commit()
        return rows


def gnss_summary():
    """Called with `lock` held."""
    g, now = live["gnss"], time.time()
    sats = live["sats"] if now - g.get("sky_ts", 0) < SKY_STALE else []
    used = [s for s in sats if s["u"]]
    return {
        "fix": g.get("mode", 0) if now - g.get("ts", 0) < STALE else 0,
        "used": len(used), "seen": sum(1 for s in sats if s["ss"] > 0),
        "cno": sum(s["ss"] for s in used) / len(used) if used else None,
        "pdop": g.get("pdop"), "tdop": g.get("tdop"), "leap": g.get("leap"),
    }


def gnss_detail():
    """The receiver's own report, for the detail sections. Called with `lock` held, and only with DETAIL.

    Its time and how long ago that arrived, every DOP, and every satellite in its sky list, with or without a
    signal. Where it is ("pos") only with POSITION, and then only while it has a fix.
    """
    g, now = live["gnss"], time.time()
    sats = live["sats"] if now - g.get("sky_ts", 0) < SKY_STALE else []
    out = {"time": g.get("time"), "age": now - g["ts"] if "ts" in g else None, "nsat": len(sats),
           **{k: g.get(k) for k in ("hdop", "vdop", "pdop", "tdop", "gdop")},
           "sats": [{k: s[k] for k in ("g", "id", "az", "el", "ss", "u", "h")} for s in sats]}
    if POSITION:
        fix = "pos" in g and g.get("mode", 0) >= 2 and now - g.get("ts", 0) < STALE
        out["pos"] = g["pos"] if fix else dict.fromkeys(("lat", "lon", "alt", "eph", "epv"))
    return out


def flush():
    """Write the servo buckets that have ended to the DB."""
    ended = int(time.time()) // BUCKET * BUCKET - BUCKET
    with lock:
        done = {k: acc.pop(k) for k in [k for k in acc if k[0] <= ended]}
    db_exec("INSERT OR REPLACE INTO offsets VALUES (?,?,?,?,?,?,?,?,?)",
            [(ts, src, a["total"], a["n"], a["sum"], a["sumsq"], a["min"], a["max"],
              a["freq"] / a["n"] if a["n"] else None) for (ts, src), a in done.items()], many=True)


def flush_minute():
    """Write the minute that just ended to the DB. Its servo buckets are already there.

    A minute is locked when the whole chain was, as the headline status has it: the PHC's servo locked for at
    least half of its samples, and the status ok (GNSS fix, PHC and system clock locked, chrony answering) at
    least half of the times the poller looked. Minutes stored before the second test was added only have the
    first.
    """
    minute = int(time.time()) // 60 * 60 - 60
    with lock:
        gnss = gnss_summary()
    if REFCLOCK:  # each chrony sample is stored once and they can be over a minute apart, so go by the polls
        n, total = ref["polls"].get(minute, (0, 0))
        ref["polls"] = {m: v for m, v in ref["polls"].items() if m > minute}
    else:
        n, total = db_exec("SELECT SUM(n), SUM(total) FROM offsets WHERE src='phc' AND ts>=? AND ts<?",
                           (minute, minute + 60))[0]
    seen, good = polls.pop(minute // 60, (0, 0))
    for old in [k for k in polls if k < minute // 60]:  # a minute that was never flushed
        del polls[old]
    locked = bool(total and n >= total / 2) and (not seen or 2 * good >= seen)
    db_exec("INSERT OR REPLACE INTO minutes VALUES (?,?,?,?,?,?)",
            (minute, int(locked), gnss["used"], gnss["seen"], gnss["fix"], read_temp()))


def phase_segments(rows):
    """Integrate per-minute frequency (ppb) into phase (s), split into segments at long gaps."""
    mean = sum(f for _, f in rows) / len(rows)  # constant offset doesn't change ADEV; removing it keeps precision
    phases, x, last, prev = [], [0.0], None, None
    for ts, f in rows:
        gap = ts - last if last is not None else 60
        if gap != 60:
            missing = gap // 60 - 1
            if gap % 60 == 0 and 0 < missing <= ADEV_BRIDGE:  # short gap, e.g. a restart: hold the last frequency
                for _ in range(missing):
                    x.append(x[-1] + (prev - mean) * 1e-9 * 60)
            else:  # long gap: start a new contiguous segment
                phases.append(x)
                x = [0.0]
        x.append(x[-1] + (f - mean) * 1e-9 * 60)
        last, prev = ts, f
    phases.append(x)
    return phases


def allan(src, since):
    """Overlapping Allan deviation at octave τ from a servo's per-minute mean frequency correction.

    Returns the points, as [τ, deviation], and what the page says under the chart: the minutes of data that went
    in, how many minutes the record has now run without a gap, and the next τ with the seconds of unbroken record
    it still needs.
    """
    rows = db_exec("SELECT ts/60*60 AS m, SUM(freq*n)/SUM(n) FROM offsets WHERE src=? AND ts>=? AND freq IS NOT NULL "
                   "GROUP BY m ORDER BY m", (src, since))
    if not rows:
        return [], None
    phases = phase_segments(rows)
    # The run the record is in now: the last segment, unless its last minute is too old for a gap to be bridged.
    live_run = time.time() - rows[-1][0] <= (ADEV_BRIDGE + 2) * 60
    have = len(phases[-1]) if live_run else 0  # phase points in the run that is still growing
    out, m = [], 1
    while True:
        total = count = 0
        for x in phases:
            if len(x) > 2 * m:
                total += sum((c - 2 * b + a) ** 2 for a, b, c in zip(x, x[m:], x[2 * m:]))
                count += len(x) - 2 * m
        if count < 5 * m:  # fewer than ~5 independent samples at this τ
            # The runs that have ended count as they are; the one in progress gains a point a minute, and has to
            # be longer than 2·m itself and bring the count to 5·m.
            done = sum(len(x) - 2 * m for x in (phases[:-1] if live_run else phases) if len(x) > 2 * m)
            need = max(2 * m + 1, 7 * m - done) - have
            return out, {"minutes": len(rows), "run": max(0, have - 1), "next": [m * 60, max(0, need) * 60]}
        tau = m * 60
        out.append([tau, math.sqrt(total / (2 * tau * tau * count))])
        m *= 2


def prune(cutoff):
    db_exec("DELETE FROM offsets WHERE ts < ?", (cutoff,))
    db_exec("DELETE FROM minutes WHERE ts < ?", (cutoff,))
    db_exec("DELETE FROM peers WHERE ts < ?", (cutoff,))
    db_exec("DELETE FROM galmon WHERE ts < ?", (cutoff,))
    db_exec("DELETE FROM chrony WHERE ts < ?", (cutoff,))
    db_exec("DELETE FROM events WHERE ts < ?", (cutoff,))


def adev_worker():
    while True:
        try:
            since = int(time.time() - RETENTION_DAYS * 86400)
            adev = {src: allan(src, since) for src in ("phc", "sys")}
            with lock:
                live["adev"] = {k: points for k, (points, _) in adev.items() if points}
                live["adev_info"] = {k: info for k, (_, info) in adev.items() if info}
        except sqlite3.Error as e:
            log(f"adev: {e}")
        time.sleep(ADEV_EVERY)


def record_chrony(p, freq_ppb):
    """Record the system clock's offset from refclock `p` in chrony's sources; locked while chrony has it selected."""
    record("sys", round(p["offset"] * 1e9), 2 if p["state"] == "*" else 0, freq_ppb, via="chrony")


def record_phc_refclock(peers, freq_ppm, now):
    """System clock vs PHC from chrony's PHC refclock, when chrony (not phc2sys) disciplines the clock."""
    with lock:
        sys_clk = live["servo"].get("sys")
        if sys_clk and sys_clk["via"] != "chrony" and now - sys_clk["ts"] < STALE:
            return  # phc2sys is logging offsets
    for p in peers:
        if p["mode"] == "#" and p["addr"].startswith("PHC") and p["offset"] is not None and p["lastrx"] < POLL:
            record_chrony(p, (freq_ppm or 0) * 1000)
            return


def record_refclock(peers, freq_ppm, now):
    """System clock vs the DASH_REFCLOCK refclock; records each new chrony sample once."""
    # chrony dates a sample at the middle of its filter window, so LastRx runs from about half a poll to one and a
    # half; past twice the poll, the refclock has stopped.
    p = next((s for s in peers if s["mode"] == "#" and s["addr"] == REFCLOCK and s["offset"] is not None
              and s["lastrx"] <= 2 * 2 ** max(s["poll"], 0)), None)
    locked = bool(p and p["state"] == "*")  # selected, with fresh samples
    tally = ref["polls"].setdefault(int(now) // 60 * 60, [0, 0])  # what flush_minute() goes by
    tally[0] += locked
    tally[1] += 1
    if not p:
        return
    rx = now - p["lastrx"]  # when chrony took the sample, to about a second: LastRx is in whole seconds
    with lock:
        sys_clk = live["servo"].get("sys")
        seen = sys_clk and abs(rx - ref["rx"]) < 2
        if seen:  # the sample recorded last: only note that the refclock is alive, and whether still selected
            sys_clk.update(ts=now, state=2 if locked else 0)
    if not seen:
        ref["rx"] = rx
        record_chrony(p, round((freq_ppm or 0) * 1000))


def poller():
    last_prune, last_minute, last_mix = 0, int(time.time()) // 60, 0
    while True:
        try:
            tracking, peers, track = poll_chrony()
            now = time.time()
            (record_refclock if REFCLOCK else record_phc_refclock)(peers, track and track["freq"], now)
            new = [(int(now - p["lastrx"]), p["name"], p["meas"]) for p in peers  # the reading itself, as measured
                   if p["mode"] == "^" and p["lastrx"] < POLL and p["reach"] != "0" and p["meas"] is not None]
            mix = combine(peers)
            if mix["offset"] is not None and now - last_mix >= 60:  # once a minute is as fast as it changes
                new.append((int(now), COMBINED, mix["offset"]))
                last_mix = now
            if new:
                db_exec("INSERT INTO peers VALUES (?,?,?)", new, many=True)
            with lock:
                live.update(chrony=tracking, peers=peers, mix=mix)
            status = api_status()
            if now - START > GRACE:  # the first polls after a start can come before any servo line has been read
                seen = polls.setdefault(int(now) // 60, [0, 0])
                seen[0] += 1
                seen[1] += int(status["status"] == "ok")
            if DETAIL:
                record_detail(now, track)
                note_status(now, status["status_text"])
                flush_detail()
            flush()
            if int(now) // 60 != last_minute:
                last_minute = int(now) // 60
                flush_minute()
            if now - last_prune > 86400:
                prune(int(now - RETENTION_DAYS * 86400))
                last_prune = now
        except sqlite3.Error as e:
            log(f"db: {e}")
        time.sleep(POLL - time.time() % POLL)


# ---------------------------------------------------------------- export ----

EXPORT_ROWS = 512   # rows read and sent at a time
EXPORT_RETRY = 10   # seconds a second export is told to wait for the first
EXPORT_HOST = re.sub(r"[^A-Za-z0-9.-]+", "-", TITLE)[:64].strip(".-") or "time-status"  # for the file's name
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")  # what makes a spreadsheet read a cell as a formula
export_slot = threading.BoundedSemaphore(1)  # one export at a time


def csv_text(value):
    """A text cell as a spreadsheet will read it literally: one that starts like a formula gets an apostrophe."""
    return "'" + value if isinstance(value, str) and value.startswith(FORMULA_START) else value


@functools.lru_cache(maxsize=1024)
def export_server(name):
    """A server as the export names it: never by a private or LAN address."""
    return csv_text(lan_safe(name))


def export_offsets(row):
    """A servo bucket with the mean and standard deviation of its locked samples; both empty if it has none."""
    when, ts, src, total, n, total_ns, sumsq, lo, hi, freq = row
    try:
        mean = total_ns / n
        sd = math.sqrt(max(0.0, sumsq / n - mean * mean))
    except (TypeError, ValueError, ArithmeticError):  # no locked samples, or not a row as flush() writes them
        mean = sd = None
    return when, ts, csv_text(src), total, n, mean, sd, lo, hi, freq


def export_peer(row):
    return row[0], row[1], export_server(row[2]), row[3]


def export_event(row):
    return row[0], row[1], csv_text(row[2]), csv_text(row[3])


# Each dataset: its columns after time_utc and ts, the query for its rows from a given time on (oldest first, in
# an order its index already has, so nothing is sorted), and what turns a row into a line where they differ.
EXPORTS = {
    "offsets": (("clock", "samples", "locked_samples", "mean_ns", "sd_ns", "min_ns", "max_ns", "freq_ppb"),
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', ts, 'unixepoch'), ts, src, total, n, sum, sumsq, min, max, freq "
                "FROM offsets WHERE ts>=? ORDER BY ts, src", export_offsets),
    "minutes": (("locked", "sats_used", "sats_seen", "fix", "temp_c"),
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', ts, 'unixepoch'), ts, locked, used, seen, fix, temp "
                "FROM minutes WHERE ts>=? ORDER BY ts", None),
    "servers": (("server", "offset_s"),
                "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', ts, 'unixepoch'), ts, name, offset "
                "FROM peers WHERE ts>=? ORDER BY ts, rowid", export_peer),
    "chrony": (("sel", "combined", "last_s", "last_min_s", "last_max_s", "rms_s", "freq_ppm", "resid_ppm", "skew_ppm",
                "rdelay_s", "rdisp_s", "err_s", "nmea_s", "nmea_sd_s", "req_per_s", "drop_per_s", "clients", "active",
                "rx_bytes_per_s", "tx_bytes_per_s", "temp_c"),  # one per DETAIL_COLS, in order
               "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', ts, 'unixepoch'), ts, sel, combined, last, last_min, last_max, "
               "rms, freq, resid, skew, rdelay, rdisp, err, nmea, nmea_sd, req, drop_rate, clients, active, rx, tx, "
               "temp FROM chrony WHERE ts>=? ORDER BY ts", None),
    "gnss": (("gps_utc_ns", "gst_utc_ns", "glo_utc_ns", "bds_utc_ns", "gst_gps_ns", "glo_gps_ns"),
             "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', ts, 'unixepoch'), ts, gps_utc, gst_utc, glo_utc, bds_utc, gst_gps, "
             "glo_gps FROM galmon WHERE ts>=? ORDER BY ts", None),
    "events": (("event", "detail"),
               "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', ts, 'unixepoch'), ts, kind, detail "
               "FROM events WHERE ts>=? ORDER BY ts, rowid", export_event),
}
EXPORT_RANGES = {**RANGES, "all": None}  # seconds back from now; None: everything stored
# The only export requests answered, as path?query, and for each the datasets and the range it sends. One dataset
# as CSV: both parameters, once each, in either order. All of them as one zip: the range alone.
EXPORT_QUERIES = {f"/api/export.csv?{query}": ((name,), key) for name in EXPORTS for key in EXPORT_RANGES
                  for query in (f"data={name}&range={key}", f"range={key}&data={name}")}
EXPORT_QUERIES.update({f"/api/export.zip?range={key}": (tuple(EXPORTS), key) for key in EXPORT_RANGES})


def export_chunks(name, since):
    """One dataset as CSV, oldest row first, in chunks of EXPORT_ROWS rows; the first chunk is the header line.

    It reads through a connection of its own, so `db_lock` is never held, and the database is in WAL mode, where
    a reader does not hold up the writer. fetchmany() keeps memory flat however much is stored.
    """
    cols, sql, line = EXPORTS[name]
    db = sqlite3.connect(DB_PATH)
    try:
        db.execute("PRAGMA query_only=ON")
        cur = db.execute(sql, (since,))
        rows = [("time_utc", "ts", *cols)]
        while rows:
            text = io.StringIO()
            csv.writer(text, lineterminator="\r\n").writerows(rows)
            yield text.getvalue().encode("utf-8", "replace")
            try:
                rows = cur.fetchmany(EXPORT_ROWS)
            except sqlite3.Error as e:  # the response has begun, so all that is left is to end the file here
                log(f"export {name}: {e}")
                return
            if line:
                rows = [line(r) for r in rows]
    finally:
        db.close()


def zip_to(out, files):
    """Write (name, chunks) pairs to `out` as one zip file, each compressed as it is read.

    `out` is a socket: zipfile cannot seek in it, so it writes each file's sizes after its data, which every
    current unzip reads. Nothing is held in memory or on disk but the chunk in hand.
    """
    now = time.gmtime()[:6]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, chunks in files:
            info = zipfile.ZipInfo(name, now)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16  # an ordinary file, when unpacked on Unix
            with z.open(info, "w") as f:
                for chunk in chunks:
                    f.write(chunk)


# ------------------------------------------------------------------- api ----

def refresher():
    """Precompute DB-backed results, so requests never wait on a query."""
    while True:
        try:
            cache["stats"] = window_stats()
            for span in RANGES.values():
                cache[f"hist-{span}"] = to_json(api_history(span))
        except sqlite3.Error as e:
            log(f"refresh: {e}")
        time.sleep(REFRESH)


def cached(key, fn):
    """Precomputed result, or fn() before the first refresh finishes."""
    return cache.get(key) or cache.setdefault(key, fn())


def servo_stats(src, since):
    n, s, sq, lo, hi = db_exec("SELECT SUM(n), SUM(sum), SUM(sumsq), MIN(min), MAX(max) FROM offsets "
                               "WHERE src=? AND ts>=?", (src, since))[0]
    if not n:
        return None
    mean = s / n
    return {"mean": mean * 1e-9, "sd": math.sqrt(max(0, sq / n - mean * mean)) * 1e-9,
            "max": max(abs(lo), abs(hi)) * 1e-9}


def window_stats():
    now, out = int(time.time()), {}
    for label, span in WINDOWS.items():
        w = {src: st for src in ("phc", "sys") if (st := servo_stats(src, now - span))}
        total, locked = db_exec("SELECT COUNT(*), SUM(locked) FROM minutes WHERE ts>=?", (now - span,))[0]
        w["avail"] = locked / total if total else None
        w["minutes"] = total  # recorded minutes; less than the window early on or after downtime
        out[label] = w
    days = {d: (l / c, c) for d, c, l in db_exec(
        "SELECT ts/86400, COUNT(*), SUM(locked) FROM minutes WHERE ts>=? GROUP BY 1",
        ((now // 86400 - 29) * 86400,))}  # per UTC day: the share locked, and the minutes on record
    out["days"] = [[d * 86400, *days.get(d, (None, 0))] for d in range(now // 86400 - 29, now // 86400 + 1)]
    # Lock streak ends at the last unlocked minute, or a gap of more than 5 minutes in the record.
    row = db_exec("SELECT ts, locked FROM (SELECT ts, locked, ts - LAG(ts) OVER (ORDER BY ts) AS gap "
                  "FROM minutes) WHERE locked=0 OR gap>300 OR gap IS NULL ORDER BY ts DESC LIMIT 1")
    out["locked_since"] = (row[0][0] + (0 if row[0][1] else 60)) if row else None
    return out


def fresh(servo):
    """Recent enough? chrony refclock samples are only read every POLL seconds."""
    return servo["age"] < STALE + (POLL if servo["via"] == "chrony" else 0)


def public_peer(peer, names):
    """A source as the API gives it: never its address.

    An NTP server's offset is the reading itself, as measured when chrony last asked it. chrony's own copy of it,
    shifted for every correction made to the clock since, is not a measurement; the detail sections give that as
    `adj`, with how long ago the source last answered.
    """
    out = {k: v for k, v in peer.items()
           if k not in ("addr", "lastrx", "meas", "est", "np", "span", "rfreq", "skew")}
    out["name"] = names[peer["name"]]
    if peer["mode"] == "^" and peer["meas"] is not None:
        out["offset"] = peer["meas"]
    if DETAIL:
        out.update(adj=peer["offset"], lastrx=peer["lastrx"] if peer["lastrx"] < 1 << 31 else None)
    return out


def detail_status(names):
    """The live values for the detail sections, as an `/api/status` entry; nothing unless they are on."""
    if not DETAIL:
        return {}
    with lock:
        out = dict(live["detail"] or dict.fromkeys(("track", "ntp", "net")))
        out["gnss"] = gnss_detail()
    if out["track"]:  # name the reference as the sources table does
        track = dict(out["track"])
        track["ref"] = names.get(track["ref"], track["ref"])
        out["track"] = track
    return {"detail": out}


def headline(chrony, phc, sys_clk, gnss):
    """The page's status, as (level, text): the first stage of the chain that is not as it should be."""
    phc_fresh, sys_fresh = bool(phc and fresh(phc)), bool(sys_clk and fresh(sys_clk))
    if REFCLOCK:  # no PHC: chrony steers the system clock straight from the refclock
        faults = (
            (not chrony, "bad", "NTP service down"),
            (not sys_fresh, "warn", f"No data from the {REFCLOCK} refclock"),
            (sys_fresh and sys_clk["state"] != 2, "warn", f"{REFCLOCK} refclock not selected"),
            (gnss["fix"] < 2, "warn", f"Locked to {REFCLOCK}, no GNSS fix"),
        )
        return next(((level, text) for bad, level, text in faults if bad), ("ok", "Locked to GNSS"))
    faults = (
        (not chrony, "bad", "NTP service down"),
        (not phc_fresh, "warn", "No PPS data from ts2phc"),
        (phc_fresh and phc["state"] != 2, "warn", "PHC not locked to PPS"),
        # The system clock (what NTP serves) must track the PHC too, when its offsets are known.
        (bool(sys_clk) and not sys_fresh, "warn", "No system clock data"),
        (sys_fresh and sys_clk["state"] != 2, "warn", "System clock not following PHC"),
        (gnss["fix"] < 2, "warn", "Locked to PPS, no GNSS fix"),
    )
    return next(((level, text) for bad, level, text in faults if bad), ("ok", "Locked to GNSS"))


def api_status():
    now = time.time()
    with lock:
        servo = {k: {"offset": v["offset"], "state": v["state"], "freq": v["freq"], "age": now - v["ts"],
                     "via": v["via"]} for k, v in live["servo"].items()}
        gnss = gnss_summary()
        sats = [{"g": s["g"], "ss": s["ss"], "u": s["u"]} for s in live["sats"]] if gnss["seen"] or gnss["used"] else []
        chrony, peers, adev, mix = live["chrony"], live["peers"], live["adev"], live["mix"]
        gnss_age = now - live["gnss"].get("ts", 0)
        galmon = live["galmon"] if now - live["galmon"].get("ts", 0) < 3 * GALMON_EVERY else None
    names = display_names(peers)
    peers = [public_peer(p, names) for p in peers]
    phc = servo.get("phc")
    sys_clk = servo.get("sys")
    # Health from each data source's freshness, not systemd state (a running daemon can still be stuck). `locked`
    # says whether a source that is fresh is also doing its job: a fix, or a servo that has locked.
    sources = [{"name": "gpsd", "ok": gnss_age < STALE, "locked": gnss["fix"] >= 2},
               {"name": "chrony", "ok": chrony is not None}]
    if REFCLOCK:  # no PHC: locked when chrony has the refclock selected and its samples are fresh
        sources.append({"name": "chrony " + REFCLOCK, "ok": bool(sys_clk and fresh(sys_clk)),
                        "locked": bool(sys_clk and sys_clk["state"] == 2)})
    else:
        sources.append({"name": "ts2phc", "ok": bool(phc and fresh(phc)), "locked": bool(phc and phc["state"] == 2)})
        if sys_clk:  # from phc2sys logs or chrony's PHC refclock
            sources.append({"name": "chrony PHC" if sys_clk["via"] == "chrony" else "phc2sys", "ok": fresh(sys_clk),
                            "locked": sys_clk["state"] == 2})
    status = headline(chrony, phc, sys_clk, gnss)
    return {"status": status[0], "status_text": status[1], "servo": servo, "gnss": gnss, "sats": sats,
            "chrony": chrony, "peers": peers, "mix": public_mix(mix, names), "sources": sources, "temp": read_temp(),
            **({"refclock": REFCLOCK} if REFCLOCK else {}),  # no key at all when unset, so that output is unchanged
            "stats": cached("stats", window_stats), "adev": adev, "adev_info": live["adev_info"], "galmon": galmon,
            "cirt": live["cirt"], "now": time.time(), "pulse": bool(PULSE_STREAMS) and not REFCLOCK,
            **detail_status(names)}


def carry_in(rows, before):
    """A range's rows with the one row from just before it in front, when there is one.

    Not when the range's first row is no later than it: a bucket's time is rounded down, so the first bucket can
    itself begin before the range does.
    """
    return rows if not before or (rows and before[0][0] >= rows[0][0]) else before + rows


def api_history(span):
    now = int(time.time())
    step = max(BUCKET, span // 300 // BUCKET * BUCKET)
    since = now - span
    out = {"step": step, "since": since, "now": now, "servo": {}, "freq": {}, "peers": {}, "galmon": {}}
    for src in ("phc", "sys"):  # offsets in s; the servo's frequency correction in ppb, weighted by its samples
        rows = db_exec("SELECT ts/?*? AS b, SUM(n), SUM(sum), MIN(min), MAX(max), "
                       "SUM(freq*n)/SUM(CASE WHEN freq IS NOT NULL THEN n END) FROM offsets "
                       "WHERE src=? AND ts>=? AND n>0 GROUP BY b ORDER BY b", (step, step, src, since))
        if rows:
            out["servo"][src] = [[b, s / n * 1e-9, lo * 1e-9, hi * 1e-9] for b, n, s, lo, hi, _ in rows]
            out["freq"][src] = [[r[0], round(r[5], 3)] for r in rows if r[5] is not None]
    with lock:
        peers = [p for p in live["peers"] if p["mode"] == "^"]
    for name, shown in display_names(peers).items():
        rows = db_exec("SELECT ts/?*? AS b, AVG(offset) FROM peers WHERE name=? AND ts>=? GROUP BY b ORDER BY b",
                       (step, step, name, since))
        # And the last reading before the range, at its own time: a server asked every quarter of an hour then
        # still has a line on a ten-minute chart.
        out["peers"][shown] = [list(r) for r in carry_in(rows, db_exec(
            "SELECT ts, offset FROM peers WHERE name=? AND ts<? AND ts>=? ORDER BY ts DESC LIMIT 1",
            (name, since, since - 2400)))]
    out["mix"] = [list(r) for r in db_exec(  # the servers combined chrony's way, recorded once a minute
        "SELECT ts/?*? AS b, AVG(offset) FROM peers WHERE name=? AND ts>=? GROUP BY b ORDER BY b",
        (step, step, COMBINED, since))]
    rows = db_exec("SELECT ts/?*? AS b, AVG(gps_utc), AVG(gst_utc), AVG(glo_utc), AVG(bds_utc), AVG(gst_gps), "
                   "AVG(glo_gps) FROM galmon WHERE ts>=? GROUP BY b ORDER BY b", (step, step, since))
    rows = carry_in(rows, db_exec("SELECT ts, gps_utc, gst_utc, glo_utc, bds_utc, gst_gps, glo_gps FROM galmon "
                                  "WHERE ts<? AND ts>=? ORDER BY ts DESC LIMIT 1", (since, since - 3 * GALMON_EVERY)))
    for i, k in enumerate(GALMON_KEYS, 1):
        out["galmon"][k] = [[r[0], r[i] * 1e-9] for r in rows if r[i] is not None]
    if DETAIL:
        out["detail"] = {
            "cols": ["t", *DETAIL_COLS],
            "rows": [[r[0], *(v if v is None else float(f"{v:.6g}") for v in r[1:])]
                     for r in db_exec(DETAIL_SQL, (step, step, since))]}
        out["events"] = [list(r) for r in db_exec("SELECT ts, kind, detail FROM events WHERE ts>=? "
                                                  "ORDER BY ts DESC LIMIT 200", (since,))]
    return out


def to_json(obj):
    return json.dumps(obj, allow_nan=False, separators=(",", ":")).encode()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128  # listen backlog; Python's default of 5 refuses bursts
    slots = threading.BoundedSemaphore(MAX_CONN)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):  # pylint: disable=consider-using-with
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "time-status"
    timeout = 10  # seconds; drops slow or idle clients

    begun = False  # an answer has been started, so an error can no longer be reported with a status of its own

    def start(self, code, ctype, cache_control, headers=()):
        """Status line and headers. With no Content-Length among them, the body runs until the connection ends."""
        self.begun = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", state["csp"])
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()

    def send(self, code, body, ctype, cache_control):
        self.start(code, ctype, cache_control, [("Content-Length", str(len(body)))])
        if self.command != "HEAD":
            self.wfile.write(body)

    def pulses(self):
        """Server-sent events, one for each GPS pulse ts2phc timestamps, to at most PULSE_STREAMS viewers at once."""
        if self.command == "HEAD":
            self.start(200, "text/event-stream", "no-store")
            return
        addr = self.client_address[0]
        with pulse_cv:  # a slot, unless all are taken or this address already has its share of them
            free = sum(pulse_streams.values()) < PULSE_STREAMS and pulse_streams[addr] < PULSE_PER_ADDR
            if free:
                pulse_streams[addr] += 1
            seen = pulse["n"]
        if not free:
            self.send(503, b"Busy\n", "text/plain; charset=utf-8", "no-store")
            return
        try:
            self.start(200, "text/event-stream", "no-store", headers=[("X-Accel-Buffering", "no")])
            # The browser reconnects when the stream ends; a short wait, so no pulse is missed in between.
            self.wfile.write(b"retry: 250\n\n")
            end = time.monotonic() + PULSE_LIFE
            while time.monotonic() < end and not self.gone():
                with pulse_cv:
                    if pulse["n"] == seen:
                        pulse_cv.wait(PULSE_IDLE)
                    new, seen, last = pulse["n"] != seen, pulse["n"], pulse["last"]
                self.wfile.write(b"data: " + to_json(last) + b"\n\n" if new else b": idle\n\n")
        except OSError:  # the viewer left, or stopped reading
            pass
        finally:
            with pulse_cv:
                pulse_streams[addr] -= 1
                if not pulse_streams[addr]:
                    del pulse_streams[addr]

    def gone(self):
        """Has the viewer closed the connection? It sends nothing after its request, so anything to read is the end."""
        return bool(select.select([self.connection], [], [], 0)[0]) and not self.connection.recv(1, socket.MSG_PEEK)

    def do_GET(self):  # pylint: disable=invalid-name
        url = urlsplit(self.path)
        try:
            if url.path == "/":  # Ignore query strings like ?utm_source on shared links.
                self.send(200, state["page"], "text/html; charset=utf-8", "max-age=300")
            elif url.path == "/api/status" and not url.query:
                self.send(200, to_json(api_status()), "application/json", "no-store")
            elif url.path == "/api/history" and url.query in HISTORY_QUERIES:
                span = HISTORY_QUERIES[url.query]
                self.send(200, cached(f"hist-{span}", lambda: to_json(api_history(span))),
                          "application/json", f"max-age={REFRESH}")
            elif url.path == "/api/pulse" and not url.query and PULSE_STREAMS:
                self.pulses()
            elif DETAIL and f"{url.path}?{url.query}" in EXPORT_QUERIES:
                self.export(*EXPORT_QUERIES[f"{url.path}?{url.query}"])
            else:
                self.send(404, b"Not found\n", "text/plain; charset=utf-8", "max-age=300")
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass
        except Exception as e:  # pylint: disable=broad-exception-caught
            log(f"http: {type(e).__name__}: {e}")
            if self.begun:  # part of an answer is out already: nothing to add to it
                return
            try:
                self.send(500, b"Internal error\n", "text/plain; charset=utf-8", "no-store")
            except OSError:
                pass

    do_HEAD = do_GET

    def export(self, names, key):
        """Download of stored history, one at a time: one dataset as CSV, or several as a zip of their CSV files."""
        stamp, zipped = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()), len(names) > 1
        files = [f"{EXPORT_HOST}-{name}-{key}-{stamp}.csv" for name in names]
        ctype = "application/zip" if zipped else "text/csv; charset=utf-8"
        headers = [("Content-Disposition",
                    f'attachment; filename="{f"{EXPORT_HOST}-all-{key}-{stamp}.zip" if zipped else files[0]}"')]
        if self.command == "HEAD":  # the headers alone, without taking the one export slot
            self.start(200, ctype, "no-store", headers=headers)
            return
        if not export_slot.acquire(blocking=False):  # pylint: disable=consider-using-with
            busy = b"Busy\n"
            self.start(503, "text/plain; charset=utf-8", "no-store",
                       [("Content-Length", str(len(busy))), ("Retry-After", str(EXPORT_RETRY))])
            self.wfile.write(busy)
            return
        since = int(time.time()) - EXPORT_RANGES[key] if EXPORT_RANGES[key] else 0
        tables = [export_chunks(name, since) for name in names]  # nothing is read until a table's turn comes
        try:
            first = next(tables[0])  # opens the database and starts the query, while an error can still be answered
            self.start(200, ctype, "no-store", headers=headers)
            parts = [itertools.chain([first], tables[0]), *tables[1:]]
            if zipped:
                zip_to(self.wfile, zip(files, parts))
            else:
                for chunk in parts[0]:
                    self.wfile.write(chunk)
        finally:  # also when the viewer goes away or stalls: the write raises once the socket times out
            for chunks in tables:
                chunks.close()
            export_slot.release()

    def send_error(self, code, message=None, explain=None):
        """Minimal error body for malformed requests, without echoing anything back."""
        self.close_connection = True
        try:
            self.send(code, b"Bad request\n", "text/plain; charset=utf-8", "no-store")
        except OSError:
            pass

    def version_string(self):
        return self.server_version

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        pass


def csp_hash(page, tag):
    """CSP source for the single inline <script> or <style> in the page."""
    body = re.search(rf"<{tag}>(.*?)</{tag}>", page, re.S)[1]
    return "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "index.html"), encoding="utf-8") as f:
        page = f.read().replace("__TITLE__", html.escape(TITLE))
    # Hash before adding info.html, so the CSP never allows scripts or styles from it.
    state["csp"] = (f"default-src 'none'; script-src {csp_hash(page, 'script')}; style-src {csp_hash(page, 'style')}; "
                    "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    try:
        with open(os.path.join(here, "info.html"), encoding="utf-8") as f:
            info = f.read().strip()
    except FileNotFoundError:
        info = ""
    page = page.replace("__INFO__", f'<section class="info">\n{info}\n</section>' if info else "")
    state["page"] = page.encode()
    state["db"] = sqlite3.connect(DB_PATH, check_same_thread=False)
    state["db"].execute("PRAGMA journal_mode=WAL")
    state["db"].executescript(SCHEMA)
    if DETAIL:
        note_boot()
    # DASH_REFCLOCK: no ts2phc or phc2sys logs to follow, so the journal is only read for the detail sections' events.
    readers = (gpsd_reader, poller) if REFCLOCK and not DETAIL else (gpsd_reader, journal_reader, poller)
    for fn in readers + (adev_worker, refresher, galmon_reader, cirt_reader):
        threading.Thread(target=fn, daemon=True).start()
    server = Server((BIND, PORT), Handler)
    log(f"time-status on {BIND or '*'}:{PORT}, db {DB_PATH}")
    server.serve_forever()


if __name__ == "__main__":
    if sys.argv[1:] == ["--ntp-stats"]:
        ntp_stats_writer()
    else:
        main()
