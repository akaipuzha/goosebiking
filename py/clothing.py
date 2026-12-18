"""What to wear on a ride, from your own wardrobe.

Each wardrobe item has a zone and a range of *effective* temperatures it is worn
at. Effective temperature starts from the air temperature and is adjusted for
wind, cloud and sun, light, rain, your pace, whether you run cold or warm, and
what your ride log says. Every item whose range covers the effective
temperature is worn, so layering comes from the ranges you set.

Bands and adjustments follow published cycling dress guides (Cycling Weekly's
temperature-by-temperature guide; RoadBikeRider's "Cycling clothes for every
temperature"): cloudy or windy means dressing a band warmer, sunny and calm a
band lighter, harder efforts run warmer. The adjustment sizes are defaults to tune.
"""
import uuid

import sun

ZONES = ["top", "legs", "hands", "head", "feet", "extras"]
ZONE_NAMES = {"top": "Top", "legs": "Legs", "hands": "Hands", "head": "Head and neck",
              "feet": "Feet", "extras": "Extras"}
FLAGS = {
    "rain": "only when rain is likely",
    "sun": "only in sunshine",
    "lowlight": "only in low light or fog",
    "packable": "packable (can be carried)",
}
PACES = {"easy": -5, "steady": 0, "hard": 5}
FEEL = {"cold": -5, "normal": 0, "warm": 5}

# Everyday clothes. Ranges are effective °F and meant to be edited.
STARTER = [
    ("T-shirt", "top", 50, 120, []),
    ("Long-sleeve shirt", "top", 35, 62, []),
    ("Thermal base layer", "top", -30, 40, []),
    ("Fleece", "top", 28, 52, []),
    ("Windbreaker", "top", 45, 64, ["packable"]),
    ("Warm jacket", "top", -30, 42, []),
    ("Rain jacket", "top", -30, 85, ["rain", "packable"]),
    ("Shorts", "legs", 63, 120, []),
    ("Long pants", "legs", -30, 62, []),
    ("Thermal leggings", "legs", -30, 38, []),
    ("Light gloves", "hands", 40, 55, ["packable"]),
    ("Warm gloves", "hands", -30, 39, []),
    ("Ear band", "head", 35, 50, ["packable"]),
    ("Warm hat", "head", -30, 34, []),
    ("Neck gaiter", "head", -30, 42, ["packable"]),
    ("Regular socks", "feet", 50, 120, []),
    ("Wool socks", "feet", -30, 49, []),
    ("Sunglasses", "extras", -30, 120, []),
    ("Sunscreen", "extras", 55, 120, ["sun"]),
    ("Reflective vest or bright layer", "extras", -30, 120, ["lowlight"]),
    ("Extra water bottle", "extras", 82, 120, []),
]


def starter_wardrobe():
    return [{"id": "s%02d" % i, "name": n, "zone": z, "lo": lo, "hi": hi, "flags": list(f)}
            for i, (n, z, lo, hi, f) in enumerate(STARTER)]


def clean_wardrobe(items):
    """Validate a wardrobe from Settings. Raises ValueError with a readable message."""
    if not isinstance(items, list):
        raise ValueError("Wardrobe must be a list")
    if len(items) > 60:
        raise ValueError("Up to 60 wardrobe items")
    out, seen = [], set()
    for it in items:
        name = str(it.get("name") or "").strip()[:40]
        if not name:
            raise ValueError("Every wardrobe item needs a name")
        zone = it.get("zone")
        if zone not in ZONES:
            raise ValueError("%s: pick a zone" % name)
        try:
            lo, hi = float(it.get("lo")), float(it.get("hi"))
        except (TypeError, ValueError):
            raise ValueError("%s: temperatures must be numbers" % name)
        if not (-40 <= lo < hi <= 130):
            raise ValueError("%s: 'from' must be lower than 'to', both between -40 and 130°F" % name)
        flags = sorted(set(f for f in (it.get("flags") or []) if f in FLAGS))
        iid = str(it.get("id") or "")[:20] or uuid.uuid4().hex[:8]
        while iid in seen:
            iid = uuid.uuid4().hex[:8]
        seen.add(iid)
        out.append({"id": iid, "name": name, "zone": zone, "lo": round(lo), "hi": round(hi), "flags": flags})
    return out


def learned_offset(feedback):
    """feedback: newest-first list of 'cold' / 'right' / 'warm' from the ride log.

    Each net 'too cold' among the last 10 answers makes suggestions 2°F warmer
    (and the reverse), capped at 8°F either way. Returns (offset °F, counts).
    """
    recent = [f for f in feedback if f in ("cold", "right", "warm")][:10]
    cold, warm = recent.count("cold"), recent.count("warm")
    off = max(-8, min(8, 2 * (warm - cold)))
    return off, {"cold": cold, "right": recent.count("right"), "warm": warm, "n": len(recent)}


def _adjust(w, t_utc, period, lat, lon, base):
    """Effective temperature for one moment and the reasons, as [(label, delta)]."""
    parts = []
    wind, gust, sky = w.get("wind_mph") or 0, w.get("gust_mph") or 0, w.get("sky")
    if wind >= 20 or gust >= 25:
        parts.append(("wind %d mph" % round(wind), -8))
    elif wind >= 12:
        parts.append(("wind %d mph" % round(wind), -5))
    sunny = False
    if sky is not None and sky >= 70:
        parts.append(("overcast", -3))
    elif sky is not None and sky <= 30 and period == "day" and sun.elevation(t_utc, lat, lon) >= 20:
        parts.append(("sunny", 5))
        sunny = True
    if period != "day":
        parts.append(("low light", -3))
    wet = (w.get("pop") or 0) >= 40 or (w.get("qpf_mm") or 0) > 0.1
    if wet:
        parts.append(("wet", -3))
    eff = round(w["temp_f"]) + base + sum(d for _, d in parts)  # rounded so the stated parts add up
    return eff, parts, sunny, wet


def suggest(slices, wardrobe, lat, lon, pace="steady", feel="normal", offset=0, fmt=None):
    """Suggestion for a ride over consecutive 15-minute slices.

    slices: [{"t": utc datetime, "p": light period, "wx": weather dict}], in order.
    fmt: function(utc datetime) -> "4:15 PM" for put-on / take-off times.
    """
    pts = [s for s in slices if s.get("wx") and s["wx"].get("temp_f") is not None]
    if not pts:
        return None
    base = PACES.get(pace, 0) + FEEL.get(feel, 0) + offset
    steps = []
    for s in pts:
        eff, parts, sunny, wet = _adjust(s["wx"], s["t"], s["p"], lat, lon, base)
        steps.append({"t": s["t"], "eff": eff, "parts": parts, "sunny": sunny, "wet": wet,
                      "low": s["p"] != "day" or (s["wx"].get("vis_m") or 99999) < 1609})
    any_wet = any(st["wet"] for st in steps)
    any_sun = any(st["sunny"] for st in steps)
    any_low = any(st["low"] for st in steps)

    def in_range(item, st):
        return item["lo"] <= st["eff"] <= item["hi"]

    def needed(item, st):
        f = item.get("flags") or []
        if "rain" in f and not st["wet"]:
            return False
        return in_range(item, st)

    first = steps[0]
    coolest = min(steps, key=lambda st: st["eff"])
    wear, bring, off = [], [], []
    for it in wardrobe:
        f = it.get("flags") or []
        entry = {"name": it["name"], "zone": it["zone"], "packable": "packable" in f}
        if "sun" in f or "lowlight" in f:
            # sunscreen, reflective layer: for the whole ride if the condition comes up at all
            hit = [st for st in steps if (st["sunny"] if "sun" in f else st["low"]) and in_range(it, st)]
            if hit:
                wear.append(entry)
            continue
        if "packable" in f or "rain" in f:
            # can go on or come off during the ride
            at = [st for st in steps if needed(it, st)]
            if not at:
                continue
            if needed(it, first):
                wear.append(entry)
                later = [st for st in steps if not needed(it, st)]
                if len(later) >= 2 and not needed(it, steps[-1]):
                    off.append(dict(entry, when=fmt(later[0]["t"]) if fmt else None))
            else:
                bring.append(dict(entry, when=fmt(at[0]["t"]) if fmt else None))
            continue
        # everything else stays on the whole ride: dress for its coolest part
        if needed(it, coolest):
            wear.append(dict(entry, _lo=it["lo"]))

    # a packable glove or sock layer is redundant under a warmer one worn all ride
    whole = {w["zone"]: w for w in wear if "_lo" in w and w["zone"] in ("hands", "feet")}
    lo_of = {it["name"]: it["lo"] for it in wardrobe}
    def redundant(e):
        z = whole.get(e["zone"])
        return z is not None and e["packable"] and z["_lo"] < lo_of.get(e["name"], 999)
    wear = [w for w in wear if not redundant(w)]
    off = [o for o in off if not redundant(o)]
    bring = [b for b in bring if not redundant(b)]
    for w in wear:
        w.pop("_lo", None)

    gaps = []
    for z in ("top", "legs", "feet", "hands", "head"):
        if z in ("hands", "head") and coolest["eff"] >= 50:
            continue  # bare hands and head are normal in mild weather
        if not any(w["zone"] == z for w in wear + bring):
            gaps.append(z)

    effs = [st["eff"] for st in steps]
    air = [s["wx"]["temp_f"] for s in pts]
    reasons = []
    if pace != "steady":
        reasons.append(("%s pace" % pace, PACES.get(pace, 0)))
    if feel != "normal":
        reasons.append(("you run %s" % feel, FEEL.get(feel, 0)))
    if offset:
        reasons.append(("ride-log feedback", offset))
    return {
        "eff_start": round(first["eff"]), "eff_lo": round(min(effs)), "eff_hi": round(max(effs)),
        "air_start": round(air[0]), "air_lo": round(min(air)), "air_hi": round(max(air)),
        "conditions": [{"label": l, "delta": d} for l, d in first["parts"]],
        "personal": [{"label": l, "delta": d} for l, d in reasons],
        "wear": wear, "bring": bring, "off": off, "gaps": gaps,
        "eff_coolest": round(coolest["eff"]),
        "coolest_when": fmt(coolest["t"]) if fmt and coolest is not first else None,
        "warm_start": first["eff"] - coolest["eff"] >= 8,
        "wet": any_wet, "sunny": any_sun, "low_light": any_low,
    }


def summary_text(sug):
    """One-paragraph plain text for a calendar event or a tooltip."""
    if not sug:
        return ""
    lines = []
    if sug["wear"]:
        lines.append("Wear: " + ", ".join(w["name"] for w in sug["wear"]) + ".")
    if sug["bring"]:
        lines.append("Bring: " + ", ".join(
            b["name"] + (" (from about %s)" % b["when"] if b.get("when") else "") for b in sug["bring"]) + ".")
    if sug["off"]:
        lines.append("Likely to take off: " + ", ".join(
            o["name"] + (" around %s" % o["when"] if o.get("when") else "") for o in sug["off"]) + ".")
    if sug["gaps"]:
        lines.append("Nothing in your wardrobe covers: " + ", ".join(ZONE_NAMES[z].lower() for z in sug["gaps"])
                     + " at %d°F." % sug["eff_coolest"])
    if sug.get("warm_start"):
        lines.append("Dressed for the coolest part (%d°F%s), so expect to be warm at the start."
                     % (sug["eff_coolest"], " around %s" % sug["coolest_when"] if sug.get("coolest_when") else ""))
    lines.append(reason_text(sug))
    return "\n".join(lines)


def reason_text(sug):
    bits = ["%d°F air" % sug["air_start"]]
    for c in sug["conditions"] + sug["personal"]:
        bits.append("%s %+d" % (c["label"], c["delta"]))
    if sug["eff_hi"] - sug["eff_lo"] >= 6:
        return "Feels like %d°F at the start (%s), %d–%d°F over the ride." % (
            sug["eff_start"], ", ".join(bits), sug["eff_lo"], sug["eff_hi"])
    return "Dressed for %d°F (%s)." % (sug["eff_start"], ", ".join(bits))
