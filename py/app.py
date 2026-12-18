"""GooseBiking - personal weather app for picking the best time to ride.

Run with start.bat (Windows) or `python app.py`. Starts a small local web server
and opens it in a chromeless Edge/Chrome window. Shuts itself down a few
minutes after the window is closed. Standard library only.
"""
import json
import logging
import logging.handlers
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import clothing  # noqa: E402
import engine  # noqa: E402
import forecastcheck  # noqa: E402
import nws  # noqa: E402
import ridelog  # noqa: E402
import scoring  # noqa: E402
from tzutil import Zone  # noqa: E402

APP_ID = "goosebiking"
VERSION = "2.12"
OLD_APP_IDS = ("goosebiking", "bikewindow")  # earlier releases answer /api/ping too
PORT = 8765
DATA = os.path.join(HERE, "data")
SETTINGS_PATH = os.path.join(DATA, "settings.json")
STATIC = os.path.join(HERE, "static")

THEMES = ("system", "light", "dark")
TINTS = ("slate", "forest", "sunset", "plum", "graphite")

DEFAULT_SETTINGS = {
    "label": "Reston, VA",
    "lat": 38.9586,
    "lon": -77.3570,
    "ride_minutes": 90,
    "min_score": 50,
    "allow_nautical": False,
    "allow_night": False,
    "station": "",
    "contact": "",
    "table_interval": 60,
    "temp_basis": "feels",
    "wake_time": "06:00",
    "sleep_time": "23:00",
    "waking_only": False,
    "work_enabled": False,
    "work_days": [0, 1, 2, 3, 4],
    "work_start": "09:00",
    "work_end": "17:00",
    "lunch_on": True,
    "lunch_start": "12:00",
    "lunch_end": "13:00",
    "work_penalty": 50,
    "advisory_penalty": 30,
    "routes": [],
    "temp_feel": "normal",
    "default_pace": "steady",
    "wardrobe": None,          # None = the starter wardrobe
    "clothing_reset": 0,       # ride-log clothing answers before this time are ignored
    "route": "",
    "theme": "system",         # system | light | dark
    "tint": "slate",
    "limits": {k: scoring.DEFAULTS[k] for k in scoring.USER_LIMITS},
}

os.makedirs(DATA, exist_ok=True)
_handler = logging.handlers.RotatingFileHandler(
    os.path.join(DATA, "app.log"), maxBytes=256 * 1024, backupCount=2, encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_handler])
log = logging.getLogger(APP_ID)

# Requests that change anything must carry this header. A web page on another
# site can't add a custom header to a request to this server without a CORS
# preflight, which this server never approves, so it can't quit the app or
# change settings. Old GooseBiking versions ignore the header, so takeover still works.
WRITE_HEADER = "X-GooseBiking"
LOCAL_HOSTS = ("127.0.0.1", "localhost")


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            s.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception:
        log.exception("could not read settings; using defaults")
    return s


def save_settings(s):
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    os.replace(tmp, SETTINGS_PATH)


def user_agent(settings):
    contact = (settings.get("contact") or "").strip()
    ua = "GooseBiking/%s (personal weather app" % VERSION
    return ua + (", " + contact + ")" if contact else ")")


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.settings = load_settings()
        self.cache = nws.Cache(os.path.join(DATA, "cache.sqlite3"))
        self.rides = ridelog.RideLog(os.path.join(DATA, "rides.sqlite3"))
        self.refresh_lock = threading.Lock()
        self.last_refresh_try = 0.0
        self.refresh_errors = []
        self.last_ping = None
        self.started = time.time()

    def client(self):
        return nws.Client(self.cache, user_agent(self.settings))


STATE = None


def _hm(v, name):
    try:
        hh, mm = (int(x) for x in str(v).split(":")[:2])
    except Exception:
        raise ValueError("%s must look like 06:30" % name)
    if (hh, mm) == (24, 0):
        return hh, mm
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError("%s must look like 06:30" % name)
    return hh, mm


def _clean_settings(incoming, current):
    s = dict(current)
    try:
        if "lat" in incoming:
            lat = float(incoming["lat"])
            if not -90 <= lat <= 90:
                raise ValueError("latitude out of range")
            s["lat"] = round(lat, 4)
        if "lon" in incoming:
            lon = float(incoming["lon"])
            if not -180 <= lon <= 180:
                raise ValueError("longitude out of range")
            s["lon"] = round(lon, 4)
        if "ride_minutes" in incoming:
            s["ride_minutes"] = max(15, min(480, int(incoming["ride_minutes"])))
        if "min_score" in incoming:
            s["min_score"] = max(1, min(100, int(incoming["min_score"])))
        if "table_interval" in incoming:
            s["table_interval"] = 15 if int(incoming["table_interval"]) == 15 else 60
        if incoming.get("reset_limits"):
            s["limits"] = dict(DEFAULT_SETTINGS["limits"])
        elif "limits" in incoming:
            merged = dict(current.get("limits") or DEFAULT_SETTINGS["limits"])
            merged.update(incoming["limits"] or {})
            s["limits"] = scoring.clean_limits(merged)
    except (TypeError, ValueError) as e:
        raise ValueError(str(e))
    if "wake_time" in incoming or "sleep_time" in incoming:
        wake = _hm(incoming.get("wake_time", s.get("wake_time")), "Wake time")
        sleep = _hm(incoming.get("sleep_time", s.get("sleep_time")), "Sleep time")
        if sleep == (0, 0):
            sleep = (24, 0)  # midnight = end of the day
        if not wake < sleep:
            raise ValueError("Sleep time must be later than wake time (same day; midnight is fine)")
        s["wake_time"] = "%02d:%02d" % wake
        s["sleep_time"] = "%02d:%02d" % sleep
    work_keys = ("work_start", "work_end", "lunch_on", "lunch_start", "lunch_end", "work_days", "work_penalty")
    if any(k in incoming for k in work_keys):
        ws = _hm(incoming.get("work_start", s.get("work_start")), "Work start")
        we = _hm(incoming.get("work_end", s.get("work_end")), "Work end")
        if we == (0, 0):
            we = (24, 0)
        if not ws < we:
            raise ValueError("Work must end after it starts (same day)")
        lunch_on = bool(incoming.get("lunch_on", s.get("lunch_on", True)))
        ls = _hm(incoming.get("lunch_start", s.get("lunch_start")), "Lunch start")
        le = _hm(incoming.get("lunch_end", s.get("lunch_end")), "Lunch end")
        if lunch_on and not (ws <= ls < le <= we):
            raise ValueError("Lunch break must fall inside work hours and end after it starts")
        days = incoming.get("work_days", s.get("work_days"))
        try:
            days = sorted(set(int(x) for x in days if 0 <= int(x) <= 6))
        except (TypeError, ValueError):
            raise ValueError("Work days are invalid")
        if not days:
            raise ValueError("Pick at least one work day")
        try:
            pen = int(round(float(incoming.get("work_penalty", s.get("work_penalty", 50)))))
        except (TypeError, ValueError):
            raise ValueError("Work-hours penalty must be a number")
        if not 0 <= pen <= 100:
            raise ValueError("Work-hours penalty must be between 0 and 100%")
        s.update({"work_start": "%02d:%02d" % ws, "work_end": "%02d:%02d" % we,
                  "lunch_on": lunch_on, "lunch_start": "%02d:%02d" % ls, "lunch_end": "%02d:%02d" % le,
                  "work_days": days, "work_penalty": pen})
    if "advisory_penalty" in incoming:
        try:
            ap = int(round(float(incoming["advisory_penalty"])))
        except (TypeError, ValueError):
            raise ValueError("Advisory score cut must be a number")
        if not 0 <= ap <= 100:
            raise ValueError("Advisory score cut must be between 0 and 100%")
        s["advisory_penalty"] = ap
    if "routes" in incoming:
        routes, names = [], set()
        for r in incoming["routes"] or []:
            name = str(r.get("name") or "").strip()[:40]
            if not name:
                raise ValueError("Every route needs a name")
            if name.lower() in names:
                raise ValueError("Route names must be different (%s)" % name)
            names.add(name.lower())
            try:
                heading = float(r.get("heading"))
            except (TypeError, ValueError):
                raise ValueError("Route %s: direction must be a number of degrees" % name)
            if not 0 <= heading < 360:
                raise ValueError("Route %s: direction must be 0 to 359 degrees" % name)
            kind = "loop" if r.get("kind") == "loop" else "out_back"
            pace = r.get("pace") if r.get("pace") in clothing.PACES else ""
            routes.append({"name": name, "heading": round(heading), "kind": kind, "pace": pace})
        if len(routes) > 12:
            raise ValueError("Up to 12 routes")
        s["routes"] = routes
        if s.get("route") and s["route"] not in [r["name"] for r in routes]:
            s["route"] = ""
    if "route" in incoming:
        name = str(incoming["route"] or "")
        if name and name not in [r["name"] for r in s.get("routes") or []]:
            raise ValueError("Unknown route %s" % name)
        s["route"] = name
    if "temp_feel" in incoming:
        if incoming["temp_feel"] not in clothing.FEEL:
            raise ValueError("Pick runs cold, normal or warm")
        s["temp_feel"] = incoming["temp_feel"]
    if "default_pace" in incoming:
        if incoming["default_pace"] not in clothing.PACES:
            raise ValueError("Pick an easy, steady or hard pace")
        s["default_pace"] = incoming["default_pace"]
    if "theme" in incoming:
        if incoming["theme"] not in THEMES:
            raise ValueError("Pick light, dark or match Windows")
        s["theme"] = incoming["theme"]
    if "tint" in incoming:
        if incoming["tint"] not in TINTS:
            raise ValueError("Unknown tint %s" % incoming["tint"])
        s["tint"] = incoming["tint"]
    if incoming.get("reset_wardrobe"):
        s["wardrobe"] = None
    elif "wardrobe" in incoming:
        s["wardrobe"] = clothing.clean_wardrobe(incoming["wardrobe"])
    if incoming.get("reset_clothing_learning"):
        s["clothing_reset"] = time.time()
    if "temp_basis" in incoming:
        s["temp_basis"] = "actual" if incoming["temp_basis"] == "actual" else "feels"
    for k in ("allow_nautical", "allow_night", "waking_only", "work_enabled"):
        if k in incoming:
            s[k] = bool(incoming[k])
    for k in ("label", "station", "contact"):
        if k in incoming:
            s[k] = str(incoming[k] or "").strip()[:120]
    return s


class Handler(BaseHTTPRequestHandler):
    server_version = "GooseBiking/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}

    def _data(self, force):
        with STATE.lock:
            settings = dict(STATE.settings)
            client = STATE.client()
        settings.update(clothing_context(settings))
        client.prefer_cache = not force
        try:
            data = engine.build(settings, client, force=force)
        except Exception as e:
            log.error("build failed: %s\n%s", e, traceback.format_exc())
            return 502, {"error": str(e), "errors": client.errors[:6]}
        data["version"] = VERSION
        if data.get("refreshing"):
            start_background_refresh()
            if STATE.refresh_errors and not STATE.refresh_lock.locked():
                # the last background attempt failed: say so instead of spinning
                data["refreshing"] = []
                data["stale"] = sorted(set(data.get("stale") or []) | set(client.due))
                data["errors"] = (data.get("errors") or []) + STATE.refresh_errors[:4]
        return 200, data

    def _local_ok(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in LOCAL_HOSTS

    def do_GET(self):
        if not self._local_ok():
            return self._send(403, {"error": "forbidden"})
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "r", encoding="utf-8") as f:
                page = f.read().replace("__APP_VERSION__", VERSION)
            return self._send(200, page, "text/html; charset=utf-8")
        if path == "/api/ping":
            STATE.last_ping = time.time()
            return self._send(200, {"app": APP_ID, "version": VERSION})
        if path == "/api/settings":
            s = dict(STATE.settings)
            s["wardrobe"] = s.get("wardrobe") or clothing.starter_wardrobe()
            s["wardrobe_is_starter"] = not STATE.settings.get("wardrobe")
            s["starter_wardrobe"] = clothing.starter_wardrobe()
            s["clothing_learning"] = clothing_context(s)["_clothing_learning"]
            return self._send(200, s)
        if path == "/api/data":
            return self._send(*self._data(force=False))
        if path == "/api/rides":
            return self._send(200, rides_payload())
        if path == "/api/afd":
            return self._send(*afd_payload())
        if path == "/api/accuracy":
            return self._send(*accuracy_payload())
        if path == "/api/export":
            return self._send(200, export_payload())
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._local_ok() or not self.headers.get(WRITE_HEADER):
            return self._send(403, {"error": "forbidden"})
        path = self.path.split("?")[0]
        if path == "/api/refresh":
            return self._send(*self._data(force=True))
        if path == "/api/settings":
            try:
                with STATE.lock:
                    new = _clean_settings(self._json_body(), STATE.settings)
                    STATE.settings = new
                    save_settings(new)
                return self._send(200, new)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
        if path == "/api/rides":
            try:
                return self._send(200, add_ride(self._json_body()))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
        if path == "/api/import":
            try:
                return self._send(200, import_backup(self._json_body()))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
        if path == "/api/rides/delete":
            STATE.rides.delete(self._json_body().get("id"))
            return self._send(200, rides_payload())
        if path == "/api/open":
            url = str(self._json_body().get("url") or "")
            if not url.startswith("https://calendar.google.com/"):
                return self._send(400, {"error": "only Google Calendar links can be opened"})
            webbrowser.open(url)
            return self._send(200, {"ok": True})
        if path == "/api/quit":
            self._send(200, {"ok": True})
            threading.Thread(target=_shutdown, daemon=True).start()
            return None
        return self._send(404, {"error": "not found"})


def start_background_refresh():
    """Fetch expired forecast data without making the page wait. One at a time,
    and at most once a minute so a dead connection isn't hammered."""
    if time.time() - STATE.last_refresh_try < 60:
        return
    if not STATE.refresh_lock.acquire(blocking=False):
        return
    STATE.last_refresh_try = time.time()

    def run():
        try:
            with STATE.lock:
                settings = dict(STATE.settings)
                client = STATE.client()
            engine.build(settings, client)
            STATE.refresh_errors = list(client.errors)
            if client.errors:
                log.warning("background refresh: %s", "; ".join(client.errors[:3]))
        except Exception as e:
            STATE.refresh_errors = [str(e)]
            log.error("background refresh failed: %s", e)
        finally:
            STATE.refresh_lock.release()

    threading.Thread(target=run, daemon=True).start()


def _place(client, settings):
    """Time zone, station id and expanded forecast hours from the cache (network only if missing)."""
    lat, lon = float(settings["lat"]), float(settings["lon"])
    client.prefer_cache = True
    pts, _ = client.points(lat, lon)
    p = pts["properties"]
    zone = Zone(p.get("timeZone"))
    station = None
    try:
        st, _ = client.fetch("stations", p["observationStations"])
        station = nws.pick_station(st, settings.get("station"))
    except Exception:
        pass
    hours = {}
    try:
        grid, _ = client.fetch("grid", p["forecastGridData"])
        hours = nws.expand_grid(grid["properties"])
    except Exception:
        pass
    return zone, station, hours


def add_ride(body):
    with STATE.lock:
        settings = dict(STATE.settings)
        client = STATE.client()
    zone, station, hours = _place(client, settings)
    try:
        y, mo, d = (int(x) for x in str(body.get("date")).split("-"))
        hh, mm = _hm(body.get("start"), "Start time")
        start = zone.to_utc(datetime(y, mo, d, hh % 24, mm))
    except ValueError as e:
        raise ValueError(str(e) if "Start" in str(e) else "Pick the ride's date")
    try:
        minutes = int(body.get("minutes"))
        rating = int(body.get("rating"))
    except (TypeError, ValueError):
        raise ValueError("Ride length and rating are required")
    if not 5 <= minutes <= 720:
        raise ValueError("Ride length must be 5 to 720 minutes")
    if not 1 <= rating <= 5:
        raise ValueError("Pick a rating from 1 to 5")
    now = datetime.now(timezone.utc)
    if start > now:
        raise ValueError("That start time is in the future; log rides after you've done them")
    end = start + timedelta(minutes=minutes)
    cond = None
    if station and now - start < timedelta(days=7):
        try:
            cond = ridelog.observed_conditions(client, station, start, min(end, now))
        except Exception as e:
            log.info("observations for ride unavailable: %s", e)
    if cond is None:
        cond = ridelog.forecast_conditions(hours, start, end)
    route = str(body.get("route") or "")[:40]
    note = str(body.get("note") or "").strip()[:300]
    cloth = body.get("clothing") if body.get("clothing") in ("cold", "right", "warm") else None
    STATE.rides.add(start, minutes, route, rating, note, cond, cloth)
    return rides_payload()


def clothing_context(settings):
    """The wardrobe and the ride log's learned adjustment, for the engine."""
    fb = ridelog.clothing_feedback(STATE.rides.all(), since=float(settings.get("clothing_reset") or 0))
    off, counts = clothing.learned_offset(fb)
    return {"_wardrobe": settings.get("wardrobe") or clothing.starter_wardrobe(),
            "_clothing_offset": off, "_clothing_learning": dict(counts, offset=off)}


def afd_payload():
    """The forecast office's written discussion, loaded only when asked for."""
    with STATE.lock:
        settings = dict(STATE.settings)
        client = STATE.client()
    try:
        client.prefer_cache = True
        pts, _ = client.points(float(settings["lat"]), float(settings["lon"]))
        p = pts["properties"]
        office = p.get("cwa") or p.get("gridId")
        zone = Zone(p.get("timeZone"))
        client.prefer_cache = False
        prod, _ = client.afd(office)
        issued = nws.parse_iso(prod.get("issuanceTime"))
        return 200, {
            "office": office,
            "issued": forecastcheck._when(zone.local(issued)) if issued else None,
            "sections": forecastcheck.parse_afd(prod.get("productText") or ""),
            "text": prod.get("productText") or "",
            "stale": bool(client.stale),
        }
    except Exception as e:
        log.info("forecast discussion unavailable: %s", e)
        return 502, {"error": "The forecast discussion couldn't be loaded (%s)." % e}


def accuracy_payload():
    """Recent forecasts vs what the station measured, loaded only when asked for."""
    with STATE.lock:
        settings = dict(STATE.settings)
        client = STATE.client()
    try:
        client.prefer_cache = True
        pts, _ = client.points(float(settings["lat"]), float(settings["lon"]))
        p = pts["properties"]
        st, _ = client.fetch("stations", p["observationStations"])
        station = nws.pick_station(st, settings.get("station"))
        client.prefer_cache = False
        obs, _ = client.station_recent(station)
        url = p["forecastGridData"]
        snaps = []
        for fetched, upd in STATE.cache.snapshots(url):
            body = STATE.cache.snapshot_body(url, upd)
            if body:
                snaps.append((fetched, nws.expand_grid(body["properties"])))
        a = forecastcheck.accuracy(obs, snaps)
        return 200, {"station": station, "result": a,
                     "sentences": forecastcheck.accuracy_sentences(a, station),
                     "history_hours": round((time.time() - snaps[0][0]) / 3600) if snaps else 0}
    except Exception as e:
        log.info("accuracy check unavailable: %s", e)
        return 502, {"error": "The forecast check couldn't be run (%s)." % e}


BACKUP_KIND = "goosebiking-backup"


def export_payload():
    """Settings and the whole ride log as one JSON document, to move to another device."""
    with STATE.lock:
        settings = dict(STATE.settings)
    rides = [{"start_utc": r["start_utc"].isoformat(), "minutes": r["minutes"], "route": r["route"],
              "rating": r["rating"], "note": r["note"], "conditions": r["conditions"],
              "clothing": r["clothing"], "created": r["created"]} for r in STATE.rides.all()]
    return {"kind": BACKUP_KIND, "version": VERSION,
            "exported": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "settings": settings, "rides": rides}


def import_backup(body):
    """Replace settings with the backup's and add its rides that aren't logged here yet."""
    if not isinstance(body, dict) or body.get("kind") != BACKUP_KIND:
        raise ValueError("That file isn't a GooseBiking backup")
    incoming = body.get("settings") or {}
    if not isinstance(incoming, dict):
        raise ValueError("The backup's settings are damaged")
    rides = body.get("rides") or []
    if not isinstance(rides, list):
        raise ValueError("The backup's ride log is damaged")
    incoming = dict(incoming)
    if incoming.get("wardrobe") is None:      # the backup used the starter wardrobe
        incoming.pop("wardrobe", None)
        incoming["reset_wardrobe"] = True
    with STATE.lock:
        new = _clean_settings(incoming, DEFAULT_SETTINGS)
        try:
            new["clothing_reset"] = float(incoming.get("clothing_reset") or 0)
        except (TypeError, ValueError):
            new["clothing_reset"] = 0
    added = skipped = 0
    for r in rides:
        try:
            minutes, rating = int(r["minutes"]), int(r["rating"])
            if not (5 <= minutes <= 720 and 1 <= rating <= 5):
                raise ValueError
            ok = STATE.rides.import_ride(str(r["start_utc"]), minutes, str(r.get("route") or "")[:40], rating,
                                         str(r.get("note") or "")[:300], r.get("conditions"), r.get("clothing"),
                                         float(r.get("created") or 0))
        except (KeyError, TypeError, ValueError):
            skipped += 1
            continue
        added += 1 if ok else 0
        skipped += 0 if ok else 1
    with STATE.lock:
        STATE.settings = new
        save_settings(new)
    return {"ok": True, "rides_added": added, "rides_skipped": skipped, "settings": new}


def rides_payload():
    rides = STATE.rides.all()
    try:
        tzname = None
        with STATE.lock:
            settings = dict(STATE.settings)
        pts, _ = STATE.cache.get("%s/points/%.4f,%.4f" % (nws.BASE, float(settings["lat"]), float(settings["lon"])))
        tzname = (pts or {}).get("properties", {}).get("timeZone")
    except Exception:
        pass
    zone = Zone(tzname)
    out = []
    for r in rides:
        loc = zone.local(r["start_utc"])
        h = loc.hour % 12 or 12
        out.append({"id": r["id"], "date": loc.strftime("%a %b ") + str(loc.day),
                    "start": "%d:%02d %s" % (h, loc.minute, "AM" if loc.hour < 12 else "PM"),
                    "minutes": r["minutes"], "route": r["route"], "rating": r["rating"],
                    "note": r["note"], "conditions": r["conditions"], "clothing": r["clothing"]})
    return {"rides": out, "summary": ridelog.summary(rides)}


HTTPD = None


def _shutdown():
    time.sleep(0.3)
    if HTTPD:
        HTTPD.shutdown()


def find_browser():
    """Edge or Chrome on Windows, for a chromeless --app window."""
    candidates = []
    for env in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        root = os.environ.get(env)
        if not root:
            continue
        candidates.append(os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"))
        candidates.append(os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


# The app window runs as its own Edge/Chrome instance (separate profile folder), so
# the server can watch that process and stop exactly when the window closes.
# Background throttling is switched off for this instance only: earlier versions
# relied on the page pinging every 15 s, and Edge pauses minimised pages, which made
# the server think the window had closed and shut down underneath an open window.
BROWSER_FLAGS = [
    "--no-first-run", "--no-default-browser-check",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--window-size=1280,900",
]


def open_window(url):
    """Open the app window. Returns the browser process to watch, or None."""
    exe = find_browser()
    if exe:
        profile = os.path.join(DATA, "browser-profile")
        try:
            os.makedirs(profile, exist_ok=True)
            return subprocess.Popen([exe, "--app=" + url, "--user-data-dir=" + profile] + BROWSER_FLAGS,
                                    close_fds=True)
        except Exception:
            log.exception("could not start %s", exe)
    webbrowser.open(url)
    return None


class Server(ThreadingHTTPServer):
    """HTTP server that owns its port exclusively.

    Python's HTTPServer sets SO_REUSEADDR, which on Windows lets a second
    process bind a port that is already in use; requests then reach either
    process at random. That is how an old copy kept answering a new window.
    """
    # Windows: SO_REUSEADDR permits a duplicate bind, so turn it off and claim the
    # port exclusively. Elsewhere SO_REUSEADDR never allows two listeners and is
    # needed to rebind straight after the old process exits (TIME_WAIT).
    allow_reuse_address = os.name != "nt"
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows only
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def ping(port):
    """Return the /api/ping answer from whatever listens on the port, or None."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/ping" % port, timeout=1.5) as r:
            return json.loads(r.read().decode())
    except Exception:
        return None


def existing_instance(port):
    info = ping(port)
    return bool(info and info.get("app") == APP_ID and info.get("version") == VERSION)


def stop_old_instance(port):
    """Ask older BikeWindow/GooseBiking copies on the port to quit; wait for them to go.

    On Windows several old copies can share the port, so repeat until none answer.
    """
    for _ in range(5):
        info = ping(port)
        if not info or info.get("app") not in OLD_APP_IDS:
            return
        if info.get("app") == APP_ID and info.get("version") == VERSION:
            return
        log.info("asking %s %s on port %d to quit", info.get("app"), info.get("version"), port)
        try:
            req = urllib.request.Request("http://127.0.0.1:%d/api/quit" % port, data=b"{}", method="POST",
                                         headers={WRITE_HEADER: "1"})
            urllib.request.urlopen(req, timeout=3).read()
        except Exception:
            pass
        for _ in range(12):  # up to 3 s for this copy to stop
            time.sleep(0.25)
            nxt = ping(port)
            if nxt is None or nxt != info:
                break
        time.sleep(0.5)  # let the socket close
    log.warning("an old copy did not stop; another port may be used")


HANDOFF_SECONDS = 15        # a browser process that ends this fast handed off to an existing window
IDLE_LIMIT = 2 * 3600       # backstop: no page contact for 2 hours of awake time
FIRST_CONTACT = 180         # no page at all within 3 minutes of starting


class Watch:
    """Decides when the server should stop. Pure logic, so it can be tested.

    Primary signal: the app window's browser process has exited.
    Backstop: no ping from any page for IDLE_LIMIT seconds of time the PC was
    awake (a sleep or hibernate doesn't count against it).
    """

    def __init__(self, proc, started):
        self.proc = proc
        self.started = started
        self.last_tick = started
        self.last_ping = None

    def check(self, now, last_ping):
        if self.last_ping is None or (last_ping or 0) > (self.last_ping or 0):
            self.last_ping = last_ping
        if now - self.last_tick > 60:
            # the PC was asleep: give the window a fresh grace period after waking
            if self.last_ping is not None:
                self.last_ping = now
            self.started = max(self.started, now - 1)
        self.last_tick = now
        if self.proc is not None and self.proc.poll() is not None:
            if now - self.started < HANDOFF_SECONDS:
                self.proc = None   # the window opened in an existing instance; fall back to pings
                return None
            return "window closed"
        if self.last_ping is None:
            if now - self.started > FIRST_CONTACT and self.proc is None:
                return "no window connected within 3 minutes"
            return None
        if now - self.last_ping > IDLE_LIMIT:
            return "no contact from the window for 2 hours"
        return None


def watchdog(proc):
    w = Watch(proc, time.time())
    while True:
        time.sleep(5)
        reason = w.check(time.time(), STATE.last_ping)
        if reason:
            log.info("%s; exiting", reason)
            break
    _shutdown()


def main():
    global STATE, HTTPD
    no_browser = "--no-browser" in sys.argv
    keep = "--keep-running" in sys.argv

    if existing_instance(PORT):
        log.info("already running; opening another window")
        if not no_browser:
            open_window("http://127.0.0.1:%d/" % PORT)
        return
    stop_old_instance(PORT)

    STATE = State()
    HTTPD = None
    for attempt in range(8):  # the old process may need a moment to release the port
        try:
            HTTPD = Server(("127.0.0.1", PORT), Handler)
            break
        except OSError:
            time.sleep(0.5)
    if HTTPD is None:
        log.warning("port %d busy; using a random port", PORT)
        HTTPD = Server(("127.0.0.1", 0), Handler)
    url = "http://127.0.0.1:%d/" % HTTPD.server_address[1]
    log.info("GooseBiking %s serving at %s", VERSION, url)
    if sys.stdout is not None:  # pythonw has no console
        print("GooseBiking running at " + url)

    proc = None
    if not no_browser:
        proc = open_window(url)
        log.info("app window: %s", "watching its browser process" if proc else "opened in the default browser")
    if not keep:
        threading.Thread(target=watchdog, args=(proc,), daemon=True).start()
    try:
        HTTPD.serve_forever()
    finally:
        HTTPD.server_close()
        log.info("stopped")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.error("fatal: %s", traceback.format_exc())
        raise
