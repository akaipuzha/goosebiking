"""Time zone handling without third-party packages.

On Windows, Python's zoneinfo has no tz database unless the `tzdata` package is
installed. To stay zero-dependency we try zoneinfo first and fall back to the
US DST rule (2nd Sunday of March -> 1st Sunday of November, 2:00 local) with a
fixed standard offset per NWS time zone name.
"""
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

UTC = timezone.utc

# zone name -> (standard UTC offset in hours, observes US DST)
US_ZONES = {
    "America/New_York": (-5, True),
    "America/Detroit": (-5, True),
    "America/Kentucky/Louisville": (-5, True),
    "America/Kentucky/Monticello": (-5, True),
    "America/Indiana/Indianapolis": (-5, True),
    "America/Indiana/Vincennes": (-5, True),
    "America/Indiana/Winamac": (-5, True),
    "America/Indiana/Marengo": (-5, True),
    "America/Indiana/Petersburg": (-5, True),
    "America/Indiana/Vevay": (-5, True),
    "America/Chicago": (-6, True),
    "America/Indiana/Tell_City": (-6, True),
    "America/Indiana/Knox": (-6, True),
    "America/Menominee": (-6, True),
    "America/North_Dakota/Center": (-6, True),
    "America/North_Dakota/New_Salem": (-6, True),
    "America/North_Dakota/Beulah": (-6, True),
    "America/Denver": (-7, True),
    "America/Boise": (-7, True),
    "America/Phoenix": (-7, False),
    "America/Los_Angeles": (-8, True),
    "America/Anchorage": (-9, True),
    "America/Juneau": (-9, True),
    "America/Sitka": (-9, True),
    "America/Nome": (-9, True),
    "America/Yakutat": (-9, True),
    "America/Metlakatla": (-9, True),
    "America/Adak": (-10, True),
    "Pacific/Honolulu": (-10, False),
    "America/Puerto_Rico": (-4, False),
    "America/St_Thomas": (-4, False),
    "Pacific/Guam": (10, False),
    "Pacific/Saipan": (10, False),
    "Pacific/Pago_Pago": (-11, False),
}


def _nth_sunday(year, month, n):
    d = date(year, month, 1)
    d += timedelta(days=(6 - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


class Zone:
    def __init__(self, name):
        self.name = name or "America/New_York"
        self._zi = None
        if ZoneInfo is not None:
            try:
                self._zi = ZoneInfo(self.name)
            except Exception:
                self._zi = None
        self._std, self._dst = US_ZONES.get(self.name, (-5, True))

    # ---- fallback rule -------------------------------------------------
    def _dst_bounds_utc(self, year):
        start = datetime.combine(_nth_sunday(year, 3, 2), datetime.min.time()).replace(hour=2)
        end = datetime.combine(_nth_sunday(year, 11, 1), datetime.min.time()).replace(hour=2)
        # start is 2:00 standard time, end is 2:00 daylight time (= 1:00 standard)
        start_utc = (start - timedelta(hours=self._std)).replace(tzinfo=UTC)
        end_utc = (end - timedelta(hours=self._std + 1)).replace(tzinfo=UTC)
        return start_utc, end_utc

    def _offset_for_utc(self, dt_utc):
        hours = self._std
        if self._dst:
            s, e = self._dst_bounds_utc(dt_utc.year)
            if s <= dt_utc < e:
                hours += 1
        return timedelta(hours=hours)

    def _offset_for_local(self, naive):
        hours = self._std
        if self._dst:
            s = _nth_sunday(naive.year, 3, 2)
            e = _nth_sunday(naive.year, 11, 1)
            d = naive.date()
            if s < d < e or (d == s and naive.hour >= 2) or (d == e and naive.hour < 1):
                hours += 1
        return timedelta(hours=hours)

    # ---- public --------------------------------------------------------
    def local(self, dt_utc):
        """UTC-aware datetime -> local aware datetime."""
        if self._zi is not None:
            return dt_utc.astimezone(self._zi)
        return dt_utc.astimezone(timezone(self._offset_for_utc(dt_utc)))

    def to_utc(self, naive_local):
        """Naive local wall time -> UTC-aware datetime."""
        if self._zi is not None:
            return naive_local.replace(tzinfo=self._zi).astimezone(UTC)
        return (naive_local - self._offset_for_local(naive_local)).replace(tzinfo=UTC)

    def today(self):
        return self.local(datetime.now(UTC)).date()


def parse_iso(s):
    """Parse NWS ISO-8601 timestamps (tolerates a trailing Z)."""
    if s is None:
        return None
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)
