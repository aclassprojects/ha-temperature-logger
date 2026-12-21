#!/usr/bin/env python3
"""Temperature Logger: polls Home Assistant sensors into SQLite and serves
a web page with filtering, averages, CSV export and a printable report.
Standard library only."""
import csv
import io
import json
import math
import os
import random
import re
import signal
import sqlite3
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

DATA_DIR = os.environ.get("DATA_DIR", "/data")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8099"))


def load_options():
    try:
        with open(os.path.join(DATA_DIR, "options.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


OPT = load_options()
DEMO = bool(OPT.get("demo_data")) or os.environ.get("DEMO") == "1"
# Demo readings are kept in a separate database so they never mix with real ones.
DB = os.path.join(DATA_DIR, "demo.db" if DEMO else "temps.db")
# Settings saved from the web page's Settings menu. Once saved they take
# priority over the values on the app's Configuration tab.
SETTINGS_FILE = os.path.join(DATA_DIR, "demo_settings.json" if DEMO else "settings.json")
OPEN_SETTINGS = bool(OPT.get("settings_on_direct_page")) or os.environ.get("OPEN_SETTINGS") == "1"
INGRESS_IP = "172.30.32.2"  # Home Assistant's own proxy (the sidebar page)
ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
WAKE = threading.Event()
SITE, POLL, SENSORS, NAMES = "Temperature Monitor", 300, [], {}


def clean_config(src):
    site = str(src.get("site_name") or "Temperature Monitor").strip()[:60]
    try:
        poll = int(src.get("poll_seconds", 300))
    except (TypeError, ValueError):
        poll = 300
    sensors, seen = [], set()
    for s in src.get("sensors") or []:
        eid = str(s.get("entity_id", "")).strip().lower()
        if not ENTITY_RE.match(eid) or eid in seen:
            continue
        seen.add(eid)
        hum = s.get("humidity_entity")
        if hum is None:  # not set: assume the matching humidity sensor of the same device
            hum = eid[:-len("_temperature")] + "_humidity" if eid.endswith("_temperature") else ""
        hum = str(hum).strip().lower()
        sensors.append({"entity_id": eid, "name": (str(s.get("name") or "").strip() or eid)[:40],
                        "humidity_entity": hum if ENTITY_RE.match(hum) else ""})
    return {"site_name": site, "poll_seconds": max(30, min(3600, poll)), "sensors": sensors[:12]}


def apply_config(cfg):
    global SITE, POLL, SENSORS, NAMES
    SITE, POLL, SENSORS = cfg["site_name"], cfg["poll_seconds"], cfg["sensors"]
    NAMES = {s["entity_id"]: s["name"] for s in SENSORS}


def load_config():
    src = dict(OPT)
    try:
        with open(SETTINGS_FILE) as f:
            src.update(json.load(f))
    except (FileNotFoundError, ValueError):
        pass
    cfg = clean_config(src)
    if DEMO and not cfg["sensors"]:
        cfg["sensors"] = [{"entity_id": f"sensor.demo_{i}", "name": n, "humidity_entity": ""} for i, n in
                          enumerate(["Workshop", "Paint Bay", "Store Room", "Office"], 1)]
    apply_config(cfg)
    return cfg


def save_config(data):
    cfg = clean_config(data)
    tmp = SETTINGS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=1)
    os.replace(tmp, SETTINGS_FILE)
    apply_config(cfg)
    STATUS.clear()
    WAKE.set()  # take a reading straight away with the new settings
    return cfg


load_config()

def supervisor_token():
    """The token Home Assistant gives the app. The base image's init system can
    hide container environment variables from the app, so also look in the
    files where it keeps them."""
    tok = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HASSIO_TOKEN")
    for d in ("/run/s6/container_environment", "/var/run/s6/container_environment"):
        if tok:
            break
        for name in ("SUPERVISOR_TOKEN", "HASSIO_TOKEN"):
            try:
                with open(os.path.join(d, name)) as f:
                    tok = f.read().strip()
                if tok:
                    break
            except OSError:
                pass
    return tok


if supervisor_token():
    HA_BASE, HA_TOKEN = "http://supervisor/core/api", supervisor_token()
else:
    HA_BASE = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/") + "/api"
    HA_TOKEN = os.environ.get("HA_TOKEN", "")

STATUS = {}  # entity_id -> last error text ("" when OK)


def ha_get(path):
    req = urllib.request.Request(HA_BASE + path, headers={
        "Authorization": "Bearer " + HA_TOKEN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)


def find_timezone():
    name = os.environ.get("TZ_NAME")
    if not name and not DEMO:
        try:
            name = ha_get("/config").get("time_zone")
        except Exception as e:
            print("Could not read time zone from Home Assistant:", e)
    try:
        return ZoneInfo(name or "Europe/London")
    except Exception:
        return ZoneInfo("Europe/London")


TZ = find_timezone()


def db():
    con = sqlite3.connect(DB, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    return con


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS readings(
            sensor TEXT NOT NULL, ts INTEGER NOT NULL, temp REAL NOT NULL,
            ldate TEXT NOT NULL, dow INTEGER NOT NULL, mins INTEGER NOT NULL,
            PRIMARY KEY(sensor, ts))""")
        con.execute("CREATE INDEX IF NOT EXISTS idx_when ON readings(ldate, mins)")
        if "hum" not in [c[1] for c in con.execute("PRAGMA table_info(readings)")]:
            con.execute("ALTER TABLE readings ADD COLUMN hum REAL")  # humidity, added in 1.6.0


def row(sensor, ts, temp, hum=None):
    d = datetime.fromtimestamp(ts, TZ)
    return (sensor, ts, round(temp, 2), d.strftime("%Y-%m-%d"), d.weekday(),
            d.hour * 60 + d.minute, None if hum is None else round(hum, 1))


INSERT = "INSERT OR IGNORE INTO readings(sensor,ts,temp,ldate,dow,mins,hum) VALUES(?,?,?,?,?,?,?)"
# When a reading already exists but has no humidity yet, fill the humidity in.
UPSERT = INSERT.replace("OR IGNORE ", "") + (
    " ON CONFLICT(sensor,ts) DO UPDATE SET hum=excluded.hum"
    " WHERE readings.hum IS NULL AND excluded.hum IS NOT NULL")


def store(rows):
    if rows:
        with db() as con:
            con.executemany(INSERT, rows)


# ---------- data collection ----------
def demo_temp(i, ts):
    day = 2 * math.pi * ((ts % 86400) / 86400 - 0.6)
    rnd = random.Random(ts * 7 + i)
    return 14 + 2 * i + 3.5 * math.cos(day) + 2 * math.sin(ts / 600000 + i) + rnd.uniform(-0.3, 0.3)


def demo_hum(i, ts):
    day = 2 * math.pi * ((ts % 86400) / 86400 - 0.1)
    return 52 + 3 * i + 9 * math.cos(day) + 4 * math.sin(ts / 400000 + i) + random.Random(ts * 3 + i).uniform(-0.5, 0.5)


def seed_demo():
    with db() as con:
        if con.execute("SELECT COUNT(*) FROM readings").fetchone()[0]:
            return
    now = int(time.time())
    now -= now % POLL
    rows = [row(s["entity_id"], ts, demo_temp(i, ts), demo_hum(i, ts))
            for ts in range(now - 60 * 86400, now, POLL)
            for i, s in enumerate(SENSORS)]
    store(rows)
    print(f"Demo mode: created {len(rows)} sample readings")


def poll_once():
    ts = int(time.time())
    ts -= ts % POLL
    rows = []
    for i, s in enumerate(list(SENSORS)):
        eid = s["entity_id"]
        try:
            hum = None
            if DEMO:
                val, hum = demo_temp(i, ts), demo_hum(i, ts)
            else:
                st = ha_get("/states/" + eid)
                val = float(st["state"])
                if "F" in str(st.get("attributes", {}).get("unit_of_measurement", "")):
                    val = (val - 32) * 5 / 9
                if s.get("humidity_entity"):
                    try:
                        hum = float(ha_get("/states/" + s["humidity_entity"])["state"])
                    except Exception:
                        hum = None  # no humidity sensor, or it has no value yet
            rows.append(row(eid, ts, val, hum))
            STATUS[eid] = ""
        except Exception as e:
            msg = str(e)
            if "404" in msg:
                msg = "Entity not found in Home Assistant - check the entity ID"
            elif isinstance(e, ValueError):
                msg = "Sensor is unavailable"
            if STATUS.get(eid) != msg:
                print(f"{eid}: {msg}")
            STATUS[eid] = msg
    store(rows)


def poll_loop():
    while True:
        WAKE.clear()
        try:
            poll_once()
        except Exception as e:
            print("Poll failed:", e)
        WAKE.wait(POLL - time.time() % POLL + 1)


# ---------- queries ----------
def hhmm(s, default=0):
    try:
        h, m = s.split(":")
        return max(0, min(1440, int(h) * 60 + int(m)))
    except Exception:
        return default


def parse_filter(q):
    today = datetime.now(TZ).date()

    def d(key, fallback):
        try:
            return date.fromisoformat(q.get(key, [""])[0])
        except ValueError:
            return fallback
    dfrom, dto = d("from", today - timedelta(days=6)), d("to", today)
    if dfrom > dto:
        dfrom, dto = dto, dfrom
    raw = q.get("days", ["0,1,2,3,4,5,6"])[0]
    days = sorted({int(x) for x in raw.split(",") if x.strip().isdigit() and int(x) <= 6})
    start, end = hhmm(q.get("start", ["00:00"])[0]), hhmm(q.get("end", ["00:00"])[0])
    where, params = ["ldate >= ?", "ldate <= ?"], [dfrom.isoformat(), dto.isoformat()]
    if len(days) < 7:
        where.append("dow IN (%s)" % ",".join(map(str, days)) if days else "0")
    if start != end:
        where.append("(mins >= ? AND mins < ?)" if start < end else "(mins >= ? OR mins < ?)")
        params += [start, end]
    wanted = [x.strip() for x in q.get("sensors", [""])[0].split(",") if x.strip()]
    chosen = [e for e in NAMES if e in wanted] or list(NAMES)
    if chosen:
        where.append("sensor IN (%s)" % ",".join("?" * len(chosen)))
        params += chosen
    return {"from": dfrom, "to": dto, "days": days, "start": start, "end": end,
            "sensors": chosen, "where": " AND ".join(where), "params": params}


def fmt_ts(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M")


def r1(v):
    return None if v is None else round(v, 1)


def run_query(q):
    f = parse_filter(q)
    w, p = f["where"], f["params"]
    humidity = q.get("metric", [""])[0] == "humidity"
    col = "hum" if humidity else "temp"
    if humidity:
        w += " AND hum IS NOT NULL"
    span = (f["to"] - f["from"]).days + 1
    bucket = POLL // 60 or 1
    for limit, size in ((2, 0), (8, 30), (35, 60), (100, 180), (10 ** 9, 1440)):
        if span <= limit:
            bucket = max(bucket, size)
            break
    con = db()
    stats = {}
    for s, avg, mn, mx, n in con.execute(
            f"SELECT sensor, AVG({col}), MIN({col}), MAX({col}), COUNT(*) FROM readings WHERE {w} GROUP BY sensor", p):
        lo = con.execute(f"SELECT ts FROM readings WHERE {w} AND sensor=? ORDER BY {col} ASC, ts LIMIT 1", p + [s]).fetchone()
        hi = con.execute(f"SELECT ts FROM readings WHERE {w} AND sensor=? ORDER BY {col} DESC, ts LIMIT 1", p + [s]).fetchone()
        stats[s] = {"avg": r1(avg), "min": r1(mn), "max": r1(mx), "count": n,
                    "min_at": fmt_ts(lo[0]), "max_at": fmt_ts(hi[0])}
    overall = con.execute(f"SELECT AVG({col}), MIN({col}), MAX({col}), COUNT(*) FROM readings WHERE {w}", p).fetchone()
    series = {s: [] for s in f["sensors"]}
    for ld, m, s, avg in con.execute(
            f"SELECT ldate, (mins/{bucket})*{bucket} AS m, sensor, AVG({col}) FROM readings WHERE {w} "
            f"GROUP BY ldate, m, sensor ORDER BY ldate, m", p):
        if s in series:
            series[s].append([f"{ld}T{m // 60:02d}:{m % 60:02d}", round(avg, 2)])
    daily = {}
    for ld, s, avg, mn, mx in con.execute(
            f"SELECT ldate, sensor, AVG({col}), MIN({col}), MAX({col}) FROM readings WHERE {w} "
            f"GROUP BY ldate, sensor ORDER BY ldate", p):
        daily.setdefault(ld, {})[s] = [r1(avg), r1(mn), r1(mx)]
    hourly = None
    if q.get("hourly", [""])[0] in ("1", "true", "on"):
        hours = {}
        for ld, hr, s, avg, mn, mx in con.execute(
                f"SELECT ldate, mins/60 AS hr, sensor, AVG({col}), MIN({col}), MAX({col}) FROM readings WHERE {w} "
                f"GROUP BY ldate, hr, sensor ORDER BY ldate, hr", p):
            hours.setdefault(f"{ld} {hr:02d}:00", {})[s] = [r1(avg), r1(mn), r1(mx)]
        hourly = [{"hour": k, "values": v} for k, v in hours.items()]
    con.close()
    return {
        "hourly": hourly,
        "metric": "humidity" if humidity else "temperature", "unit": "%" if humidity else "\u00b0C",
        "filter": {"from": f["from"].isoformat(), "to": f["to"].isoformat(), "days": f["days"],
                   "start": f["start"], "end": f["end"],
                   "all_sensors": len(f["sensors"]) == len(NAMES)},
        "sensors": [{"id": k, "name": v, "i": i} for i, (k, v) in enumerate(NAMES.items())
                    if k in f["sensors"]],
        "stats": stats,
        "overall": {"avg": r1(overall[0]), "min": r1(overall[1]), "max": r1(overall[2]), "count": overall[3]},
        "bucket_minutes": bucket, "series": series,
        "daily": [{"date": k, "values": v} for k, v in daily.items()],
    }


def temperature_entities(kind="temperature", units=("\u00b0C", "\u00b0F")):
    """Temperature (or humidity) sensors known to Home Assistant, for the Settings picker."""
    if DEMO:
        return []
    out = []
    try:
        for st in ha_get("/states"):
            eid, a = st.get("entity_id", ""), st.get("attributes", {})
            if eid.startswith("sensor.") and (a.get("device_class") == kind
                                              or (units and a.get("unit_of_measurement") in units)):
                out.append({"entity_id": eid, "label": a.get("friendly_name") or eid,
                            "state": st.get("state")})
    except Exception as e:
        print("Could not list sensors from Home Assistant:", e)
    return sorted(out, key=lambda x: x["label"].lower())


def current(admin=False):
    con = db()
    out = []
    for eid, name in NAMES.items():
        r = con.execute("SELECT ts, temp, hum FROM readings WHERE sensor=? ORDER BY ts DESC LIMIT 1", (eid,)).fetchone()
        out.append({"id": eid, "name": name, "temp": r1(r[1]) if r else None, "hum": r1(r[2]) if r else None,
                    "at": fmt_ts(r[0]) if r else None,
                    "stale": bool(r) and time.time() - r[0] > max(3 * POLL, 900),
                    "error": STATUS.get(eid, "")})
    con.close()
    lp = logo_file()[0]
    return {"site": SITE, "demo": DEMO, "admin": admin, "poll_seconds": POLL,
            "logo": int(os.path.getmtime(lp)) if lp else 0, "timezone": str(TZ),
            "now": datetime.now(TZ).strftime("%Y-%m-%d %H:%M"), "sensors": out}


def export_csv(q):
    f = parse_filter(q)
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(["Date", "Time", "Sensor", "Temperature (C)", "Humidity (%)"])
    con = db()
    for ts, s, t, h in con.execute(f"SELECT ts, sensor, temp, hum FROM readings WHERE {f['where']} ORDER BY ts, sensor", f["params"]):
        d = datetime.fromtimestamp(ts, TZ)
        out.writerow([d.strftime("%Y-%m-%d"), d.strftime("%H:%M"), NAMES.get(s, s), f"{t:.1f}",
                      "" if h is None else f"{h:.1f}"])
    con.close()
    return buf.getvalue().encode("utf-8-sig"), f"readings_{f['from']}_to_{f['to']}.csv"


def import_csv(text):
    """Import past readings. Lines of: entity_id, local date and time, temperature,
    and optionally humidity. Existing temperatures are never overwritten; a humidity
    value is added to an existing reading only where that reading has none."""
    rows, bad, unknown_names = [], 0, 0
    by_name = {v.lower(): k for k, v in NAMES.items()}
    for line in csv.reader(io.StringIO(text)):
        if len(line) < 3:
            continue
        eid = line[0].strip().lower()
        if len(line) >= 4 and re.match(r"^\d{4}-\d\d-\d\d$", line[0].strip()):
            # This app's own "Download readings" format: date, time, sensor name, temperature
            eid = by_name.get(line[2].strip().lower(), "")
            line = [eid, line[0].strip() + " " + line[1].strip(), line[3]] + line[4:5]
            if not eid:
                unknown_names += 1
                continue
        try:
            when = line[1].strip().replace("T", " ")
            fmt = "%Y-%m-%d %H:%M:%S" if when.count(":") == 2 else "%Y-%m-%d %H:%M"
            ts = int(datetime.strptime(when, fmt).replace(tzinfo=TZ).timestamp())
            temp = float(line[2])
        except ValueError:
            bad += 1  # header line or unreadable row
            continue
        if not ENTITY_RE.match(eid) or not -60 <= temp <= 100:
            bad += 1
            continue
        try:
            hum = float(line[3]) if len(line) > 3 and line[3].strip() != "" else None
        except ValueError:
            hum = None
        if hum is not None and not 0 <= hum <= 100:
            hum = None
        rows.append(row(eid, ts, temp, hum))
    with db() as con:
        before = con.execute("SELECT COUNT(*), COUNT(hum) FROM readings").fetchone()
        con.executemany(UPSERT, rows)
        now_ = con.execute("SELECT COUNT(*), COUNT(hum) FROM readings").fetchone()
        before, after, hum_added = before[0], now_[0], now_[1] - before[1]
    dates = sorted(r[3] for r in rows)
    return {"rows_read": len(rows), "added": after - before, "already_present": len(rows) - (after - before),
            "skipped": bad, "humidity_values_added": hum_added, "unmatched_sensor_names": unknown_names, "from": dates[0] if dates else None, "to": dates[-1] if dates else None,
            "unknown_sensors": sorted({r[0] for r in rows} - set(NAMES))}


LOGO_TYPES = {"png": "image/png", "jpg": "image/jpeg"}


def logo_file():
    for ext in LOGO_TYPES:
        p = os.path.join(DATA_DIR, "customer_logo." + ext)
        if os.path.isfile(p):
            return p, LOGO_TYPES[ext]
    return None, None


def save_logo(data):
    ext = "png" if data[:4] == b"\x89PNG" else "jpg" if data[:2] == b"\xff\xd8" else None
    if data and not ext:
        raise ValueError("The logo must be a PNG or JPEG image")
    for old in LOGO_TYPES:
        try:
            os.remove(os.path.join(DATA_DIR, "customer_logo." + old))
        except FileNotFoundError:
            pass
    if not data:
        return {"logo": False}
    with open(os.path.join(DATA_DIR, "customer_logo." + ext), "wb") as f:
        f.write(data)
    return {"logo": True}


# ---------- web server ----------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, body, ctype, extra=None, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        extra = {"Cache-Control": "no-store", **(extra or {})}
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def is_admin(self):
        return OPEN_SETTINGS or self.client_address[0] == INGRESS_IP

    def do_POST(self):
        try:
            path = urlparse(self.path).path.rstrip("/")
            if path not in ("/api/settings", "/api/import", "/api/logo"):
                return self.send(b"Not found", "text/plain", code=404)
            if not self.is_admin():
                return self.send(b'{"error": "Settings can only be changed from inside Home Assistant"}',
                                 "application/json", code=403)
            n = int(self.headers.get("Content-Length") or 0)
            if n > {"/api/import": 30_000_000, "/api/logo": 3_000_000}.get(path, 65536):
                return self.send(b'{"error": "Too large"}', "application/json", code=413)
            if path == "/api/logo":
                return self.send(json.dumps(save_logo(self.rfile.read(n))).encode(), "application/json")
            if path == "/api/import":
                res = import_csv(self.rfile.read(n).decode("utf-8-sig", "replace"))
                print("History import:", res)
                return self.send(json.dumps(res).encode(), "application/json")
            cfg = save_config(json.loads(self.rfile.read(n) or b"{}"))
            print(f"Settings saved: every {cfg['poll_seconds']}s, {len(cfg['sensors'])} sensors")
            self.send(json.dumps(cfg).encode(), "application/json")
        except Exception as e:
            print("Saving settings failed:", e)
            self.send(json.dumps({"error": str(e)}).encode(), "application/json", code=400)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path.rstrip("/") or "/"
        try:
            if path == "/":
                with open(os.path.join(APP_DIR, "index.html"), "rb") as f:
                    self.send(f.read(), "text/html; charset=utf-8")
            elif path == "/logo":
                lp, kind = logo_file()
                if not lp:
                    return self.send(b"No logo", "text/plain", code=404)
                with open(lp, "rb") as f:
                    self.send(f.read(), kind)
            elif path.startswith("/static/"):
                name = os.path.basename(path)
                kind = {"png": "image/png", "jpg": "image/jpeg"}.get(name.rsplit(".", 1)[-1])
                full = os.path.join(APP_DIR, "static", name)
                if not kind or not os.path.isfile(full):
                    return self.send(b"Not found", "text/plain", code=404)
                with open(full, "rb") as f:
                    self.send(f.read(), kind, {"Cache-Control": "max-age=86400"})
            elif path == "/api/status":
                self.send(json.dumps(current(self.is_admin())).encode(), "application/json")
            elif path == "/api/settings":
                if not self.is_admin():
                    return self.send(b'{"error": "Not available here"}', "application/json", code=403)
                cfg = {"site_name": SITE, "poll_seconds": POLL, "sensors": SENSORS, "humidity_candidates": temperature_entities("humidity", ()),
                       "candidates": temperature_entities()}
                self.send(json.dumps(cfg).encode(), "application/json")
            elif path == "/api/query":
                self.send(json.dumps(run_query(q)).encode(), "application/json")
            elif path == "/api/export.csv":
                body, name = export_csv(q)
                self.send(body, "text/csv; charset=utf-8",
                          {"Content-Disposition": f'attachment; filename="{name}"'})
            else:
                self.send(b"Not found", "text/plain", code=404)
        except BrokenPipeError:
            pass
        except Exception as e:
            print("Request failed:", self.path, e)
            self.send(json.dumps({"error": str(e)}).encode(), "application/json", code=500)


if __name__ == "__main__":
    init_db()
    if DEMO:
        seed_demo()
    signal.signal(signal.SIGTERM, lambda *a: os._exit(0))
    print("Home Assistant API:", HA_BASE, "(token found)" if HA_TOKEN else "(NO TOKEN - readings will fail)")
    print("Sensors:", ", ".join(NAMES) or "none configured")
    print(f"Temperature Logger: {len(SENSORS)} sensors, every {POLL}s, time zone {TZ}"
          + (" (DEMO DATA)" if DEMO else ""))
    threading.Thread(target=poll_loop, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
