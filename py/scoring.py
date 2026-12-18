"""Ride scoring: per-15-minute scores, hard blockers, light multiplier, best windows.

Temperature and sustained-wind limits are set by the user (USER_LIMITS);
everything else uses the fixed defaults below.
"""
import math

DEFAULTS = {
    # temperature (deg F), on the basis the user picked (actual or feels-like):
    # no ride below temp_cold or above temp_hot; full marks inside the ideal range
    "temp_cold": 32.0, "temp_ideal_lo": 60.0, "temp_ideal_hi": 75.0, "temp_hot": 95.0,
    # sustained wind (mph): full marks up to wind_ok, no ride at wind_nogo or above
    "wind_ok": 8.0, "wind_nogo": 25.0,
    # gusts (mph), fixed: full marks up to gust_ok, zero at gust_bad, no ride at block_gust
    "gust_ok": 15.0, "gust_bad": 30.0, "block_gust": 35.0,
    # precipitation chance (%)
    "pop_ok": 10.0, "pop_bad": 50.0,
    # dewpoint (deg F)
    "dew_ok": 60.0, "dew_bad": 72.0,
    # rain in the prior 3 hours (mm) for wet roads
    "road_ok": 0.0, "road_bad": 2.0,
    # other hard blockers
    "block_pop": 60.0, "block_qpf": 1.0, "block_thunder_pop": 30.0,
    # NWS probability of thunder (%): no ride at or above this
    "block_pthunder": 30.0,
    # heat stress: no ride at or above this wet bulb globe temperature (deg F)
    "wbgt_block": 87.0,
    # visibility (metres): fog below 1 mile lowers the score, dense fog below 1/4 mile blocks
    "vis_fog": 1609.0, "vis_dense": 402.0, "fog_keep": 0.7,
}

# limits the user can edit in Settings, with sane bounds
USER_LIMITS = {
    "temp_cold": (-20.0, 100.0), "temp_ideal_lo": (-20.0, 110.0),
    "temp_ideal_hi": (-20.0, 110.0), "temp_hot": (0.0, 120.0),
    "wind_ok": (0.0, 50.0), "wind_nogo": (1.0, 60.0),
    "wbgt_block": (60.0, 100.0),
}

LIMIT_NAMES = {
    "temp_cold": "Too cold", "temp_ideal_lo": "Ideal low", "temp_ideal_hi": "Ideal high",
    "temp_hot": "Too hot", "wind_ok": "Comfortable wind", "wind_nogo": "No-ride wind",
    "wbgt_block": "Heat-stress limit (WBGT)",
}

WEIGHTS = {"temp": 0.30, "precip": 0.25, "wind": 0.25, "humid": 0.10, "road": 0.10}
LABELS = {"temp": "temperature", "precip": "rain chance", "wind": "wind",
          "humid": "humidity", "road": "wet roads", "vis": "fog"}

LIGHT_MULT = {"day": 1.0, "civil": 0.85, "nautical": 0.5, "astro": 0.3, "night": 0.3}

FROZEN = ("snow", "sleet", "freezing_rain", "freezing_drizzle", "ice_pellets", "freezing_spray")


def clean_limits(incoming):
    """Validate user limits. Returns a dict of floats or raises ValueError."""
    out = {}
    for k, (lo, hi) in USER_LIMITS.items():
        v = incoming.get(k, DEFAULTS[k])
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError("%s must be a number" % LIMIT_NAMES[k])
        if not lo <= v <= hi:
            raise ValueError("%s must be between %g and %g" % (LIMIT_NAMES[k], lo, hi))
        out[k] = v
    if not out["temp_cold"] < out["temp_ideal_lo"] <= out["temp_ideal_hi"] < out["temp_hot"]:
        raise ValueError("Temperatures must go: too cold < ideal low \u2264 ideal high < too hot")
    if not out["wind_ok"] < out["wind_nogo"]:
        raise ValueError("Comfortable wind must be lower than no-ride wind")
    return out


def ramp_down(x, ok, bad):
    """1 at or below ok, 0 at or above bad, linear between."""
    if x is None or x <= ok:
        return 1.0
    if x >= bad:
        return 0.0
    return 1.0 - (x - ok) / (bad - ok)


def temp_score(f, t):
    if f is None:
        return 1.0
    if t["temp_ideal_lo"] <= f <= t["temp_ideal_hi"]:
        return 1.0
    if f < t["temp_ideal_lo"]:
        if f <= t["temp_cold"]:
            return 0.0
        return (f - t["temp_cold"]) / (t["temp_ideal_lo"] - t["temp_cold"])
    if f >= t["temp_hot"]:
        return 0.0
    return 1.0 - (f - t["temp_ideal_hi"]) / (t["temp_hot"] - t["temp_ideal_hi"])


def scored_temp(h, basis):
    """The temperature the score uses: feels-like (falls back to actual) or actual."""
    if basis == "feels" and h.get("feels_f") is not None:
        return h.get("feels_f")
    return h.get("temp_f")


def route_wind(speed, wind_from, route):
    """Wind as felt on a route.

    Out-and-back: the along-route part counts in full (one leg is always into it)
    and the crosswind part at half. Loop or no route: the plain wind speed.
    Returns (effective mph, along-route mph: positive = headwind on the way out).
    """
    if speed is None or wind_from is None or not route or route.get("kind") != "out_back":
        return speed, None
    rel = math.radians(wind_from - float(route.get("heading", 0)))
    along = speed * math.cos(rel)
    cross = speed * math.sin(rel)
    return math.hypot(along, 0.5 * cross), along


def score_hour_weather(h, prior3_mm, prior6_mm, t, basis="feels", route=None):
    """Weather-only score for one hour -> (score 0..100, blocker or None, subs, scored temp)."""
    wx = [w.get("weather") or "" for w in (h.get("weather") or [])]
    pop = h.get("pop") or 0.0
    qpf = h.get("qpf_mm") or 0.0
    wind = h.get("wind_mph") or 0.0
    gust = h.get("gust_mph") or 0.0
    air = h.get("temp_f")
    temp = scored_temp(h, basis)

    pthunder = h.get("pthunder")
    vis = h.get("vis_m")
    wbgt = h.get("wbgt_f")

    blocker = None
    if (pthunder is not None and pthunder >= t["block_pthunder"]) or \
            (any("thunder" in w for w in wx) and pop >= t["block_thunder_pop"]):
        blocker = "thunderstorms"
    elif (h.get("snow_mm") or 0) > 0 or (h.get("ice_mm") or 0) > 0 \
            or any(any(fz in w for fz in FROZEN) for w in wx):
        blocker = "snow/ice"
    elif vis is not None and vis < t["vis_dense"]:
        blocker = "dense fog"
    elif wbgt is not None and wbgt >= t["wbgt_block"]:
        blocker = "heat stress"
    elif air is not None and air <= 32.0 and prior6_mm > 0.2:
        blocker = "icy roads"
    elif pop >= t["block_pop"] and qpf >= t["block_qpf"]:
        blocker = "rain"
    elif temp is not None and temp < t["temp_cold"]:
        blocker = "too cold"
    elif temp is not None and temp > t["temp_hot"]:
        blocker = "too hot"
    elif wind >= t["wind_nogo"]:
        blocker = "too windy"
    elif gust >= t["block_gust"]:
        blocker = "strong gusts"

    eff_wind, _ = route_wind(wind, h.get("wind_dir"), route)
    subs = {
        "temp": temp_score(temp, t),
        "precip": ramp_down(pop, t["pop_ok"], t["pop_bad"]),
        "wind": min(ramp_down(eff_wind, t["wind_ok"], t["wind_nogo"]),
                    ramp_down(gust, t["gust_ok"], t["gust_bad"])),
        "humid": ramp_down(h.get("dew_f"), t["dew_ok"], t["dew_bad"]),
        "road": ramp_down(prior3_mm, t["road_ok"], t["road_bad"]) if prior3_mm > 0 else 1.0,
        "vis": t["fog_keep"] if vis is not None and vis < t["vis_fog"] else 1.0,
    }
    raw = sum(WEIGHTS[k] * subs[k] for k in WEIGHTS) * 100.0 * subs["vis"]
    return (0.0 if blocker else raw), blocker, subs, temp


def limiting_factor(subs, blocker, period, mult, temp=None, t=None):
    if blocker:
        return blocker
    worst = min(subs, key=lambda k: subs[k])
    if subs[worst] < 0.8:
        if worst == "temp" and temp is not None and t is not None:
            return "cold" if temp < t["temp_ideal_lo"] else "heat"
        return LABELS[worst]
    if mult < 1.0:
        return {"civil": "twilight", "nautical": "dim light", "astro": "dark", "night": "dark"}[period]
    return "ideal"


def _best_in(seg_slices, n):
    """Best n-slice window inside a run: highest minimum, then highest mean, then earliest."""
    best = None
    for i in range(0, len(seg_slices) - n + 1):
        seg = seg_slices[i:i + n]
        lo = min(s["score"] for s in seg)
        mean = sum(s["score"] for s in seg) / n
        key = (lo, mean)
        if best is None or key > best[0]:
            worst = min(seg, key=lambda s: s["score"])
            best = (key, i, worst["limit"])
    return best


def find_windows(slices, ride_minutes, min_score, max_windows=3):
    """Find good stretches and the best ride inside each.

    A stretch is a run of consecutive 15-minute slices that all score at least
    min_score and is long enough for the ride. Inside each stretch the best
    window maximises the MINIMUM slice score (one bad slice ruins a ride), then
    the mean. Stretches are returned best first.
    """
    n = max(1, int(math.ceil(ride_minutes / 15.0)))
    runs, cur = [], []
    for s in slices:
        ok = s["score"] is not None and s["score"] >= min_score
        contiguous = cur and (s["t"] - cur[-1]["t"]).total_seconds() == 900
        if ok and (not cur or contiguous):
            cur.append(s)
        else:
            if len(cur) >= n:
                runs.append(cur)
            cur = [s] if ok else []
    if len(cur) >= n:
        runs.append(cur)

    out = []
    for run in runs:
        (lo, mean), i, limit = _best_in(run, n)
        out.append({"start": run[i]["t"], "end": run[i + n - 1]["t"],
                    "min": round(lo), "mean": round(mean), "limit": limit,
                    "run_start": run[0]["t"], "run_end": run[-1]["t"]})
    out.sort(key=lambda w: (-w["min"], -w["mean"], w["start"]))
    return out[:max_windows]
