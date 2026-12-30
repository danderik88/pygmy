"""Accessory views that need no server state: the kinds, drying presets, the heater view and the dryer fill/suggest helpers (pure)."""
import onboard


KINDS = {"heater": ("climate", "controller"), "fan": ("fan",), "light": ("light",), "switch": ("switch",), "dryer": ("dryer",), "power": ("switch",)}


# Copy of HA automation haibos_v2_ams_profile (variables.profiles); keep both aligned.
DRY_PROFILES = (  # (filament, °C, hours, target RH %), first substring match wins
    ("PLA", 55, 6, 35), ("PETG", 65, 12, 30), ("ABS", 65, 4, 30), ("ASA", 65, 4, 25),
    ("HIPS", 60, 4, 25), ("PA", 70, 12, 25), ("NYLON", 70, 12, 25), ("TPU", 55, 8, 30),
)


ACC_PRESETS = (40, 50, 60)


def heater_view(state):
    """One normalized {current, target, min, max, presets, heating} from a climate state or a controller's heater block."""
    state = state or {}
    block = state.get("heater")
    if block is not None:
        view = {"current": block.get("temp"), "target": block.get("target"), "min": block.get("min"),
                "max": block.get("max"), "heating": bool(block.get("heating"))}
        names = [p for p in block.get("presets") or [] if isinstance(p, str)]
    else:
        attrs = state.get("attributes") or {}
        view = {"current": attrs.get("current_temperature"), "target": attrs.get("temperature"),
                "min": attrs.get("min_temp"), "max": attrs.get("max_temp"),
                "heating": state.get("state") not in (None, "off", "unavailable", "unknown")}
        names = []
    low, high = view["min"], view["max"]
    clamped = [min(max(p, low if low is not None else p), high if high is not None else p) for p in ACC_PRESETS]
    view["presets"] = names or list(dict.fromkeys(clamped))
    return view


def dry_profile(material):
    """(filament, °C, hours, RH %) for a loaded filament type, or None when it is not in DRY_PROFILES."""
    text = str(material or "").upper()
    return next((p for p in DRY_PROFILES if p[0] in text), None)


def dryer_suggest(materials, low, high, where=""):
    """{temp, hours, rh, why} for the loaded filaments (lowest-temperature profile wins), or None when unknown or empty."""
    profiles = [dry_profile(m) for m in materials]
    if not profiles or None in profiles:
        return None
    names = [p[0] for p in DRY_PROFILES if p in profiles]
    best = min(profiles, key=lambda p: (p[1], DRY_PROFILES.index(p)))
    temp = best[1]
    if low is not None:
        temp = max(temp, low)
    if high is not None:
        temp = min(temp, high)
    if len(names) == 1:
        why = f"{names[0]} in {where}" if where else names[0]
    else:
        why = f"Mixed {', '.join(names[:-1])} and {names[-1]}: dried at the {best[0]} temperature"
    return {"temp": temp, "hours": best[2], "rh": best[3], "why": why}


def _left_text(seconds):
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    hours, minutes = divmod(max(1, round(seconds / 60)), 60)
    if not hours:
        return f"{minutes} min left"
    return f"{hours} h left" if not minutes else f"{hours} h {minutes} left"


def dryer_text(bays):
    if len(bays) == 1:
        return bays[0]["text"]
    count = sum(1 for b in bays if b["drying"])
    return f"{count} of {len(bays)} bays drying" if count else "Off"


def ams_slots_of(raw, letter):
    """The slots of one AMS unit (by letter) in a printer's raw status, or None when it is not there."""
    for unit in onboard.ams_units((raw or {}).get("ams"), None, (raw or {}).get("ams_exist_bits")):
        if unit["unit"] == letter:
            return unit["slots"]
    return None


def dryer_per_bay(bays):
    """True for a dryer with several bays, or whose only reported bay is not bay 1 (a bay went missing)."""
    return len(bays) > 1 or bool(bays and bays[0]["bay"] != 1)


def dryer_bay_source(slots, bay, per_bay, letter):
    """(loaded filament types, slot name or None, where text) that bay N of a dryer feeds."""
    if per_bay:
        slot = slots[bay - 1] if 0 < bay <= len(slots) else None
        return ([slot["material"]] if slot and not slot["empty"] else []), (slot or {}).get("slot"), f"AMS {letter} slot {bay}"
    return [s["material"] for s in slots if not s["empty"]], None, f"AMS {letter}"


def dryer_fill(acc, bays, raw):
    """Add each bay's slot and drying suggestion from the AMS unit the dryer feeds."""
    slots = ams_slots_of(raw, acc["ams"]) if acc.get("ams") else None
    if slots is None:
        return
    for b in bays:
        mats, slot, where = dryer_bay_source(slots, b["bay"], dryer_per_bay(bays), acc["ams"])
        b["slot"] = slot
        b["suggest"] = dryer_suggest(mats, b["min"], b["max"], where)


ACC_ACTIONS = {"heater": ("heat", "off", "preset"), "fan": ("on", "off", "speed"), "light": ("on", "off"), "switch": ("on", "off"), "power": ("on", "off"),
               "dryer": ("dry", "off")}


def _is_number(value):
    return type(value) in (int, float)
