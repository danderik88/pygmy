"""Chamber heater through Home Assistant: read, setpoint/preset, automatic mode with confirmation."""
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from pygmy import server  # noqa: E402

ha_heater = server.ha_heater  # the module object server.py uses, so patches and exceptions match

P = "controller_camera_p1s"
STATES = {
    f"sensor.{P}_temperatura_camera": ("18.9", {}),
    f"sensor.{P}_umidita_camera": ("38.5", {}),
    f"switch.{P}_resistenza_riscaldatore": ("off", {}),
    f"switch.{P}_ventola_riscaldatore": ("off", {}),
    f"switch.{P}_controllo_automatico_camera": ("off", {}),
    f"number.{P}_setpoint_temperatura_camera": ("60.0", {"min": 50, "max": 90}),
    f"number.{P}_isteresi_temperatura": ("2.0", {}),
    f"select.{P}_preset_temperatura_camera": ("60", {"options": ["60", "65", "70"]}),
}


class FakeHA:
    """Stands in for urlopen: serves STATES and records service calls."""

    def __init__(self, states=None, fail=None):
        self.states = dict(states or STATES)
        self.calls = []
        self.fail = fail

    def __call__(self, req, timeout=None):
        if self.fail:
            raise self.fail
        path = req.full_url.split("://", 1)[1].split("/", 1)[1]
        assert req.get_header("Authorization") == "Bearer tok"
        if req.data is None:
            state, attrs = self.states[path.removeprefix("api/states/")]
            return io.BytesIO(json.dumps({"state": state, "attributes": attrs}).encode())
        self.calls.append((path, json.loads(req.data)))
        return io.BytesIO(b"[]")


def heater(fake):
    return ha_heater.HaHeater("http://ha:8123/", "tok", {"p1s": P}, opener=fake)


class Link(unittest.TestCase):
    def test_parse_pairs(self):
        self.assertEqual(ha_heater.parse_pairs("p1s=a, x=b,bad,=c"), {"p1s": "a", "x": "b"})

    def test_read(self):
        got = heater(FakeHA()).read("p1s")
        self.assertEqual((got["online"], got["temperature"], got["humidity"]), (True, 18.9, 38.5))
        self.assertEqual((got["heater"], got["fan"], got["auto"]), (False, False, False))
        self.assertEqual((got["setpoint"], got["setpoint_range"], got["preset"], got["presets"]),
                         (60.0, [50, 90], "60", ["60", "65", "70"]))

    def test_offline_device(self):
        states = {**STATES, f"sensor.{P}_temperatura_camera": ("unavailable", {})}
        got = heater(FakeHA(states)).read("p1s")
        self.assertFalse(got["online"])
        self.assertIsNone(got["temperature"])
        self.assertIsNone(got["heater"])

    def test_setpoint_checked_against_the_controller_range(self):
        fake = FakeHA()
        link = heater(fake)
        link.set_setpoint("p1s", 70)
        self.assertEqual(fake.calls, [("api/services/number/set_value",
                                       {"entity_id": f"number.{P}_setpoint_temperatura_camera", "value": 70})])
        for bad in (49, 91, "hot"):
            with self.assertRaises(ha_heater.HeaterError):
                link.set_setpoint("p1s", bad)
        self.assertEqual(len(fake.calls), 1)

    def test_preset_must_be_offered(self):
        fake = FakeHA()
        heater(fake).set_preset("p1s", 65)
        self.assertEqual(fake.calls[0][1]["option"], "65")
        with self.assertRaises(ha_heater.HeaterError):
            heater(fake).set_preset("p1s", "99")

    def test_auto_switch(self):
        fake = FakeHA()
        heater(fake).set_auto("p1s", True)
        heater(fake).set_auto("p1s", False)
        self.assertEqual([c[0] for c in fake.calls], ["api/services/switch/turn_on", "api/services/switch/turn_off"])
        self.assertTrue(all(c[1]["entity_id"] == f"switch.{P}_controllo_automatico_camera" for c in fake.calls))

    def test_unreachable_and_refused(self):
        with self.assertRaisesRegex(ha_heater.HeaterError, "unreachable"):
            heater(FakeHA(fail=urllib.error.URLError("down"))).read("p1s")
        err = urllib.error.HTTPError("u", 401, "no", {}, None)
        with self.assertRaisesRegex(ha_heater.HeaterError, "401"):
            heater(FakeHA(fail=err)).read("p1s")

    def test_from_env(self):
        self.assertIsNone(ha_heater.from_env({"PYGMY_HA_URL": "http://x"}))
        link = ha_heater.from_env({"PYGMY_HA_URL": "http://x", "PYGMY_HA_TOKEN": "t", "PYGMY_HA_HEATER": "p1s=pre",
                                   "PYGMY_HA_HEATER_SUFFIXES": '{"fan": "switch.{p}_fan"}'})
        self.assertEqual(link.entity("p1s", "fan"), "switch.pre_fan")
        self.assertEqual(link.entity("p1s", "heater"), "switch.pre_resistenza_riscaldatore")


class Tools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        server.CFG.update(printers={"p1s": 1, "a1": 2}, tokens={}, control=True, profiles=self.tmp.name)
        server.open_db(str(Path(self.tmp.name) / "state.db"))
        self.fake = FakeHA()
        self.orig = ha_heater.from_env
        ha_heater.from_env = lambda env: heater(self.fake)

    def tearDown(self):
        ha_heater.from_env = self.orig
        server.DB.close()
        server.CFG.pop("control", None)
        self.tmp.cleanup()

    def out(self, reply):
        return json.loads(reply[0]["text"])

    def test_registered(self):
        for name in ("chamber_heater", "set_chamber_heater", "prepare_chamber_auto", "confirm_chamber_auto"):
            self.assertIn(name, server.TOOLS)

    def test_status_tool(self):
        self.assertEqual(self.out(server.tool_chamber_heater({"printer": "p1s"}))["temperature"], 18.9)

    def test_printer_without_a_heater(self):
        with self.assertRaisesRegex(server.ToolError, "No chamber heater"):
            server.tool_chamber_heater({"printer": "a1"})

    def test_not_configured(self):
        ha_heater.from_env = lambda env: None
        with self.assertRaisesRegex(server.ToolError, "PYGMY_HA_HEATER"):
            server.tool_chamber_heater({"printer": "p1s"})

    def test_set_setpoint_preset_and_auto_off(self):
        server.tool_set_chamber_heater({"printer": "p1s", "setpoint": 65, "preset": "65", "auto": False})
        self.assertEqual([c[0] for c in self.fake.calls],
                         ["api/services/number/set_value", "api/services/select/select_option",
                          "api/services/switch/turn_off"])

    def test_nothing_to_set(self):
        with self.assertRaisesRegex(server.ToolError, "setpoint"):
            server.tool_set_chamber_heater({"printer": "p1s"})

    def test_auto_on_is_refused_without_confirmation(self):
        with self.assertRaisesRegex(server.ToolError, "prepare_chamber_auto"):
            server.tool_set_chamber_heater({"printer": "p1s", "auto": True})
        self.assertEqual(self.fake.calls, [])

    def test_auto_on_prepare_then_confirm(self):
        prepared = self.out(server.tool_prepare_chamber_auto({"printer": "p1s"}))
        self.assertIn("60", prepared["summary"])
        self.assertEqual(self.fake.calls, [])
        server.tool_confirm_chamber_auto({"printer": "p1s", "token": prepared["confirm_token"]})
        self.assertEqual(self.fake.calls[0][0], "api/services/switch/turn_on")
        with self.assertRaisesRegex(server.ToolError, "Token"):  # one use
            server.tool_confirm_chamber_auto({"printer": "p1s", "token": prepared["confirm_token"]})

    def test_token_is_not_valid_for_another_printer(self):
        prepared = self.out(server.tool_prepare_chamber_auto({"printer": "p1s"}))
        with self.assertRaises(server.ToolError):
            server.tool_confirm_chamber_auto({"printer": "a1", "token": prepared["confirm_token"]})

    def test_prepare_refused_when_the_controller_is_offline(self):
        self.fake.states[f"sensor.{P}_temperatura_camera"] = ("unavailable", {})
        with self.assertRaisesRegex(server.ToolError, "offline"):
            server.tool_prepare_chamber_auto({"printer": "p1s"})


PAGE = (ROOT / "src" / "pygmy" / "app.html").read_text()


class Page(unittest.TestCase):
    def test_tile_is_hidden_until_the_printer_has_a_heater(self):
        self.assertIn('id="heatbtn" hidden', PAGE)
        self.assertIn('rpc("chamber_heater"', PAGE)
        self.assertIn("No chamber heater", PAGE)  # polling stops for printers without one

    def test_automatic_mode_on_asks_first(self):
        self.assertIn('rpc("prepare_chamber_auto"', PAGE)
        self.assertRegex(PAGE, r'rpc\("confirm_chamber_auto", \{ token: t')
        self.assertIn('heaterSet({ auto: false }', PAGE)  # off never needs a confirmation

    def test_relays_are_never_switched_from_the_page(self):
        self.assertNotIn("resistenza", PAGE)


if __name__ == "__main__":
    unittest.main()
