"""National Weather Service API client (api.weather.gov) with a SQLite cache.

- Sends the User-Agent header NWS requires on every request.
- Caches every response; serves the cached copy when NWS is unreachable.
- Expands gridpoint time series (ISO-8601 intervals) into hourly values.
"""
import json
import re
import sqlite3
import threading
import time
import urllib.error
import zlib
import urllib.request
from datetime import datetime, timedelta, timezone

from tzutil import parse_iso

UTC = timezone.utc
BASE = "https://api.weather.gov"

TTL = {
    "points": 7 * 86400,
    "stations": 7 * 86400,
    "grid": 3600,
    "forecast": 3600,
    "alerts": 600,
    "obs": 1200,
    "afd_list": 3 * 3600,
    "afd": 7 * 86400,      # a product never changes once issued
    "obs_range": 3600,
}

SNAPSHOT_HOURS = 72  # how long old forecast grids are kept for stability and accuracy checks


class NWSError(Exception):
    pass


class Cache:
    def __init__(self, path):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS cache (url TEXT PRIMARY KEY, fetched REAL, body TEXT)")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS snapshots (url TEXT, fetched REAL, update_time TEXT, body BLOB, "
            "PRIMARY KEY (url, update_time))")
        self._db.commit()

    def get(self, url):
        with self._lock:
            row = self._db.execute("SELECT fetched, body FROM cache WHERE url=?", (url,)).fetchone()
        if not row:
            return None, None
        return json.loads(row[1]), row[0]

    def snapshot(self, url, data, when=None):
        """Keep a compressed copy of a forecast grid, once per NWS issue time."""
        upd = (data.get("properties") or {}).get("updateTime") or ""
        when = when or time.time()
        blob = zlib.compress(json.dumps(data, separators=(",", ":")).encode(), 6)
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO snapshots VALUES (?,?,?,?)", (url, when, upd, blob))
            self._db.execute("DELETE FROM snapshots WHERE fetched < ?", (when - SNAPSHOT_HOURS * 3600,))
            self._db.commit()

    def snapshots(self, url):
        """[(fetched, update_time)] oldest first, without loading bodies."""
        with self._lock:
            return self._db.execute("SELECT fetched, update_time FROM snapshots WHERE url=? ORDER BY fetched",
                                    (url,)).fetchall()

    def snapshot_body(self, url, update_time):
        with self._lock:
            row = self._db.execute("SELECT body FROM snapshots WHERE url=? AND update_time=?",
                                   (url, update_time)).fetchone()
        return json.loads(zlib.decompress(row[0])) if row else None

    def put(self, url, data):
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)",
                             (url, time.time(), json.dumps(data)))
            self._db.commit()


class Client:
    def __init__(self, cache, user_agent):
        self.cache = cache
        self.user_agent = user_agent
        self.errors = []      # problems hit during the current refresh
        self.stale = set()    # kinds served from an expired cache entry
        self.offline = False  # set after a connection failure; skip further network calls
        self.prefer_cache = False  # serve any cached copy at once; expired kinds go in .due
        self.due = set()           # kinds that were served from cache but need refreshing

    def _http_get(self, url):
        req = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent,
            "Accept": "application/geo+json",
        })
        last = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                last = e
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(5 if e.code == 429 else 2)
                    continue
                raise NWSError("HTTP %s for %s" % (e.code, url))
            except Exception as e:  # network down, timeout, bad JSON
                last = e
                if attempt < 1:
                    time.sleep(2)
                    continue
                self.offline = True
                break
        raise NWSError("%s for %s" % (last, url))

    def fetch(self, kind, url, force=False):
        data, fetched = self.cache.get(url)
        if data is not None and not force and time.time() - fetched < TTL[kind]:
            return data, fetched
        if data is not None and not force and self.prefer_cache:
            self.due.add(kind)
            return data, fetched
        try:
            if self.offline:
                raise NWSError("offline; skipped %s" % url)
            fresh = self._http_get(url)
            self.cache.put(url, fresh)
            if kind == "grid":
                self.cache.snapshot(url, fresh)
            return fresh, time.time()
        except NWSError as e:
            self.errors.append(str(e))
            if data is not None:
                self.stale.add(kind)
                return data, fetched
            raise

    # ---- endpoints ---------------------------------------------------
    def points(self, lat, lon, force=False):
        return self.fetch("points", "%s/points/%.4f,%.4f" % (BASE, lat, lon), force)

    def alerts(self, lat, lon, force=False):
        return self.fetch("alerts", "%s/alerts/active?point=%.4f,%.4f" % (BASE, lat, lon), force)

    def station_latest(self, station_id, force=False):
        return self.fetch("obs", "%s/stations/%s/observations/latest" % (BASE, station_id), force)

    def station_recent(self, station_id, force=False):
        """The latest ~100 observations (about two days of hourly reports), cached an hour."""
        return self.fetch("obs_range", "%s/stations/%s/observations?limit=100" % (BASE, station_id), force)

    def afd(self, office, force=False):
        """Latest Area Forecast Discussion from the forecast office: (product, list_fetched)."""
        lst, _ = self.fetch("afd_list", "%s/products/types/AFD/locations/%s" % (BASE, office), force)
        items = lst.get("@graph") or lst.get("graph") or []
        if not items:
            raise NWSError("no forecast discussion published for %s" % office)
        newest = max(items, key=lambda x: x.get("issuanceTime") or "")
        pid = newest.get("id") or (newest.get("@id") or "").rsplit("/", 1)[-1]
        return self.fetch("afd", "%s/products/%s" % (BASE, pid))

    def station_range(self, station_id, start_utc, end_utc):
        """Observations between two UTC times (not cached; weather.gov keeps 7 days)."""
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        url = "%s/stations/%s/observations?start=%s&end=%s" % (
            BASE, station_id, start_utc.strftime(fmt), end_utc.strftime(fmt))
        return self._http_get(url)


# ---- units -------------------------------------------------------------
def convert(value, uom):
    """Convert an NWS value to app units: degF, mph, mm, percent, degrees."""
    if value is None:
        return None
    u = (uom or "").split(":")[-1]
    if u == "degC":
        return value * 9.0 / 5.0 + 32.0
    if u == "degF":
        return float(value)
    if u == "km_h-1":
        return value * 0.621371
    if u == "m_s-1":
        return value * 2.236936
    if u in ("kt", "kn"):
        return value * 1.150779
    if u == "m":
        return value * 1000.0  # precipitation reported in metres -> mm
    return float(value) if isinstance(value, (int, float)) else value


_DUR = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


def parse_interval(valid_time):
    """'2026-11-03T18:00:00+00:00/PT3H' -> (start_utc, hours)."""
    start_s, dur_s = valid_time.split("/")
    m = _DUR.match(dur_s)
    if not m:
        raise ValueError("bad duration %r" % dur_s)
    days, hours, minutes = (int(x) if x else 0 for x in m.groups())
    total = days * 24 + hours + (1 if minutes else 0)
    return parse_iso(start_s), max(1, total)


NUMERIC_FIELDS = {
    "temperature": "temp_f",
    "apparentTemperature": "feels_f",
    "dewpoint": "dew_f",
    "relativeHumidity": "rh",
    "windSpeed": "wind_mph",
    "windGust": "gust_mph",
    "windDirection": "wind_dir",
    "probabilityOfPrecipitation": "pop",
    "skyCover": "sky",
    "wetBulbGlobeTemperature": "wbgt_f",
    "probabilityOfThunder": "pthunder",
    "heatRisk": "heatrisk",
}

# amounts per period, spread evenly over its hours (mm per hour)
AMOUNT_FIELDS = {
    "quantitativePrecipitation": "qpf_mm",
    "snowfallAmount": "snow_mm",
    "iceAccumulation": "ice_mm",
}


def expand_grid(grid_props):
    """Grid data properties -> {hour_start_utc: {field: value}}."""
    hours = {}

    def slot(t):
        return hours.setdefault(t, {})

    for src, dst in NUMERIC_FIELDS.items():
        el = grid_props.get(src) or {}
        uom = el.get("uom")
        for v in el.get("values", []):
            try:
                start, n = parse_interval(v["validTime"])
            except Exception:
                continue
            val = convert(v.get("value"), uom)
            for i in range(n):
                slot(start + timedelta(hours=i))[dst] = val

    for src, dst in AMOUNT_FIELDS.items():
        q = grid_props.get(src) or {}
        for v in q.get("values", []):
            try:
                start, n = parse_interval(v["validTime"])
            except Exception:
                continue
            val = convert(v.get("value"), q.get("uom"))
            for i in range(n):
                slot(start + timedelta(hours=i))[dst] = (val or 0.0) / n

    # visibility is a distance in metres: keep it as metres (convert() would treat it as rain)
    vis = grid_props.get("visibility") or {}
    for v in vis.get("values", []):
        try:
            start, n = parse_interval(v["validTime"])
        except Exception:
            continue
        val = v.get("value")
        if val is not None and (vis.get("uom") or "").endswith(":km"):
            val = val * 1000.0
        for i in range(n):
            slot(start + timedelta(hours=i))["vis_m"] = val

    w = grid_props.get("weather") or {}
    for v in w.get("values", []):
        try:
            start, n = parse_interval(v["validTime"])
        except Exception:
            continue
        items = [x for x in (v.get("value") or []) if x and x.get("weather")]
        for i in range(n):
            slot(start + timedelta(hours=i))["weather"] = items

    # weather.gov pads apparentTemperature past the end of the forecast with a -120 placeholder;
    # a feels-like value is only meaningful alongside a real temperature
    for h in hours.values():
        f, t = h.get("feels_f"), h.get("temp_f")
        if f is not None and (t is None or not -80 <= f <= 160):
            h["feels_f"] = None
    return hours


_COVERAGE = {
    "slight_chance": "Slight chance", "chance": "Chance", "likely": "Likely",
    "definite": "", "isolated": "Isolated", "scattered": "Scattered",
    "numerous": "Numerous", "areas": "Areas of", "patchy": "Patchy",
    "widespread": "Widespread", "occasional": "Occasional", "frequent": "Frequent",
}


def weather_text(items):
    parts = []
    for it in items or []:
        cov = _COVERAGE.get(it.get("coverage") or "", (it.get("coverage") or "").replace("_", " ").capitalize())
        wx = (it.get("weather") or "").replace("_", " ")
        inten = it.get("intensity")
        inten = "" if inten in (None, "", "none") else inten.replace("_", " ") + " "
        txt = (cov + " " + inten + wx).strip()
        parts.append(txt[:1].upper() + txt[1:])
    return ", ".join(parts)


def pick_station(stations_fc, override=None):
    """Prefer the user's override, else the nearest ICAO-style (Kxxx) station."""
    if override:
        return override.strip().upper()
    feats = stations_fc.get("features", [])
    ids = [f.get("properties", {}).get("stationIdentifier") for f in feats]
    ids = [i for i in ids if i]
    for i in ids:
        if len(i) == 4 and i[0] in "KP":
            return i
    return ids[0] if ids else None


LERP_FIELDS = ("temp_f", "feels_f", "dew_f", "rh", "wind_mph", "gust_mph", "pop", "sky",
               "wbgt_f", "vis_m", "pthunder")


def interpolate(hours, t):
    """Weather at time t (UTC), interpolated from the hourly grid.

    Continuous values are linear between this hour and the next (wind direction
    along the shorter way round the compass). Rain amount (qpf_mm, per hour) and
    conditions are carried from the hour that contains t. At t on the hour the
    result equals that hour exactly.
    """
    h0_key = t.replace(minute=0, second=0, microsecond=0)
    h0 = hours.get(h0_key)
    if h0 is None:
        return None
    h1 = hours.get(h0_key + timedelta(hours=1)) or {}
    f = (t - h0_key).total_seconds() / 3600.0
    out = dict(h0)
    if f <= 0:
        return out
    for k in LERP_FIELDS:
        a, b = h0.get(k), h1.get(k)
        if a is not None and b is not None:
            out[k] = a + (b - a) * f
    a, b = h0.get("wind_dir"), h1.get("wind_dir")
    if a is not None and b is not None:
        d = ((b - a + 180.0) % 360.0) - 180.0
        out["wind_dir"] = (a + d * f) % 360.0
    return out
