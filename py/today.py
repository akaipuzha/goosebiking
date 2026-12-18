"""Day at a glance: high, low, rain and wind over your waking hours, for today
and each forecast day after it.

Hours that have already passed use what the station measured; the rest use the
forecast grid. After your sleep time the default view moves on to tomorrow.
"""
import math
from datetime import datetime, timedelta

import nws
from tzutil import parse_iso

STEP = timedelta(minutes=15)
RAIN_WORDS = ("rain", "drizzle", "shower", "thunder", "snow", "sleet", "freezing")


def _clock(dt_local):
    h = dt_local.hour % 12 or 12
    return "%d:%02d %s" % (h, dt_local.minute, "AM" if dt_local.hour < 12 else "PM")


def _r(v):
    return None if v is None else int(round(v))


def _obs(props, key):
    el = props.get(key) or {}
    return nws.convert(el.get("value"), el.get("unitCode"))


def window(zone, day, wake_hm, sleep_hm):
    """UTC start and end of the waking hours on a local date."""
    base = datetime(day.year, day.month, day.day)
    start = zone.to_utc(base + timedelta(hours=wake_hm[0], minutes=wake_hm[1]))
    end = zone.to_utc(base + timedelta(hours=sleep_hm[0], minutes=sleep_hm[1]))
    if end <= start:  # sleep time at or before wake time: run to midnight
        end = zone.to_utc(base + timedelta(days=1))
    return start, end


def measured_points(observations, start, end):
    """Station reports inside [start, end], oldest first, one per timestamp."""
    seen, pts = set(), []
    for p in observations or []:
        ts = parse_iso(p.get("timestamp"))
        if ts is None or ts in seen or not (start <= ts <= end):
            continue
        temp = _obs(p, "temperature")
        if temp is None:
            continue
        seen.add(ts)
        rain = _obs(p, "precipitationLastHour")
        pts.append({"t": ts, "measured": True, "temp_f": temp,
                    "feels_f": _obs(p, "heatIndex") or _obs(p, "windChill") or temp,
                    "wind_mph": _obs(p, "windSpeed"), "gust_mph": _obs(p, "windGust"),
                    "wind_dir": _obs(p, "windDirection"),
                    # hourly reports (about :52) carry the last hour's rain; skip 5-minute specials
                    "rain_mm": rain if ts.minute >= 45 else None,
                    "text": p.get("textDescription") or ""})
    pts.sort(key=lambda x: x["t"])
    return pts


def forecast_points(hours, start, end):
    pts, t = [], start
    while t <= end:
        w = nws.interpolate(hours, t)
        if w and w.get("temp_f") is not None:
            pts.append({"t": t, "measured": False, "temp_f": w.get("temp_f"),
                        "feels_f": w.get("feels_f") if w.get("feels_f") is not None else w.get("temp_f"),
                        "wind_mph": w.get("wind_mph"), "gust_mph": w.get("gust_mph"),
                        "wind_dir": w.get("wind_dir"), "pop": w.get("pop"),
                        "pthunder": w.get("pthunder"),
                        "qpf_mm": (w.get("qpf_mm") or 0.0) * (STEP.total_seconds() / 3600.0) if t < end else 0.0})
        t += STEP
    return pts


def _extreme(pts, key, fn, zone):
    have = [p for p in pts if p.get(key) is not None]
    if not have:
        return None
    best = fn(have, key=lambda p: p[key])  # earliest wins a tie
    return {"f": _r(best[key]), "time": _clock(zone.local(best["t"])), "measured": best["measured"]}


def _prevailing(pts):
    """Speed-weighted average direction the wind blows from, or None when calm or variable."""
    x = y = w = 0.0
    for p in pts:
        d, s = p.get("wind_dir"), p.get("wind_mph")
        if d is None or not s:
            continue
        x += s * math.cos(math.radians(d))
        y += s * math.sin(math.radians(d))
        w += s
    if w == 0 or math.hypot(x, y) / w < 0.4:  # directions disagree too much to name one
        return None
    return round(math.degrees(math.atan2(y, x))) % 360


def _rain_spans(fpts, zone, level):
    """Runs of forecast hours whose chance of rain is at least `level` percent."""
    hourly = [p for p in fpts if p["t"].minute == 0 and p.get("pop") is not None]
    spans, cur = [], None
    for p in hourly:
        if p["pop"] >= level:
            if cur is None:
                cur = {"t0": p["t"], "t1": p["t"], "peak": p["pop"]}
            cur["t1"], cur["peak"] = p["t"], max(cur["peak"], p["pop"])
        elif cur:
            spans.append(cur)
            cur = None
    if cur:
        spans.append(cur)
    return [{"from": _clock(zone.local(s["t0"])), "to": _clock(zone.local(s["t1"] + timedelta(hours=1))),
             "peak": _r(s["peak"])} for s in spans]


def build(hours, observations, zone, now, wake_hm, sleep_hm, station=None, max_days=8):
    """Summaries for today and each following forecast day, and which one to show first.

    The default is today, or tomorrow once your sleep time has passed (today stays
    available one step back, as a record of how the day went).
    """
    first_day = zone.local(now).date()
    days = []
    for i in range(max_days):
        day = first_day + timedelta(days=i)
        label = "Today" if i == 0 else ("Tomorrow" if i == 1 else day.strftime("%A"))
        s = build_day(hours, observations, zone, now, day, wake_hm, sleep_hm, station, label)
        if s is None:
            if i == 0:
                continue
            break
        days.append(s)
    if not days:
        return None
    default = 0
    if days[0]["done"] and len(days) > 1:
        default = 1
    return {"days": days, "default": default}


def build_day(hours, observations, zone, now, day, wake_hm, sleep_hm, station=None, label="Today"):
    start, end = window(zone, day, wake_hm, sleep_hm)
    measured = measured_points(observations, start, min(now, end)) if now > start else []
    cut = measured[-1]["t"] if measured else start  # forecast picks up after the last report
    first = cut if not measured else cut + (STEP - timedelta(seconds=(cut - start).total_seconds() % STEP.total_seconds()))
    fpts = forecast_points(hours, first, end)
    pts = measured + fpts
    if not pts:
        return None

    fc_rain = [p for p in fpts if p["t"] < end]
    pops = [p for p in fc_rain if p.get("pop") is not None]
    peak = max(pops, key=lambda p: p["pop"]) if pops else None
    thunder = [p["pthunder"] for p in fc_rain if p.get("pthunder") is not None]
    rain_reports = [p["rain_mm"] for p in measured if p.get("rain_mm") is not None]
    wet_text = sorted({p["text"] for p in measured if any(w in p["text"].lower() for w in RAIN_WORDS)})

    winds = [p["wind_mph"] for p in pts if p.get("wind_mph") is not None]
    strongest = max((p for p in pts if p.get("wind_mph") is not None), key=lambda p: p["wind_mph"], default=None)
    gust = _extreme(pts, "gust_mph", max, zone)

    return {
        "label": label, "date": day.isoformat(), "short": day.strftime("%a %b ") + str(day.day),
        "done": now >= end,
        "forecast_until": (_clock(zone.local(fpts[-1]["t"] + STEP))
                           if fpts and fpts[-1]["t"] + STEP < end else None),
        "from": _clock(zone.local(start)), "to": _clock(zone.local(end)),
        "station": station,
        "measured_until": _clock(zone.local(cut)) if measured else None,
        "forecast_from": _clock(zone.local(fpts[0]["t"])) if fpts else None,
        "high": _extreme(pts, "temp_f", max, zone),
        "low": _extreme(pts, "temp_f", min, zone),
        "feels_high": _extreme(pts, "feels_f", max, zone),
        "feels_low": _extreme(pts, "feels_f", min, zone),
        "rain": {
            "peak": _r(peak["pop"]) if peak else None,
            "peak_time": _clock(zone.local(peak["t"])) if peak and peak["pop"] > 0 else None,
            "likely": _rain_spans(fc_rain, zone, 50),
            "possible": _rain_spans(fc_rain, zone, 25),
            "forecast_in": round(sum(p["qpf_mm"] for p in fc_rain) / 25.4, 2) if fc_rain else None,
            "measured_in": round(sum(rain_reports) / 25.4, 2) if measured else None,
            "measured_wet": wet_text,
            "thunder": _r(max(thunder)) if thunder else None,
        },
        "wind": {
            "low": _r(min(winds)) if winds else None,
            "high": _r(strongest["wind_mph"]) if strongest else None,
            "high_time": _clock(zone.local(strongest["t"])) if strongest else None,
            "high_dir": _r(strongest.get("wind_dir")) if strongest else None,
            "high_measured": strongest["measured"] if strongest else None,
            "gust": gust if gust and gust["f"] else None,
            "dir": _prevailing(pts),
        },
    }
