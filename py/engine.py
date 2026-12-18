"""Assembles NWS data + sun math + scoring into the JSON the UI renders."""
from datetime import datetime, timedelta, timezone

import nws
import scoring
import clothing
import forecastcheck
import sun
import today as todaymod
import weathertab
from tzutil import Zone, parse_iso

UTC = timezone.utc
SLICE = timedelta(minutes=15)


def fmt_time(dt_local):
    h = dt_local.hour % 12 or 12
    return "%d:%02d %s" % (h, dt_local.minute, "AM" if dt_local.hour < 12 else "PM")


def _floor_hour(dt):
    return dt.replace(minute=0, second=0, microsecond=0)


def _round(v, n=0):
    if v is None:
        return None
    return round(v, n) if n else int(round(v))


def _val(props, key):
    el = props.get(key) or {}
    return nws.convert(el.get("value"), el.get("unitCode"))


def _parse_hm(s, default):
    """'06:30' -> (6, 30); '24:00' allowed for midnight at the end of the day."""
    try:
        hh, mm = (int(x) for x in str(s).split(":")[:2])
        if (0 <= hh <= 23 and 0 <= mm <= 59) or (hh, mm) == (24, 0):
            return hh, mm
    except Exception:
        pass
    return default


def today_summary(client, hours, zone, now, station, latest_obs, wake_hm, sleep_hm):
    """High, low, rain and wind for today's waking hours (measured so far + forecast)."""
    obs = [latest_obs] if latest_obs else []
    start, _ = todaymod.window(zone, zone.local(now).date(), wake_hm, sleep_hm)
    if station and now > start:
        n_err, was_stale = len(client.errors), "obs_range" in client.stale
        try:
            url = "%s/stations/%s/observations?limit=100" % (nws.BASE, station)
            if client.prefer_cache and client.cache.get(url)[0] is None:
                client.due.add("obs_range")  # never make the page wait: the background refresh fetches it
            else:
                recent, _ = client.station_recent(station)
                obs += [f.get("properties") or {} for f in recent.get("features", [])]
        except Exception:
            pass
        # optional: an outage here only means the summary leans on the forecast, so no banner
        del client.errors[n_err:]
        if not was_stale:
            client.stale.discard("obs_range")
    try:
        return todaymod.build(hours, obs, zone, now, wake_hm, sleep_hm, station)
    except Exception as e:
        client.errors.append("today summary: %s" % e)
        return None


def _slice_out(s, zone):
    out = {"m": s["m"], "s": _round(s["score"]), "p": s["p"], "l": s["limit"],
           "past": s["past"], "awake": s["awake"], "work": s.get("work", False),
           "time": fmt_time(zone.local(s["t"]))}
    w = s["wx"]
    if w is not None:
        qpf = w.get("qpf_mm")
        out.update({
            "temp_f": _round(w.get("temp_f")), "feels_f": _round(w.get("feels_f")),
            "wind_mph": _round(w.get("wind_mph")), "gust_mph": _round(w.get("gust_mph")),
            "wind_dir": None if w.get("wind_dir") is None else round(w["wind_dir"]),
            "pop": _round(w.get("pop")),
            # rain amount: the hour's total split evenly over its four quarters
            "qpf_mm": None if qpf is None else round(qpf / 4.0, 2),
            "sky": _round(w.get("sky")), "dew_f": _round(w.get("dew_f")),
            "wx": _wx_extra(w),
        })
    return out


def _wx_extra(w):
    """NWS conditions text plus notable extras: thunder chance, fog, heat stress."""
    parts = [nws.weather_text(w.get("weather"))] if w.get("weather") else []
    pt, vis, wbgt = w.get("pthunder"), w.get("vis_m"), w.get("wbgt_f")
    if pt is not None and pt >= 10:
        parts.append("thunder %d%%" % round(pt))
    if vis is not None and vis < 4828:
        parts.append("visibility %.1f mi" % (vis / 1609.344))
    if wbgt is not None and wbgt >= 80:
        parts.append("WBGT %d°F" % round(wbgt))
    return ", ".join(p for p in parts if p)


HEATRISK = {1: "Minor", 2: "Moderate", 3: "Major", 4: "Extreme"}


def active_route(settings):
    name = settings.get("route") or ""
    for r in settings.get("routes") or []:
        if r.get("name") == name:
            return r
    return None


def wind_note(speed, wind_from, route):
    """Plain-language wind for a route, e.g. 'Headwind out (9 mph), tailwind home'."""
    if not route or speed is None or wind_from is None or speed < 3:
        return None
    if route.get("kind") != "out_back":
        return "Loop: wind from %s, %d mph" % (_compass(wind_from), round(speed))
    _, along = scoring.route_wind(speed, wind_from, route)
    if abs(along) < 0.38 * speed:
        return "Mostly crosswind (%d mph from %s)" % (round(speed), _compass(wind_from))
    if along > 0:
        return "Headwind out (%d mph), tailwind home" % round(along)
    return "Tailwind out, headwind home (%d mph)" % round(-along)


def _compass(deg):
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((deg % 360) / 45 + 0.5) % 8]


def build(settings, client, force=False, now=None):
    t = dict(scoring.DEFAULTS)
    try:
        t.update(scoring.clean_limits(settings.get("limits") or {}))
    except ValueError as e:  # a hand-edited settings file; fall back to defaults
        client.errors.append("ride limits ignored: %s" % e)
    basis = "actual" if settings.get("temp_basis") == "actual" else "feels"
    lat, lon = float(settings["lat"]), float(settings["lon"])
    client.stale, client.offline = set(), False
    now = now or datetime.now(UTC)
    route = active_route(settings)
    wardrobe = settings.get("_wardrobe") or settings.get("wardrobe") or clothing.starter_wardrobe()
    feel = settings.get("temp_feel") if settings.get("temp_feel") in clothing.FEEL else "normal"
    pace = (route or {}).get("pace") or settings.get("default_pace") or "steady"
    if pace not in clothing.PACES:
        pace = "steady"
    cl_offset = int(settings.get("_clothing_offset") or 0)

    def dress(slices_):
        try:
            sug = clothing.suggest(slices_, wardrobe, lat, lon, pace, feel, cl_offset,
                                   fmt=lambda t_: fmt_time(zone.local(t_)))
            if sug:
                sug["text"] = clothing.summary_text(sug)
            return sug
        except Exception as e:  # never let clothing break the forecast
            client.errors.append("clothing: %s" % e)
            return None
    adv_keep = 1.0 - max(0.0, min(100.0, float(settings.get("advisory_penalty", 30)))) / 100.0

    pts, _ = client.points(lat, lon)
    p = pts["properties"]
    zone = Zone(p.get("timeZone"))
    rel = (p.get("relativeLocation") or {}).get("properties") or {}
    place = ", ".join(x for x in (rel.get("city"), rel.get("state")) if x)

    grid, grid_fetched = client.fetch("grid", p["forecastGridData"], force)
    gp = grid["properties"]
    hours = nws.expand_grid(gp)

    # forecast stability: compare with an earlier forecast issue kept in the cache
    grid_url = p["forecastGridData"]
    stab, stab_since = {}, None
    try:
        client.cache.snapshot(grid_url, grid, when=grid_fetched)  # no-op if this issue is already kept
        ref = forecastcheck.pick_reference(client.cache.snapshots(grid_url), gp.get("updateTime") or "",
                                           now.timestamp())
        if ref:
            old = client.cache.snapshot_body(grid_url, ref[1])
            ref_hours = nws.expand_grid(old["properties"])
            today_local = zone.local(now).date()
            stab = forecastcheck.stability(hours, ref_hours, zone,
                                           [today_local + timedelta(days=i) for i in range(8)])
            ref_issued = parse_iso(ref[1]) if ref[1] else None
            stab_since = forecastcheck._when(zone.local(ref_issued)) if ref_issued else None
    except Exception as e:
        client.errors.append("forecast history: %s" % e)

    # 12-hour narrative forecast (optional)
    narrative = {}
    periods = []
    try:
        fc, _ = client.fetch("forecast", p["forecast"], force)
        periods = fc["properties"].get("periods", [])
        for per in periods:
            d = zone.local(parse_iso(per["startTime"])).date()
            key = "day" if per.get("isDaytime") else "night"
            narrative.setdefault(d, {}).setdefault(key, {
                "name": per.get("name"), "short": per.get("shortForecast"),
                "detail": per.get("detailedForecast")})
    except Exception as e:
        client.errors.append("forecast text: %s" % e)

    # alerts (optional, but blocking warnings matter)
    alerts = []
    try:
        al, _ = client.alerts(lat, lon, force)
        for f in al.get("features", []):
            a = f.get("properties", {})
            start = parse_iso(a.get("onset") or a.get("effective"))
            end = parse_iso(a.get("ends") or a.get("expires"))
            alerts.append({
                "event": a.get("event") or "Alert",
                "severity": a.get("severity"),
                "headline": a.get("headline"),
                "description": (a.get("description") or "")[:900],
                "instruction": (a.get("instruction") or "")[:500],
                "start_utc": start, "end_utc": end,
                "start": fmt_time(zone.local(start)) if start else None,
                "end": ("%s %s" % (zone.local(end).strftime("%a"), fmt_time(zone.local(end)))) if end else None,
                "blocking": (a.get("event") or "").endswith("Warning"),
                "advisory": (a.get("event") or "").endswith(("Advisory", "Watch")),
            })
    except Exception as e:
        client.errors.append("alerts: %s" % e)

    # current conditions (optional)
    now_card, obs_rain3 = None, 0.0
    station, latest_obs = None, None
    try:
        st, _ = client.fetch("stations", p["observationStations"])
        station = nws.pick_station(st, settings.get("station"))
        if station:
            ob, _ = client.station_latest(station, force)
            o = ob["properties"]
            latest_obs = o
            temp = _val(o, "temperature")
            feels = _val(o, "heatIndex") or _val(o, "windChill") or temp
            obs_rain3 = _val(o, "precipitationLast3Hours") or 0.0
            ts = parse_iso(o.get("timestamp"))
            now_card = {
                "station": station,
                "text": o.get("textDescription") or "",
                "temp_f": _round(temp), "feels_f": _round(feels),
                "wind_mph": _round(_val(o, "windSpeed")), "gust_mph": _round(_val(o, "windGust")),
                "rh": _round(_val(o, "relativeHumidity")),
                "time": fmt_time(zone.local(ts)) if ts else None,
                "age_min": int((now - ts).total_seconds() // 60) if ts else None,
            }
    except Exception as e:
        client.errors.append("observations: %s" % e)

    def qpf_sum(h0, n):
        return sum((hours.get(h0 - timedelta(hours=i)) or {}).get("qpf_mm") or 0.0
                   for i in range(1, n + 1))

    allow_naut = bool(settings.get("allow_nautical"))
    allow_night = bool(settings.get("allow_night"))
    ride = int(settings.get("ride_minutes") or 90)
    min_score = float(settings.get("min_score") or 50)
    waking_only = bool(settings.get("waking_only"))
    wake_hm = _parse_hm(settings.get("wake_time"), (6, 0))
    sleep_hm = _parse_hm(settings.get("sleep_time"), (23, 0))
    work_on = bool(settings.get("work_enabled"))
    work_days = set(int(x) for x in (settings.get("work_days") or [0, 1, 2, 3, 4]))
    work_hm = (_parse_hm(settings.get("work_start"), (9, 0)), _parse_hm(settings.get("work_end"), (17, 0)))
    lunch_on = bool(settings.get("lunch_on", True))
    lunch_hm = (_parse_hm(settings.get("lunch_start"), (12, 0)), _parse_hm(settings.get("lunch_end"), (13, 0)))
    work_keep = 1.0 - max(0.0, min(100.0, float(settings.get("work_penalty", 50)))) / 100.0

    hour_cache = {}
    days = []
    today = zone.local(now).date()
    deadline_key = None if allow_night else ("nautical_dusk" if allow_naut else "civil_dusk")
    deadline_name = {"nautical_dusk": "nautical dusk", "civil_dusk": "civil dusk"}.get(deadline_key)
    for di in range(7):
        d = today + timedelta(days=di)
        d0 = zone.to_utc(datetime(d.year, d.month, d.day))
        d1 = zone.to_utc(datetime(d.year, d.month, d.day) + timedelta(days=1))
        day_minutes = int((d1 - d0).total_seconds() // 60)

        ev = sun.sun_events(d, lat, lon, zone)
        sun_out = {}
        for key, label in sun.EVENT_ORDER:
            e = ev.get(key)
            sun_out[key] = None if e is None else {
                "label": label, "time": fmt_time(zone.local(e)),
                "m": (e - d0).total_seconds() / 60.0}
        if ev.get("sunrise") and ev.get("sunset"):
            secs = (ev["sunset"] - ev["sunrise"]).total_seconds()
            daylen = "%dh %02dm" % (secs // 3600, (secs % 3600) // 60)
        else:
            daylen = None

        base = datetime(d.year, d.month, d.day)
        wake_m = (zone.to_utc(base.replace(hour=wake_hm[0], minute=wake_hm[1])) - d0).total_seconds() / 60.0
        if sleep_hm == (24, 0):
            sleep_m = float(day_minutes)
        else:
            sleep_m = (zone.to_utc(base.replace(hour=sleep_hm[0], minute=sleep_hm[1])) - d0).total_seconds() / 60.0

        def at(hm):
            if hm == (24, 0):
                return float(day_minutes)
            return (zone.to_utc(base.replace(hour=hm[0], minute=hm[1])) - d0).total_seconds() / 60.0

        # required work hours for this date: the work block minus the lunch break
        work_spans = []
        if d.weekday() in work_days:
            w0, w1 = at(work_hm[0]), at(work_hm[1])
            if lunch_on:
                l0, l1 = max(w0, at(lunch_hm[0])), min(w1, at(lunch_hm[1]))
                if l0 < l1:
                    work_spans = [(w0, l0), (l1, w1)]
            if not work_spans:
                work_spans = [(w0, w1)]
            work_spans = [(a, b) for a, b in work_spans if b > a]

        slices = []
        tcur = d0
        while tcur < d1:
            hk = _floor_hour(tcur)
            h = hours.get(hk)
            period = sun.light_period(sun.elevation(tcur + SLICE / 2, lat, lon))
            m = int((tcur - d0).total_seconds() // 60)
            rec = {"t": tcur, "m": m, "p": period, "wx": None,
                   "score": None, "limit": None, "past": tcur + SLICE <= now,
                   "awake": wake_m <= m < sleep_m}
            if h is not None:
                if hk not in hour_cache:
                    p3, p6 = qpf_sum(hk, 3), qpf_sum(hk, 6)
                    if now - timedelta(hours=1) <= hk <= now + timedelta(hours=3):
                        p3, p6 = max(p3, obs_rain3), max(p6, obs_rain3)
                    hour_cache[hk] = (p3, p6)
                p3, p6 = hour_cache[hk]
                sw = nws.interpolate(hours, tcur)
                rec["wx"] = sw
                wscore, blocker, subs, used_temp = scoring.score_hour_weather(sw, p3, p6, t, basis, route)
                mult = scoring.LIGHT_MULT[period]
                if period == "nautical" and not allow_naut:
                    score, limit = 0.0, "too dark"
                elif period in ("astro", "night") and not allow_night:
                    score, limit = 0.0, "too dark"
                else:
                    score = wscore * mult
                    limit = scoring.limiting_factor(subs, blocker, period, mult, used_temp, t)
                for a in alerts:
                    active = a["start_utc"] and a["end_utc"] and a["start_utc"] <= tcur < a["end_utc"]
                    if not active:
                        continue
                    if a["blocking"]:
                        score, limit = 0.0, a["event"]
                    elif a["advisory"] and score > 0 and adv_keep < 1.0:
                        score, limit = score * adv_keep, a["event"]
                in_work = any(a <= m < b for a, b in work_spans)
                rec["work"] = in_work
                if work_on and in_work and score > 0:
                    score = score * work_keep
                    limit = "work hours"
                rec["score"], rec["limit"] = score, limit
            slices.append(rec)
            tcur += SLICE

        future = [s for s in slices if not s["past"] and s["score"] is not None
                  and (s["awake"] or not waking_only)]
        wins = scoring.find_windows(future, ride, min_score)
        win_out = []
        for wi, w in enumerate(wins):
            seg = [s for s in slices if w["start"] <= s["t"] <= w["end"]]
            mid = seg[len(seg) // 2]["wx"] or {}
            win_out.append({
                "clothing": dress(seg) if wi == 0 else None,
                "t0": int(w["start"].timestamp() * 1000),
                "t1": int((w["end"] + SLICE).timestamp() * 1000),
                "wind_note": wind_note(mid.get("wind_mph"), mid.get("wind_dir"), route),
                "conditions": {
                    "temp_f": _round(mid.get("temp_f")), "feels_f": _round(mid.get("feels_f")),
                    "wind_mph": _round(mid.get("wind_mph")), "gust_mph": _round(mid.get("gust_mph")),
                    "pop": _round(max((s["wx"] or {}).get("pop") or 0 for s in seg)),
                },
                "start": fmt_time(zone.local(w["start"])),
                "end": fmt_time(zone.local(w["end"] + SLICE)),
                "m0": (w["start"] - d0).total_seconds() / 60.0,
                "m1": (w["end"] + SLICE - d0).total_seconds() / 60.0,
                "score": w["min"], "mean": w["mean"], "limit": w["limit"],
                "lights": any(s["p"] != "day" for s in seg),
                "run_start": fmt_time(zone.local(w["run_start"])),
                "run_end": fmt_time(zone.local(w["run_end"] + SLICE)),
                "r0": (w["run_start"] - d0).total_seconds() / 60.0,
                "r1": (w["run_end"] + SLICE - d0).total_seconds() / 60.0,
            })

        rows = []
        temps = []
        for hi in range(0, len(slices), 4):
            group = slices[hi:hi + 4]
            hk = _floor_hour(group[0]["t"])
            h = hours.get(hk) or {}
            if h.get("temp_f") is not None:
                temps.append(h["temp_f"])
            if group[-1]["past"]:
                continue
            scored = [s["score"] for s in group if s["score"] is not None]
            mid = group[min(2, len(group) - 1)]
            worst = min((s for s in group if s["score"] is not None),
                        key=lambda s: s["score"], default=None)
            rows.append({
                "m": group[0]["m"],
                "time": fmt_time(zone.local(group[0]["t"])),
                "score": _round(min(scored)) if scored else None,
                "limit": worst["limit"] if worst else None,
                "light": mid["p"],
                "temp_f": _round(h.get("temp_f")), "feels_f": _round(h.get("feels_f")),
                "wind_mph": _round(h.get("wind_mph")), "gust_mph": _round(h.get("gust_mph")),
                "wind_dir": h.get("wind_dir"),
                "pop": _round(h.get("pop")), "qpf_mm": _round(h.get("qpf_mm"), 1),
                "sky": _round(h.get("sky")), "dew_f": _round(h.get("dew_f")),
                "wx": _wx_extra(h),
            })

        leave_by = None
        if deadline_key and ev.get(deadline_key):
            dl = ev[deadline_key]
            lb = dl - timedelta(minutes=ride)
            leave_by = {"time": fmt_time(zone.local(lb)), "deadline": deadline_name,
                        "deadline_time": fmt_time(zone.local(dl)), "past": lb <= now,
                        "m": (lb - d0).total_seconds() / 60.0}
        risk = max([int(h.get("heatrisk") or 0) for k, h in hours.items() if d0 <= k < d1] or [0])

        if di == 0 and now_card is not None:
            cur = next((s for s in slices if s["t"] <= now < s["t"] + SLICE and s["wx"]), None)
            if cur:
                wx_now = dict(cur["wx"])
                if now_card.get("age_min") is not None and now_card["age_min"] <= 90:
                    if now_card.get("temp_f") is not None:
                        wx_now["temp_f"] = now_card["temp_f"]
                    if now_card.get("wind_mph") is not None:
                        wx_now["wind_mph"] = now_card["wind_mph"]
                now_card["clothing"] = dress([{"t": cur["t"], "p": cur["p"], "wx": wx_now}])
        moved = stab.get(d) or []
        narr = narrative.get(d, {})
        days.append({
            "changes": {"since": stab_since, "items": moved} if moved else None,
            "leave_by": leave_by,
            "heatrisk": HEATRISK.get(risk) if risk >= 2 else None,
            "date": d.isoformat(),
            "label": "Today" if di == 0 else ("Tomorrow" if di == 1 else d.strftime("%a")),
            "long": d.strftime("%A, %b ") + str(d.day),
            "hi": _round(max(temps)) if temps else None,
            "lo": _round(min(temps)) if temps else None,
            "summary": (narr.get("day") or narr.get("night") or {}).get("short"),
            "narrative": narr,
            "sun": sun_out, "daylength": daylen, "minutes": day_minutes,
            "now_m": (now - d0).total_seconds() / 60.0 if d0 <= now < d1 else None,
            "windows": win_out,
            "wake_m": wake_m, "sleep_m": sleep_m,
            "work_spans": [{"m0": a, "m1": b} for a, b in work_spans],
            "slices": [_slice_out(s, zone) for s in slices],
            "hours": rows,
        })

    try:
        week = weathertab.build_week(hours, gp, periods, zone, lat, lon, now)
        if week:
            for wd in week["days"]:
                moved = stab.get(datetime.strptime(wd["date"], "%Y-%m-%d").date()) or []
                wd["changes"] = {"since": stab_since, "items": moved} if moved else None
            week["rain"] = forecastcheck.rain_outlook(hours, zone, now.replace(minute=0, second=0, microsecond=0))
            week["stability_since"] = stab_since
            week["office"] = p.get("cwa") or p.get("gridId")
            week["today"] = today_summary(client, hours, zone, now, station, latest_obs, wake_hm, sleep_hm)
    except Exception as e:  # never let the Weather tab break the Ride tab
        client.errors.append("weather tab: %s" % e)
        week = None

    best_day = None
    for i, dd in enumerate(days):
        if dd["windows"]:
            w = dd["windows"][0]
            if best_day is None or w["score"] > best_day["score"]:
                best_day = {"index": i, "label": dd["label"], "long": dd["long"],
                            "start": w["start"], "end": w["end"], "score": w["score"]}

    upd = parse_iso(gp.get("updateTime"))
    for a in alerts:
        a.pop("start_utc"), a.pop("end_utc")
    return {
        "location": {"lat": lat, "lon": lon, "place": place or settings.get("label") or "",
                     "label": settings.get("label") or place, "office": p.get("gridId"),
                     "grid": "%s,%s" % (p.get("gridX"), p.get("gridY")),
                     "tz": zone.name, "station": station},
        "updated": ("%s %s" % (zone.local(upd).strftime("%a"), fmt_time(zone.local(upd)))) if upd else None,
        "fetched_min_ago": max(0, int((now.timestamp() - grid_fetched) // 60)),
        "stale": sorted(client.stale),
        "errors": client.errors[:6],
        "now": now_card,
        "alerts": alerts,
        "week": week,
        "best_day": best_day,
        "stability_since": stab_since,
        "clothing_info": {"pace": pace, "feel": feel, "offset": cl_offset,
                          "learning": settings.get("_clothing_learning")},
        "refreshing": sorted(client.due),
        "routes": settings.get("routes") or [],
        "route": route,
        "advisory_penalty": int(round((1.0 - adv_keep) * 100)),
        "deadline": deadline_name,
        "ride_minutes": ride,
        "min_score": int(min_score),
        "waking_only": waking_only,
        "work": {
            "enabled": work_on, "days": sorted(work_days),
            "penalty": int(round((1.0 - work_keep) * 100)),
            "start": fmt_time(datetime(2000, 1, 1, *work_hm[0])) if work_hm[0] != (24, 0) else "12:00 AM",
            "end": fmt_time(datetime(2000, 1, 1, *work_hm[1])) if work_hm[1] != (24, 0) else "12:00 AM",
            "lunch": ("%s – %s" % (fmt_time(datetime(2000, 1, 1, *lunch_hm[0])), fmt_time(datetime(2000, 1, 1, *lunch_hm[1])))) if lunch_on else None,
        },
        "wake_time": fmt_time(datetime(2000, 1, 1, wake_hm[0], wake_hm[1])),
        "sleep_time": "12:00 AM" if sleep_hm == (24, 0) else fmt_time(datetime(2000, 1, 1, sleep_hm[0], sleep_hm[1])),
        "temp_basis": basis,
        "limits": {k: t[k] for k in scoring.USER_LIMITS},
        "table_interval": 15 if int(settings.get("table_interval") or 60) == 15 else 60,
        "days": days,
    }
