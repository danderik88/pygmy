"""Names and limits shared by the Home Assistant modules."""
import re

AVAILABILITY = "pygmy/availability"
DISCOVERY = "homeassistant"
SPEEDS = ("silent", "standard", "sport", "ludicrous")
OPTIONS = ("auto_recovery", "sound_enable", "filament_tangle_detect", "pygmy_spaghetti", "pygmy_spaghetti_pause")
FANS = ("fan_part", "fan_aux", "fan_chamber")
READABLE_SLOTS = frozenset(f"{unit}{n}" for unit in "abcd" for n in "1234")
# AMS units with a heater: the highest drying temperature each one accepts.
DRY_MODELS = {"AMS 2 Pro": 65, "AMS HT": 85}
DRY_DEFAULT = {"temp": 55, "hours": 8}
DRY_CONTROLS = (("number", "dry_temp"), ("number", "dry_hours"), ("button", "dry_start"), ("button", "dry_stop"))
# Spec §8.6: HA may control the printer, never start a print.
HA_ACTIONS = ("pause", "resume", "stop", "light", "plate_cleared", "speed", *FANS,
              *(f"opt_{key}" for key in OPTIONS), "clear_errors", "dismiss_spaghetti", "plate_detection")


def light_slug(name):
    """A light name as an MQTT/entity suffix: chamber_light, output_pin caselight -> output_pin_caselight."""
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")


def light_config_topic(alias, slug=None):
    return f"{DISCOVERY}/light/pygmy_{alias}/light{'_' + slug if slug else ''}/config"
