"""Chamber heater: an ESPHome controller (relay heater + fan, SHT4x sensor) read and driven through Home Assistant.

The controller lives on the garage LAN and Home Assistant already has it, so Pygmy only needs HA's REST API:
PYGMY_HA_URL, PYGMY_HA_TOKEN (a long-lived token) and PYGMY_HA_HEATER, "alias=entity_prefix" pairs, for example
p1s=controller_camera_p1s. Entity ids are the prefix plus the ESPHome entity name; SUFFIXES lists the ones the
reference firmware (heater/ in the HAOS project) exposes and PYGMY_HA_HEATER_SUFFIXES can override any of them.

The relays are never switched directly: the controller's own automatic mode owns them (fan before heater, cooldown),
and Pygmy only moves the setpoint, the preset and that mode.
"""
import json
import urllib.error
import urllib.request

SUFFIXES = {
    "temperature": "sensor.{p}_temperatura_camera",
    "humidity": "sensor.{p}_umidita_camera",
    "heater": "switch.{p}_resistenza_riscaldatore",
    "fan": "switch.{p}_ventola_riscaldatore",
    "auto": "switch.{p}_controllo_automatico_camera",
    "setpoint": "number.{p}_setpoint_temperatura_camera",
    "hysteresis": "number.{p}_isteresi_temperatura",
    "preset": "select.{p}_preset_temperatura_camera",
}
BAD = ("unavailable", "unknown", "")


class HeaterError(Exception):
    pass


def parse_pairs(text):
    """'p1s=controller_camera_p1s,a1=other' -> {'p1s': 'controller_camera_p1s', ...}"""
    out = {}
    for part in (text or "").split(","):
        if "=" in part:
            alias, prefix = (x.strip() for x in part.split("=", 1))
            if alias and prefix:
                out[alias] = prefix
    return out


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class HaHeater:
    def __init__(self, url, token, prefixes, suffixes=None, opener=urllib.request.urlopen, timeout=6):
        self.url = url.rstrip("/")
        self.token = token
        self.prefixes = dict(prefixes)
        self.suffixes = {**SUFFIXES, **(suffixes or {})}
        self.opener = opener
        self.timeout = timeout

    def has(self, alias):
        return alias in self.prefixes

    def entity(self, alias, key):
        return self.suffixes[key].format(p=self.prefixes[alias])

    def call(self, path, body=None):
        req = urllib.request.Request(
            self.url + path, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with self.opener(req, timeout=self.timeout) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as err:
            raise HeaterError(f"Home Assistant answered {err.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as err:
            raise HeaterError(f"Home Assistant unreachable: {err}") from None

    def state(self, alias, key):
        return self.call("/api/states/" + self.entity(alias, key))

    def read(self, alias):
        """What the controller reports now. `online` is false when the ESPHome device is unavailable."""
        if not self.has(alias):
            raise HeaterError(f"no chamber heater configured for {alias}")
        s = {key: self.state(alias, key) for key in self.suffixes}
        value = lambda key: (s[key] or {}).get("state")  # noqa: E731
        attrs = lambda key: (s[key] or {}).get("attributes") or {}  # noqa: E731
        online = value("temperature") not in BAD
        return {
            "printer": alias,
            "online": online,
            "temperature": number(value("temperature")) if online else None,
            "humidity": number(value("humidity")) if online else None,
            "heater": value("heater") == "on" if online else None,
            "fan": value("fan") == "on" if online else None,
            "auto": value("auto") == "on" if online else None,
            "setpoint": number(value("setpoint")),
            "setpoint_range": [attrs("setpoint").get("min"), attrs("setpoint").get("max")],
            "hysteresis": number(value("hysteresis")),
            "preset": value("preset") if value("preset") not in BAD else None,
            "presets": attrs("preset").get("options") or [],
        }

    def set_setpoint(self, alias, target):
        info = self.state(alias, "setpoint")
        lo, hi = number(info["attributes"].get("min")), number(info["attributes"].get("max"))
        if number(target) is None or (lo is not None and target < lo) or (hi is not None and target > hi):
            raise HeaterError(f"setpoint must be between {lo:g} and {hi:g} C" if lo is not None and hi is not None
                              else "invalid setpoint")
        self.call("/api/services/number/set_value", {"entity_id": self.entity(alias, "setpoint"), "value": target})

    def set_preset(self, alias, option):
        options = self.state(alias, "preset")["attributes"].get("options") or []
        if str(option) not in options:
            raise HeaterError(f"preset must be one of {', '.join(options)}")
        self.call("/api/services/select/select_option", {"entity_id": self.entity(alias, "preset"), "option": str(option)})

    def set_auto(self, alias, on):
        self.call("/api/services/switch/turn_" + ("on" if on else "off"), {"entity_id": self.entity(alias, "auto")})


def from_env(env):
    """HaHeater from the environment, or None when it is not configured."""
    if not (env.get("PYGMY_HA_URL") and env.get("PYGMY_HA_TOKEN") and env.get("PYGMY_HA_HEATER")):
        return None
    try:
        override = json.loads(env["PYGMY_HA_HEATER_SUFFIXES"]) if env.get("PYGMY_HA_HEATER_SUFFIXES") else None
    except ValueError:
        override = None
    return HaHeater(env["PYGMY_HA_URL"], env["PYGMY_HA_TOKEN"], parse_pairs(env["PYGMY_HA_HEATER"]), override)
