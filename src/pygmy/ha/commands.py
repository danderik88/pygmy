"""Parse the commands Home Assistant sends over MQTT; anything else is ignored."""

from .const import FANS, OPTIONS, READABLE_SLOTS, SPEEDS

def parse_ams_command(topic, payload, ams_location):
    """(alias, action, value) for a command on a serial-keyed AMS unit, resolving where the serial is now."""
    parts = topic.split("/")
    if len(parts) != 5 or parts[0] != "pygmy" or parts[1] != "ams" or parts[3] != "cmd":
        return None
    loc = ams_location.get(parts[2])
    if loc is None:
        return None
    action = parts[4]
    text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)
    if action.startswith("read_") and action[5:] in "1234" and text == "PRESS":
        slot = f"{loc['letter']}{action[5:]}"
        return (loc["alias"], f"read_{slot}".lower(), slot)
    if action in ("dry_temp", "dry_hours"):
        try:
            value = int(float(text))
        except (ValueError, OverflowError):
            return None
        return (loc["alias"], action, (parts[2], loc["letter"], value))
    if action in ("dry_start", "dry_stop") and text == "PRESS":
        return (loc["alias"], action, (parts[2], loc["letter"]))
    return None


def parse_command(topic, payload, aliases):
    """(alias, action, value) for a valid HA command, else None. Anything else is ignored."""
    parts = topic.split("/")
    if len(parts) != 4 or parts[0] != "pygmy" or parts[2] != "cmd" or parts[1] not in aliases:
        return None
    alias, action = parts[1], parts[3]
    text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else str(payload)
    if action == "light" or action.startswith("light_"):
        return (alias, action, text == "ON") if text in ("ON", "OFF") else None
    if action == "plate_detection":
        return (alias, action, text == "ON") if text in ("ON", "OFF") else None
    if action == "speed":
        return (alias, action, SPEEDS.index(text) + 1) if text in SPEEDS else None
    if action in FANS:
        try:
            value = int(float(text))
        except (ValueError, OverflowError):
            return None
        return (alias, action, value) if 0 <= value <= 100 else None
    if action.startswith("opt_"):
        return (alias, action, text == "ON") if action[4:] in OPTIONS and text in ("ON", "OFF") else None
    if action.startswith("read_"):
        return (alias, action, action[5:].upper()) if action[5:] in READABLE_SLOTS and text == "PRESS" else None
    if action in ("pause", "resume", "stop", "plate_cleared", "clear_errors", "dismiss_spaghetti"):
        return (alias, action, None) if text == "PRESS" else None
    return None
