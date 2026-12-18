"""Sun position, sunrise/sunset and twilight times (NOAA solar calculator equations).

Twilight boundaries are when the sun's geometric centre is 6, 12 or 18 degrees
below the horizon. Sunrise/sunset use -0.833 deg (refraction + solar radius),
matching NOAA and most almanacs. Pure standard library.
"""
import math
from datetime import datetime, timedelta, timezone

UTC = timezone.utc

SUNRISE_ALT = -0.833
CIVIL_ALT = -6.0
NAUTICAL_ALT = -12.0
ASTRO_ALT = -18.0

EVENT_ORDER = [
    ("astro_dawn", "Astronomical dawn"),
    ("nautical_dawn", "Nautical dawn"),
    ("civil_dawn", "Civil dawn"),
    ("sunrise", "Sunrise"),
    ("noon", "Solar noon"),
    ("sunset", "Sunset"),
    ("civil_dusk", "Civil dusk"),
    ("nautical_dusk", "Nautical dusk"),
    ("astro_dusk", "Astronomical dusk"),
]


def _julian_day(dt_utc):
    return dt_utc.timestamp() / 86400.0 + 2440587.5


def _solar_terms(dt_utc):
    """Return (declination_rad, equation_of_time_minutes)."""
    jd = _julian_day(dt_utc)
    t = (jd - 2451545.0) / 36525.0
    l0 = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360.0
    m = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    mr = math.radians(m)
    c = (math.sin(mr) * (1.914602 - t * (0.004817 + 0.000014 * t))
         + math.sin(2 * mr) * (0.019993 - 0.000101 * t)
         + math.sin(3 * mr) * 0.000289)
    true_long = l0 + c
    omega = 125.04 - 1934.136 * t
    app_long = true_long - 0.00569 - 0.00478 * math.sin(math.radians(omega))
    eps0 = 23.0 + (26.0 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60.0) / 60.0
    eps = eps0 + 0.00256 * math.cos(math.radians(omega))
    epsr = math.radians(eps)
    decl = math.asin(math.sin(epsr) * math.sin(math.radians(app_long)))
    y = math.tan(epsr / 2.0) ** 2
    l0r = math.radians(l0)
    eqt = 4.0 * math.degrees(
        y * math.sin(2 * l0r)
        - 2 * e * math.sin(mr)
        + 4 * e * y * math.sin(mr) * math.cos(2 * l0r)
        - 0.5 * y * y * math.sin(4 * l0r)
        - 1.25 * e * e * math.sin(2 * mr))
    return decl, eqt


def _hour_angle(dt_utc, lon, eqt):
    minutes = dt_utc.hour * 60 + dt_utc.minute + dt_utc.second / 60.0 + dt_utc.microsecond / 6e7
    tst = (minutes + eqt + 4.0 * lon) % 1440.0
    ha = tst / 4.0 - 180.0
    if ha < -180.0:
        ha += 360.0
    return ha


def elevation(dt_utc, lat, lon):
    """Geometric solar elevation in degrees (no refraction)."""
    decl, eqt = _solar_terms(dt_utc)
    ha = math.radians(_hour_angle(dt_utc, lon, eqt))
    latr = math.radians(lat)
    cz = math.sin(latr) * math.sin(decl) + math.cos(latr) * math.cos(decl) * math.cos(ha)
    cz = max(-1.0, min(1.0, cz))
    return 90.0 - math.degrees(math.acos(cz))


def solar_noon(approx_utc, lon):
    t = approx_utc
    for _ in range(4):
        _, eqt = _solar_terms(t)
        ha = _hour_angle(t, lon, eqt)
        t = t - timedelta(minutes=ha * 4.0)
    return t


def _crossing(lat, lon, a, b, alt, rising):
    """Bisect for the time between a and b where elevation crosses alt."""
    fa = elevation(a, lat, lon) - alt
    fb = elevation(b, lat, lon) - alt
    if rising and not (fa <= 0 <= fb):
        return None
    if not rising and not (fa >= 0 >= fb):
        return None
    for _ in range(40):
        mid = a + (b - a) / 2
        fm = elevation(mid, lat, lon) - alt
        if (fm < 0) == rising:
            a = mid
        else:
            b = mid
    return a + (b - a) / 2


def sun_events(local_date, lat, lon, zone):
    """All nine sun events for a local calendar date, as UTC datetimes (None if absent)."""
    approx = zone.to_utc(datetime(local_date.year, local_date.month, local_date.day, 12))
    noon = solar_noon(approx, lon)
    morning = (noon - timedelta(hours=12), noon)
    evening = (noon, noon + timedelta(hours=12))
    ev = {"noon": noon}
    for key, alt in (("astro", ASTRO_ALT), ("nautical", NAUTICAL_ALT), ("civil", CIVIL_ALT)):
        ev[key + "_dawn"] = _crossing(lat, lon, morning[0], morning[1], alt, True)
        ev[key + "_dusk"] = _crossing(lat, lon, evening[0], evening[1], alt, False)
    ev["sunrise"] = _crossing(lat, lon, morning[0], morning[1], SUNRISE_ALT, True)
    ev["sunset"] = _crossing(lat, lon, evening[0], evening[1], SUNRISE_ALT, False)
    return ev


def light_period(elev):
    """Classify a geometric elevation into day / civil / nautical / astro / night."""
    if elev >= SUNRISE_ALT:
        return "day"
    if elev >= CIVIL_ALT:
        return "civil"
    if elev >= NAUTICAL_ALT:
        return "nautical"
    if elev >= ASTRO_ALT:
        return "astro"
    return "night"
