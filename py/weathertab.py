"""Data for the Weather tab: the full weather.gov forecast span, by hour and by day.

Not ride-specific: no scores. Weather and sun/moon stop together where the
weather.gov forecast ends (about 7 days out).
"""
from datetime import datetime, timedelta, timezone

import moon
import nws
import sun
from tzutil import parse_iso

UTC = timezone.utc
MM_PER_IN = 25.4


def _r(v, n=0):
    if v is None:
        return None
    return round(v, n) if n else int(round(v))


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _clock(dt_local):
    h = dt_local.hour % 12 or 12
    return "%d:%02d %s" % (h, dt_local.minute, "AM" if dt_local.hour < 12 else "PM")


def _hour_label(dt_local):
    h = dt_local.hour % 12 or 12
    return "%d %s" % (h, "AM" if dt_local.hour < 12 else "PM")


def _daily_extreme(gp, key, zone, by_end):
    """maxTemperature / minTemperature series -> {local date: deg F}.

    NWS highs cover the daytime (about 7 AM-7 PM). Lows cover the night; a low is
    filed under the evening it starts, so each day pairs with that night's low.
    """
    el = gp.get(key) or {}
    out = {}
    for v in el.get("values", []):
        try:
            start, n = nws.parse_interval(v["validTime"])
        except Exception:
            continue
        val = nws.convert(v.get("value"), el.get("uom"))
        if val is None:
            continue
        anchor = start + timedelta(hours=n) if by_end else start
        out[zone.local(anchor - (timedelta(hours=1) if by_end else timedelta(0))).date()] = val
    return out


def build_week(hours, gp, periods, zone, lat, lon, now):
    if not hours:
        return None
    first_hour = now.replace(minute=0, second=0, microsecond=0)
    last_hour = max(k for k, v in hours.items() if v.get("temp_f") is not None)
    end = last_hour + timedelta(hours=1)

    hourly = []
    t = first_hour
    while t < end:
        h = hours.get(t)
        if h and h.get("temp_f") is not None:
            loc = zone.local(t)
            qpf = h.get("qpf_mm")
            hourly.append({
                "t": _ms(t),
                "label": loc.strftime("%a ") + _hour_label(loc),
                "temp": _r(h.get("temp_f")), "feels": _r(h.get("feels_f")), "dew": _r(h.get("dew_f")),
                "rh": _r(h.get("rh")), "sky": _r(h.get("sky")), "pop": _r(h.get("pop")),
                "qpf_in": None if qpf is None else round(qpf / MM_PER_IN, 3),
                "wind": _r(h.get("wind_mph")), "gust": _r(h.get("gust_mph")),
                "dir": None if h.get("wind_dir") is None else _r(h["wind_dir"]),
                "wx": nws.weather_text(h.get("weather")),
            })
        t += timedelta(hours=1)

    highs = _daily_extreme(gp, "maxTemperature", zone, by_end=False)
    lows = _daily_extreme(gp, "minTemperature", zone, by_end=False)

    text = {}
    for per in periods or []:
        try:
            d = zone.local(parse_iso(per["startTime"])).date()
        except Exception:
            continue
        text.setdefault(d, {}).setdefault("day" if per.get("isDaytime") else "night", {
            "name": per.get("name"), "short": per.get("shortForecast"),
            "detail": per.get("detailedForecast")})

    days = []
    d = zone.local(first_hour).date()
    last_date = zone.local(last_hour).date()
    prev_len = None
    # day length of the day before the first one, for the change column
    y = d - timedelta(days=1)
    ye = sun.sun_events(y, lat, lon, zone)
    if ye.get("sunrise") and ye.get("sunset"):
        prev_len = (ye["sunset"] - ye["sunrise"]).total_seconds()

    while d <= last_date:
        d0 = zone.to_utc(datetime(d.year, d.month, d.day))
        d1 = zone.to_utc(datetime(d.year, d.month, d.day) + timedelta(days=1))
        in_day = [hours[k] for k in sorted(hours) if d0 <= k < d1 and hours[k].get("temp_f") is not None]
        future = [hours[k] for k in sorted(hours) if max(d0, first_hour) <= k < d1 and hours[k].get("temp_f") is not None]
        temps = [h["temp_f"] for h in in_day]

        ev = sun.sun_events(d, lat, lon, zone)
        sun_out = {}
        for key, label in sun.EVENT_ORDER:
            e = ev.get(key)
            sun_out[key] = None if e is None else {"label": label, "time": _clock(zone.local(e)), "t": _ms(e)}
        daylen = change = None
        if ev.get("sunrise") and ev.get("sunset"):
            secs = (ev["sunset"] - ev["sunrise"]).total_seconds()
            daylen = "%dh %02dm" % (secs // 3600, (secs % 3600) // 60)
            if prev_len is not None:
                delta = (secs - prev_len) / 60.0
                change = "%+.1f min" % delta
            prev_len = secs

        mp = moon.day_phase(d0, d1)
        moon_out = {"name": mp["name"], "illum": mp["illum"], "waxing": mp["waxing"], "elong": mp["elong"],
                    "event_time": _clock(zone.local(mp["event_utc"])) if mp["event_utc"] else None}

        def col(key):
            return [h[key] for h in future if h.get(key) is not None]

        winds, gusts, rhs, skys, pops = col("wind_mph"), col("gust_mph"), col("rh"), col("sky"), col("pop")
        qpf_total = sum((h.get("qpf_mm") or 0.0) for h in future)
        peak = max(future, key=lambda h: h.get("wind_mph") or 0) if future else None
        covered_until = None
        if d1 > end:
            covered_until = _clock(zone.local(end))
        tx = text.get(d, {})
        days.append({
            "date": d.isoformat(),
            "label": "Today" if not days else ("Tomorrow" if len(days) == 1 else d.strftime("%A")),
            "short": d.strftime("%a %b ") + str(d.day),
            "start": _ms(d0), "end": _ms(d1),
            "hi": _r(highs.get(d)) if highs.get(d) is not None else (_r(max(temps)) if temps and d0 >= first_hour else None),
            "lo": _r(lows.get(d)) if lows.get(d) is not None else None,
            "conditions": (tx.get("day") or tx.get("night") or {}).get("short"),
            "pop": _r(max(pops)) if pops else None,
            "rain_in": round(qpf_total / MM_PER_IN, 2) if future else None,
            "wind": _r(max(winds)) if winds else None,
            "gust": _r(max(gusts)) if gusts else None,
            "wind_dir": None if not peak or peak.get("wind_dir") is None else _r(peak["wind_dir"]),
            "rh_lo": _r(min(rhs)) if rhs else None, "rh_hi": _r(max(rhs)) if rhs else None,
            "dew_hi": _r(max(col("dew_f"))) if col("dew_f") else None,
            "sky": _r(sum(skys) / len(skys)) if skys else None,
            "text": tx,
            "sun": sun_out, "daylength": daylen, "daylength_change": change,
            "moon": moon_out,
            "forecast_until": covered_until,
        })
        d += timedelta(days=1)

    return {
        "start": hourly[0]["t"] if hourly else _ms(first_hour),
        "end": _ms(end),
        "end_label": zone.local(end).strftime("%A, %b ") + str(zone.local(end).day) + " at " + _clock(zone.local(end)),
        "now": _ms(now),
        "hourly": hourly,
        "days": days,
    }
