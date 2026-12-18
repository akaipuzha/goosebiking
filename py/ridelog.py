"""Ride log: rides you record, with the weather during each one and your rating.

Stored in data/rides.sqlite3 (separate from the forecast cache, so clearing the
cache never loses rides). Conditions come from the weather station's observed
readings for the ride; if those can't be fetched, from the cached forecast grid.
"""
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import nws
from tzutil import parse_iso

UTC = timezone.utc


class RideLog:
    def __init__(self, path):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute("""CREATE TABLE IF NOT EXISTS rides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            start_utc TEXT NOT NULL, minutes INTEGER NOT NULL,
            route TEXT, rating INTEGER NOT NULL, note TEXT,
            conditions TEXT, created REAL)""")
        cols = [r[1] for r in self._db.execute("PRAGMA table_info(rides)")]
        if "clothing" not in cols:  # added in 2.7: was your clothing too cold, right or too warm?
            self._db.execute("ALTER TABLE rides ADD COLUMN clothing TEXT")
        self._db.commit()

    def add(self, start_utc, minutes, route, rating, note, conditions, clothing=None):
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO rides (start_utc, minutes, route, rating, note, conditions, created, clothing) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (start_utc.isoformat(), minutes, route, rating, note, json.dumps(conditions), time.time(),
                 clothing if clothing in ("cold", "right", "warm") else None))
            self._db.commit()
            return cur.lastrowid

    def import_ride(self, start_iso, minutes, route, rating, note, conditions, clothing, created):
        """Add a ride from a backup unless the same ride (start and length) is already logged.
        Returns True when it was added."""
        with self._lock:
            start = parse_iso(start_iso)
            if start is None:
                raise ValueError("ride without a start time")
            iso = start.isoformat()
            if self._db.execute("SELECT 1 FROM rides WHERE start_utc=? AND minutes=?", (iso, minutes)).fetchone():
                return False
            self._db.execute(
                "INSERT INTO rides (start_utc, minutes, route, rating, note, conditions, created, clothing) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (iso, minutes, route, rating, note, json.dumps(conditions), created or time.time(),
                 clothing if clothing in ("cold", "right", "warm") else None))
            self._db.commit()
            return True

    def delete(self, ride_id):
        with self._lock:
            self._db.execute("DELETE FROM rides WHERE id=?", (int(ride_id),))
            self._db.commit()

    def all(self):
        with self._lock:
            rows = self._db.execute(
                "SELECT id, start_utc, minutes, route, rating, note, conditions, clothing, created FROM rides "
                "ORDER BY start_utc DESC").fetchall()
        out = []
        for r in rows:
            out.append({"id": r[0], "start_utc": parse_iso(r[1]), "minutes": r[2], "route": r[3] or "",
                        "rating": r[4], "note": r[5] or "", "conditions": json.loads(r[6] or "null"),
                        "clothing": r[7], "created": r[8] or 0})
        return out


def _obs_val(props, key):
    el = props.get(key) or {}
    return nws.convert(el.get("value"), el.get("unitCode"))


def _summarise(points, source):
    """points: list of dicts with temp_f, feels_f, wind_mph, gust_mph, rh, dew_f, rain_mm, text."""
    def vals(k):
        return [p[k] for p in points if p.get(k) is not None]
    if not vals("temp_f"):
        return None
    t, f, w, g, rh, dw = vals("temp_f"), vals("feels_f"), vals("wind_mph"), vals("gust_mph"), vals("rh"), vals("dew_f")
    rain = sum(vals("rain_mm"))
    texts = sorted(set(p["text"] for p in points if p.get("text")))
    return {
        "source": source,
        "temp_f": round(sum(t) / len(t)),
        "feels_f": round(sum(f) / len(f)) if f else round(sum(t) / len(t)),
        "feels_lo": round(min(f or t)), "feels_hi": round(max(f or t)),
        "wind_mph": round(max(w)) if w else None,
        "wind_avg": round(sum(w) / len(w)) if w else None,
        "gust_mph": round(max(g)) if g else None,
        "rh": round(sum(rh) / len(rh)) if rh else None,
        "dew_f": round(max(dw)) if dw else None,
        "rain_mm": round(rain, 1),
        "text": ", ".join(texts[:3]),
    }


def observed_conditions(client, station, start_utc, end_utc):
    """Summarise station observations during the ride (weather.gov keeps 7 days)."""
    fc = client.station_range(station, start_utc - timedelta(minutes=30), end_utc + timedelta(minutes=30))
    pts = []
    for f in fc.get("features", []):
        p = f.get("properties", {})
        ts = parse_iso(p.get("timestamp"))
        if ts is None or not (start_utc - timedelta(minutes=30) <= ts <= end_utc + timedelta(minutes=30)):
            continue
        temp = _obs_val(p, "temperature")
        feels = _obs_val(p, "heatIndex") or _obs_val(p, "windChill") or temp
        pts.append({"temp_f": temp, "feels_f": feels,
                    "wind_mph": _obs_val(p, "windSpeed"), "gust_mph": _obs_val(p, "windGust"),
                    "rh": _obs_val(p, "relativeHumidity"), "dew_f": _obs_val(p, "dewpoint"),
                    "rain_mm": _obs_val(p, "precipitationLastHour") if ts.minute >= 45 else None,
                    "text": p.get("textDescription") or ""})
    return _summarise(pts, "observed at %s" % station)


def forecast_conditions(hours, start_utc, end_utc):
    """Summarise the cached forecast grid during the ride."""
    pts = []
    t = start_utc
    while t < end_utc:
        w = nws.interpolate(hours, t)
        if w:
            pts.append({"temp_f": w.get("temp_f"), "feels_f": w.get("feels_f"),
                        "wind_mph": w.get("wind_mph"), "gust_mph": w.get("gust_mph"),
                        "rh": w.get("rh"), "dew_f": w.get("dew_f"),
                        "rain_mm": (w.get("qpf_mm") or 0) / 4.0,
                        "text": nws.weather_text(w.get("weather"))})
        t += timedelta(minutes=15)
    return _summarise(pts, "forecast")


def clothing_feedback(rides, since=0):
    """Newest-first clothing answers for rides logged after `since` (a reset time)."""
    return [r["clothing"] for r in rides if r.get("clothing") and (r.get("created") or 0) >= since]


def summary(rides):
    """Comfort ranges from your ratings: what conditions your good and poor rides had."""
    def block(group):
        c = [r["conditions"] for r in group if r["conditions"]]
        if not c:
            return None
        def rng(k_lo, k_hi=None):
            lo = [x[k_lo] for x in c if x.get(k_lo) is not None]
            hi = [x[k_hi or k_lo] for x in c if x.get(k_hi or k_lo) is not None]
            return (min(lo), max(hi)) if lo and hi else None
        return {"count": len(group), "with_weather": len(c),
                "feels": rng("feels_lo", "feels_hi"), "wind": rng("wind_mph"),
                "gust": rng("gust_mph"), "dew": rng("dew_f")}
    good = [r for r in rides if r["rating"] >= 4]
    poor = [r for r in rides if r["rating"] <= 2]
    return {"good": block(good), "poor": block(poor), "total": len(rides)}
