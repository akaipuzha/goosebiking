"""Moon phase from Meeus, Astronomical Algorithms (ch. 47-49, low-precision terms).

Good to well under an hour for the timing of new, first-quarter, full and
last-quarter moons, which is plenty for a daily forecast view. Standard library only.
"""
import math
from datetime import timedelta, timezone

UTC = timezone.utc

QUARTERS = [(0.0, "New moon"), (90.0, "First quarter"), (180.0, "Full moon"), (270.0, "Last quarter")]


def _terms(dt_utc):
    jd = dt_utc.timestamp() / 86400.0 + 2440587.5
    t = (jd - 2451545.0) / 36525.0
    d = math.radians((297.8501921 + 445267.1114034 * t) % 360.0)
    m = math.radians((357.5291092 + 35999.0502909 * t) % 360.0)
    mp = math.radians((134.9633964 + 477198.8675055 * t) % 360.0)
    return d, m, mp


def elongation(dt_utc):
    """Moon's elongation from the sun in degrees, 0..360 (0 new, 90 first quarter, 180 full)."""
    d, m, mp = _terms(dt_utc)
    i = (180.0 - math.degrees(d)
         - 6.289 * math.sin(mp)
         + 2.100 * math.sin(m)
         - 1.274 * math.sin(2 * d - mp)
         - 0.658 * math.sin(2 * d)
         - 0.214 * math.sin(2 * mp)
         - 0.110 * math.sin(d))
    return (180.0 - i) % 360.0


def illumination(elong):
    """Fraction of the disc lit, 0..1."""
    return (1.0 - math.cos(math.radians(elong))) / 2.0


def _crossings(t0, t1, target):
    """Time in [t0, t1) where elongation passes target (degrees), or None."""
    def rel(t):
        return (elongation(t) - target + 180.0) % 360.0 - 180.0  # signed distance, -180..180
    a, b = rel(t0), rel(t1)
    if not (a < 0 <= b) or b - a > 90:  # elongation only increases; ignore wraparound jumps
        return None
    lo, hi = t0, t1
    for _ in range(30):
        mid = lo + (hi - lo) / 2
        if rel(mid) < 0:
            lo = mid
        else:
            hi = mid
    return lo + (hi - lo) / 2


def day_phase(start_utc, end_utc):
    """Phase info for one local day [start_utc, end_utc).

    Returns name, illuminated percent at local noon, waxing flag, elongation,
    and the exact time of a principal phase if one falls in the day.
    """
    noon = start_utc + (end_utc - start_utc) / 2
    e = elongation(noon)
    event = None
    for target, name in QUARTERS:
        t = _crossings(start_utc, end_utc, target)
        if t is not None:
            event = (name, t)
            break
    if event:
        name = event[0]
    elif e < 90:
        name = "Waxing crescent"
    elif e < 180:
        name = "Waxing gibbous"
    elif e < 270:
        name = "Waning gibbous"
    else:
        name = "Waning crescent"
    return {
        "name": name,
        "illum": int(round(illumination(e) * 100)),
        "waxing": e < 180,
        "elong": round(e, 1),
        "event_utc": event[1] if event else None,
    }
