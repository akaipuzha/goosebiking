"""How far to trust the forecast.

- stability: how each day's forecast has moved since an earlier issue
- accuracy: recent forecasts (12-36 h ahead) against what the station observed
- rain_outlook: plain-language rain timing from the hourly grid
- parse_afd: the forecast office's written discussion, split into sections

All pure functions over data the app already has; no network here.
"""
import re
from datetime import datetime, timedelta, timezone

import nws
from tzutil import parse_iso

UTC = timezone.utc
MM_PER_IN = 25.4

# A change has to be at least this big to be worth mentioning
MOVE = {"pop": 15, "hi": 4, "wind": 5, "rain_in": 0.25}


def _clock(dt_local):
    h = dt_local.hour % 12 or 12
    return "%d:%02d %s" % (h, dt_local.minute, "AM" if dt_local.hour < 12 else "PM")


def _when(dt_local):
    return dt_local.strftime("%a ") + _clock(dt_local)


# ------------------------------------------------------------------ stability
def daily_stats(hours, zone, dates):
    """Per local date: max rain chance, high temperature, max sustained wind, total rain (in)."""
    out = {}
    for d in dates:
        d0 = zone.to_utc(datetime(d.year, d.month, d.day))
        d1 = zone.to_utc(datetime(d.year, d.month, d.day) + timedelta(days=1))
        hs = [h for k, h in hours.items() if d0 <= k < d1]
        if len(hs) < 12:  # too little of the day covered to compare fairly
            continue
        col = lambda k: [h[k] for h in hs if h.get(k) is not None]  # noqa: E731
        pops, temps, winds = col("pop"), col("temp_f"), col("wind_mph")
        out[d] = {
            "pop": max(pops) if pops else None,
            "hi": max(temps) if temps else None,
            "wind": max(winds) if winds else None,
            "rain_in": sum(h.get("qpf_mm") or 0 for h in hs) / MM_PER_IN,
        }
    return out


def pick_reference(snapshots, current_update, now_ts, min_age_h=6, fallback_age_h=2):
    """Choose an earlier forecast issue to compare against.

    Prefer the newest one at least 6 hours old (a meaningful gap); otherwise the
    oldest one at least 2 hours old. Never the current issue itself.
    """
    older = [s for s in snapshots if s[1] != current_update]
    good = [s for s in older if now_ts - s[0] >= min_age_h * 3600]
    if good:
        return good[-1]
    ok = [s for s in older if now_ts - s[0] >= fallback_age_h * 3600]
    return ok[0] if ok else None


def stability(cur_hours, ref_hours, zone, dates):
    """{date: [change, ...]} for the days whose forecast moved noticeably."""
    a, b = daily_stats(ref_hours, zone, dates), daily_stats(cur_hours, zone, dates)
    out = {}
    for d in dates:
        if d not in a or d not in b:
            continue
        old, new = a[d], b[d]
        items = []
        if old["pop"] is not None and new["pop"] is not None and abs(new["pop"] - old["pop"]) >= MOVE["pop"]:
            items.append({"what": "rain chance", "text": "rain chance %d%% → %d%%" % (round(old["pop"]), round(new["pop"])),
                          "worse": new["pop"] > old["pop"]})
        if old["rain_in"] is not None and abs(new["rain_in"] - old["rain_in"]) >= MOVE["rain_in"]:
            items.append({"what": "rain amount", "text": "rain %.2f → %.2f in" % (old["rain_in"], new["rain_in"]),
                          "worse": new["rain_in"] > old["rain_in"]})
        if old["hi"] is not None and new["hi"] is not None and abs(new["hi"] - old["hi"]) >= MOVE["hi"]:
            items.append({"what": "high", "text": "high %d°F → %d°F" % (round(old["hi"]), round(new["hi"])),
                          "worse": None})
        if old["wind"] is not None and new["wind"] is not None and abs(new["wind"] - old["wind"]) >= MOVE["wind"]:
            items.append({"what": "wind", "text": "wind %d → %d mph" % (round(old["wind"]), round(new["wind"])),
                          "worse": new["wind"] > old["wind"]})
        out[d] = items
    return out


# ------------------------------------------------------------------ accuracy
def _obs_hourly(obs_fc):
    """Station observations -> {hour_utc: {temp_f, wind_mph, wet}} using the reading nearest each hour."""
    best = {}
    for f in obs_fc.get("features", []):
        p = f.get("properties", {})
        ts = parse_iso(p.get("timestamp"))
        if ts is None:
            continue
        hour = (ts + timedelta(minutes=30)).replace(minute=0, second=0, microsecond=0)
        dist = abs((ts - hour).total_seconds())
        t = p.get("temperature") or {}
        w = p.get("windSpeed") or {}
        rec = {
            "temp_f": nws.convert(t.get("value"), t.get("unitCode")),
            "wind_mph": nws.convert(w.get("value"), w.get("unitCode")),
            "wet": bool(re.search(r"rain|drizzle|shower|thunder|snow|sleet", (p.get("textDescription") or ""), re.I))
                   or ((p.get("precipitationLastHour") or {}).get("value") or 0) > 0,
        }
        if rec["temp_f"] is None:
            continue
        if hour not in best or dist < best[hour][0]:
            best[hour] = (dist, rec)
    return {h: r for h, (_, r) in best.items()}


def accuracy(obs_fc, snapshots, lead_min_h=12, lead_max_h=36):
    """Compare observed hours with what an earlier forecast said for them.

    snapshots: [(fetched_ts, hours_dict)] oldest first. For each observed hour,
    use the newest forecast issued 12-36 hours before it.
    """
    obs = _obs_hourly(obs_fc)
    pairs = []
    for hour, o in sorted(obs.items()):
        cands = [(f, h) for f, h in snapshots
                 if lead_min_h * 3600 <= hour.timestamp() - f <= lead_max_h * 3600 and hour in h]
        if not cands:
            continue
        fc = cands[-1][1][hour]
        if fc.get("temp_f") is None:
            continue
        pairs.append((fc, o))
    if len(pairs) < 6:
        return {"count": len(pairs), "enough": False}
    dt = [fc["temp_f"] - o["temp_f"] for fc, o in pairs]
    dw = [fc["wind_mph"] - o["wind_mph"] for fc, o in pairs
          if fc.get("wind_mph") is not None and o.get("wind_mph") is not None]
    wet = [fc.get("pop") or 0 for fc, o in pairs if o["wet"]]
    dry = [fc.get("pop") or 0 for fc, o in pairs if not o["wet"]]
    mean = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
    return {
        "count": len(pairs), "enough": True,
        "temp_bias": round(mean(dt), 1), "temp_mae": round(mean([abs(x) for x in dt]), 1),
        "wind_bias": round(mean(dw), 1) if dw else None,
        "wet_hours": len(wet), "pop_when_wet": round(mean(wet)) if wet else None,
        "pop_when_dry": round(mean(dry)) if dry else None,
    }


def accuracy_sentences(a, station):
    if not a.get("enough"):
        return ["Not enough history yet: this needs forecasts the app saved 12–36 hours before "
                "each observation. Keep the app in use for a day or two and check back."]
    out = []
    b = a["temp_bias"]
    if abs(b) < 1:
        out.append("Temperature: on target on average (typical miss %.1f°F)." % a["temp_mae"])
    else:
        out.append("Temperature: forecasts ran %.1f°F %s than %s measured (typical miss %.1f°F)."
                   % (abs(b), "warmer" if b > 0 else "colder", station, a["temp_mae"]))
    if a.get("wind_bias") is not None:
        wb = a["wind_bias"]
        out.append("Wind: about right on average." if abs(wb) < 2 else
                   "Wind: forecasts ran %.0f mph %s than measured." % (abs(wb), "stronger" if wb > 0 else "lighter"))
    if a["wet_hours"]:
        out.append("Rain: in the %d hours it was actually wet, the forecast rain chance averaged %d%%; "
                   "in dry hours, %d%%." % (a["wet_hours"], a["pop_when_wet"], a["pop_when_dry"] or 0))
    else:
        out.append("Rain: no wet hours to check against; dry hours had an average forecast rain chance of %d%%."
                   % (a["pop_when_dry"] or 0))
    out.append("Based on %d hours over the last two days, forecasts made 12–36 hours ahead." % a["count"])
    return out


# ------------------------------------------------------------------ rain timing
def rain_outlook(hours, zone, start_utc, threshold=40, slight=25):
    """Plain-language rain periods: [{text, likely}] from the hourly grid.

    A period is a run of hours at or above the threshold, allowing one-hour gaps.
    If there are no likely periods, chance periods (25%+) are described instead.
    """
    keys = sorted(k for k in hours if k >= start_utc and hours[k].get("pop") is not None)

    def runs(th):
        out, cur, gap = [], [], 0
        for k in keys:
            if hours[k]["pop"] >= th:
                cur.append(k); gap = 0
            elif cur and gap == 0 and (k + timedelta(hours=1)) in hours and (hours[k + timedelta(hours=1)].get("pop") or 0) >= th:
                gap = 1
            else:
                if cur:
                    out.append(cur)
                cur, gap = [], 0
        if cur:
            out.append(cur)
        return out

    def describe(run, likely):
        a, b = zone.local(run[0]), zone.local(run[-1] + timedelta(hours=1))
        peak = max(hours[k]["pop"] for k in run)
        total = sum(hours[k].get("qpf_mm") or 0 for k in keys if run[0] <= k <= run[-1]) / MM_PER_IN
        span = "%s to %s" % (_when(a), _clock(b) if a.date() == b.date() else _when(b))
        amount = (", about %.2f in" % total) if total >= 0.05 else (", light amounts" if total > 0 else "")
        word = "Rain likely" if likely else "Chance of rain"
        return {"text": "%s %s (up to %d%%%s)" % (word, span, round(peak), amount), "likely": likely,
                "start": int(run[0].timestamp() * 1000)}

    likely = [describe(r, True) for r in runs(threshold)]
    if likely:
        return likely
    return [describe(r, False) for r in runs(slight)]


# ------------------------------------------------------------------ discussion
_SECTION = re.compile(r"^\.([A-Z][A-Z /&\-]+?)(?:\s*/[^/]*/)?\.\.\.\s*(.*)$")


def parse_afd(text):
    """Split an Area Forecast Discussion into [{title, body}].

    Sections start with lines like '.SYNOPSIS...' or '.NEAR TERM /THROUGH TONIGHT/...'
    and end at '&&'. The header block and the trailing '$$' signature are dropped.
    """
    sections, cur = [], None
    for raw in (text or "").replace("\r", "").split("\n"):
        line = raw.rstrip()
        m = _SECTION.match(line)
        if m:
            if cur:
                sections.append(cur)
            title = m.group(1).strip().title()
            cur = {"title": title, "lines": [m.group(2)] if m.group(2) else []}
            continue
        if line.startswith("&&") or line.startswith("$$"):
            if cur:
                sections.append(cur)
            cur = None
            continue
        if cur is not None:
            cur["lines"].append(line)
    if cur:
        sections.append(cur)
    out = []
    for s in sections:
        paras, buf = [], []
        for ln in s["lines"]:
            if ln.strip():
                buf.append(ln.strip())
            elif buf:
                paras.append(" ".join(buf)); buf = []
        if buf:
            paras.append(" ".join(buf))
        if paras:
            out.append({"title": s["title"], "paragraphs": paras})
    return out
