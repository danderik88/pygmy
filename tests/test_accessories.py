"""Printer accessories relayed through the Home Assistant integration: store, protocol, app tools, status."""
import json
import os
import sqlite3
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import ha_mqtt, server  # noqa: E402

TOKEN = "t" * 40
CLIMATE = {"state": "heat", "name": "Chamber P1S",
           "attributes": {"current_temperature": 38.5, "temperature": 45, "min_temp": 20, "max_temp": 60}}
CONTROLLER = {"state": "on", "name": "Chamber P2",
              "heater": {"temp": 38.5, "target": 45, "heating": True, "min": 20, "max": 60, "presets": ["PLA", "ABS"]}}


def call(tool, **args):
    return json.loads(getattr(server, "APP_TOOLS")[tool][0](args)[0]["text"])


class Fixture(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.db = server.LockedDB(sqlite3.connect(":memory:", check_same_thread=False))
        self.db.executescript(server.SCHEMA)
        acc = server.AccessoryLink(clock=lambda: self.now)
        for patch in (mock.patch.object(server, "DB", self.db),
                      mock.patch.object(server, "ACC", acc),
                      mock.patch.dict(server.CFG, {"printers": {"p1": 1, "p2": 2}, "tokens": {"ha": TOKEN}, "control": False}),
                      mock.patch.object(server, "status_of", lambda args: {}),
                      mock.patch.object(server, "tool_camera_urls", lambda args: [{"text": json.dumps({"rtsp": None})}])):
            patch.start()
            self.addCleanup(patch.stop)
        self.acc = acc
        acc.seen = self.now  # the integration is polling; tests of the unconnected case reset this
        self.bridge = ha_mqtt.HaBridge(None, 1883, None, None, ["p1", "p2"], lambda a: {"state": "IDLE", "connected": True},
                                       mock.Mock(), names={"p1": "One", "p2": "Two"}, shared=server.ha_shared)
        patch = mock.patch.object(server, "HA", self.bridge)
        patch.start()
        self.addCleanup(patch.stop)

    def add(self, printer="p1", kind="heater", entity="climate.test_chamber", **extra):
        args = {"kind": kind, "entity_id": entity, **extra}
        args["printer" if printer != "room" else "room"] = printer if printer != "room" else True
        return call("accessory_add", **args)

    def post(self, states=None, **rest):
        return self.acc.post({"unit": "°C", "states": states or {}, **rest})

    def view(self, acc_id, alias="p1"):
        return next(a for a in server.status_dict({"printer": alias})["accessories"] if a["id"] == acc_id)

    def connected(self):
        server.accessories_down()


class Store(Fixture):
    def test_add_and_list(self):
        heater = self.add()
        fan = self.add("room", "fan", "fan.test_purifier")
        self.assertEqual(server.KINDS["heater"], ("climate", "controller"))
        self.assertEqual(server.accessories_load()[0]["entity_id"], "climate.test_chamber")
        one, two = server.status_dict({"printer": "p1"}), server.status_dict({"printer": "p2"})
        self.assertEqual([a["id"] for a in one["accessories"]], [heater["id"]])
        self.assertEqual(two["accessories"], [])
        self.assertEqual([a["id"] for a in one["room"]], [fan["id"]])
        self.assertEqual([a["id"] for a in two["room"]], [fan["id"]])
        self.assertEqual(one["accessories"][0]["name"], "climate.test_chamber")

    def test_entity_one_owner(self):
        self.add()
        with self.assertRaisesRegex(server.ToolError, "climate.test_chamber is already an accessory of p1"):
            self.add("p2")

    def test_heater_not_room(self):
        with self.assertRaisesRegex(server.ToolError, "chamber heater"):
            self.add("room", "heater", "climate.x")

    def test_rename_remove_and_bad_args(self):
        acc_id = self.add(name="Box")["id"]
        call("accessory_rename", id=acc_id, name="Chamber")
        self.assertEqual(self.view(acc_id)["name"], "Chamber")
        with self.assertRaises(server.ToolError):
            call("accessory_rename", id="nope", name="x")
        with self.assertRaises(server.ToolError):
            self.add("p1", "fan", "light.wrong_domain")
        with self.assertRaises(server.ToolError):
            self.add("nobody", "fan", "fan.x")
        call("accessory_remove", id=acc_id)
        self.assertEqual(server.accessories_load(), [])

    def test_controller_heater_stored_with_device(self):
        self.post(entities={"controller": [{"entity_id": "switch.test_auto", "device_id": "dev1", "name": "Chamber P2"}]})
        item = self.add("p2", "heater", "switch.test_auto")
        self.assertEqual(server.accessories_load()[0]["device_id"], "dev1")
        self.assertEqual(self.view(item["id"], "p2")["name"], "Chamber P2")
        with self.assertRaises(server.ToolError):  # a plain switch is no heater
            self.add("p1", "heater", "switch.other")

    def test_remove_printer_drops_accessories(self):
        self.add()
        self.add("p2", "fan", "fan.test_two")
        self.add("room", "light", "light.test_lab")
        self.post({"climate.test_chamber": CLIMATE})
        store = {"p1": {}}
        with mock.patch.object(server, "app_added", lambda alias: store), mock.patch.object(server.onboard, "save_store"), \
                mock.patch.object(server, "drop_link"), mock.patch.object(server.go2rtc, "remove_stream"), \
                mock.patch.object(server, "fingerprint_dir", lambda: ROOT / "nowhere"), \
                mock.patch.object(server, "store_path", lambda: ROOT / "nowhere.json"):
            server.tool_remove_printer({"printer": "p1"})
        self.assertEqual({a["printer"] for a in server.accessories_load()}, {"p2", "room"})
        self.assertNotIn("climate.test_chamber", self.acc.states)


class Power(Fixture):
    def test_power_added_per_printer(self):
        acc = self.add("p1", "power", "switch.test_relay")
        self.assertEqual(acc["kind"], "power")
        self.assertEqual(server.KINDS["power"], ("switch",))
        self.assertEqual(server.ACC_ACTIONS["power"], ("on", "off"))

    def test_power_rejected_for_room(self):
        with self.assertRaisesRegex(server.ToolError, "printer"):
            self.add("room", "power", "switch.test_relay")

    def test_second_power_for_same_printer_rejected(self):
        self.add("p1", "power", "switch.test_relay")
        with self.assertRaisesRegex(server.ToolError, "already has a power"):
            self.add("p1", "power", "switch.test_other")
        self.add("p2", "power", "switch.test_other")

    def test_power_state_on_off_unknown(self):
        acc_id = self.add("p1", "power", "switch.test_relay")["id"]
        self.assertEqual(server.power_state("p2"), "unknown")
        self.assertEqual(server.power_state("p1"), "unknown")
        for raw, want, text in (("on", "on", "On"), ("off", "off", "Off"), ("unavailable", "unknown", "Unavailable")):
            self.post({"switch.test_relay": {"state": raw, "attributes": {}}})
            self.assertEqual(server.power_state("p1"), want)
            self.assertEqual(self.view(acc_id)["text"], text)
        self.post({"switch.test_relay": {"state": "on", "attributes": {}}})
        self.assertEqual(server.power_state("p1"), "on")
        self.now += 100  # the integration stopped polling
        self.assertEqual(server.power_state("p1"), "unknown")

    def test_power_in_printer_info(self):
        self.add("p1", "power", "switch.test_relay")
        self.post({"switch.test_relay": {"state": "off", "attributes": {}}})
        with mock.patch.object(server, "read_status", lambda alias: {}):
            info = json.loads(server.tool_printer_info({"printer": "p1"})[0]["text"])
        self.assertEqual(info["power"], "off")

    def test_power_command_on_off_queued(self):
        acc_id = self.add("p1", "power", "switch.test_relay")["id"]
        call("accessory_command", id=acc_id, action="on")
        cmds = server.ha_snapshot(-1)["accessories"]["commands"]
        self.assertEqual([(c["entity_id"], c["action"]) for c in cmds], [("switch.test_relay", "on")])
        with self.assertRaises(server.ToolError):
            call("accessory_command", id=acc_id, action="speed", value=1)


class Protocol(Fixture):
    def test_snapshot_carries_watch(self):
        self.assertNotIn("accessories", server.ha_snapshot(-1))
        self.add()
        self.add("room", "fan", "fan.test_purifier")
        watch = server.ha_snapshot(-1)["accessories"]["watch"]
        self.assertEqual(set(watch), {"climate.test_chamber", "fan.test_purifier"})
        self.assertGreater(self.acc.seen, 0)

    def test_unshared_still_watched(self):
        self.add()
        server.tool_set_ha_share({"printer": "p1", "on": False})
        self.assertIn("climate.test_chamber", server.ha_snapshot(-1)["accessories"]["watch"])
        acc_id = server.accessories_load()[0]["id"]
        call("accessory_command", id=acc_id, action="off")
        self.assertEqual(server.ha_snapshot(-1)["accessories"]["commands"][0]["action"], "off")

    def test_command_delivered_once(self):
        acc_id = self.add()["id"]
        call("accessory_command", id=acc_id, action="heat", value=45)
        first = server.ha_snapshot(-1)["accessories"]["commands"]
        self.assertEqual([(c["entity_id"], c["action"], c["value"]) for c in first], [("climate.test_chamber", "heat", 45)])
        self.assertNotIn("commands", server.ha_snapshot(-1).get("accessories", {}))

    def test_command_expires(self):
        acc_id = self.add()["id"]
        self.connected()
        call("accessory_command", id=acc_id, action="off")
        server.accessories_down()  # delivered, no result comes back
        self.now += 29
        self.assertIsNone(self.view(acc_id)["error"])
        self.now += 2
        self.assertEqual(self.view(acc_id)["error"], "Home Assistant didn't pick up the command in 30 s: nothing was resent")

    def test_undelivered_command_expires_too(self):
        acc_id = self.add()["id"]
        call("accessory_command", id=acc_id, action="off")
        self.now += 31
        self.assertIn("didn't pick up", self.view(acc_id)["error"])
        self.assertNotIn("commands", server.accessories_down() or {})

    def test_result_error_shown(self):
        acc_id = self.add()["id"]
        call("accessory_command", id=acc_id, action="off")
        cmd = server.accessories_down()["commands"][0]
        self.post(results=[{"id": cmd["id"], "error": "boom"}])
        self.assertEqual(self.view(acc_id)["error"], "Home Assistant refused: boom")
        call("accessory_command", id=acc_id, action="heat", value=45)
        self.assertIsNone(self.view(acc_id)["error"])

    def test_post_states_and_text(self):
        acc_id = self.add(name="Box")["id"]
        self.connected()
        self.post({"climate.test_chamber": CLIMATE})
        view = self.view(acc_id)
        self.assertEqual((view["text"], view["current"], view["target"], view["reason"]), ("Heating to 45 °C", 38.5, 45, None))
        self.post({"climate.test_chamber": None})
        self.assertEqual(self.view(acc_id)["reason"], "Box is no longer in Home Assistant")
        self.post({"climate.test_chamber": {"state": "unavailable", "attributes": {}}})
        self.assertEqual(self.view(acc_id)["reason"], "Box is unavailable in Home Assistant")
        self.post({"climate.test_chamber": {"state": "off", "attributes": {"temperature": 45}}})
        self.assertEqual(self.view(acc_id)["text"], "Off")

    def test_other_kinds_text_and_speed(self):
        fan = self.add("p1", "fan", "fan.test_fan")["id"]
        self.post({"fan.test_fan": {"state": "on", "attributes": {"percentage": 40, "supported_features": 1}}})
        view = self.view(fan)
        self.assertEqual((view["text"], view["speed"], view["can_speed"], view["presets"]), ("On", 40, True, []))
        call("accessory_command", id=fan, action="speed", value=70)
        with self.assertRaises(server.ToolError):
            call("accessory_command", id=fan, action="speed", value=101)
        with self.assertRaises(server.ToolError):
            call("accessory_command", id=fan, action="heat", value=40)

    def test_heater_normalized_state(self):
        one = self.add("p1", "heater", "climate.test_chamber")["id"]
        self.post(entities={"controller": [{"entity_id": "switch.test_auto", "device_id": "dev1", "name": "Chamber P2"}]})
        two = self.add("p2", "heater", "switch.test_auto")["id"]
        self.post({"climate.test_chamber": CLIMATE, "switch.test_auto": CONTROLLER})
        a, b = self.view(one), self.view(two, "p2")
        for key in ("text", "current", "target", "min", "max"):
            self.assertEqual(a[key], b[key], key)
        self.assertEqual(b["presets"], ["PLA", "ABS"])
        self.assertEqual(a["presets"], [40, 50, 60])
        self.post({"climate.test_chamber": {**CLIMATE, "attributes": {**CLIMATE["attributes"], "max_temp": 45}}})
        self.assertEqual(self.view(one)["presets"], [40, 45])
        acc = server.ha_snapshot(-1)["accessories"]
        self.assertEqual(acc["watch"], ["climate.test_chamber"])
        self.assertEqual(acc["controllers"], [{"entity_id": "switch.test_auto", "device_id": "dev1"}])

    def test_heat_range(self):
        acc_id = self.add(name="Box")["id"]
        self.post({"climate.test_chamber": CLIMATE})
        with self.assertRaisesRegex(server.ToolError, "Box takes 20–60 °C"):
            call("accessory_command", id=acc_id, action="heat", value=61)
        call("accessory_command", id=acc_id, action="heat", value=60)
        self.post(entities={"controller": [{"entity_id": "switch.test_auto", "device_id": "d", "name": "C"}]})
        two = self.add("p2", "heater", "switch.test_auto", name="Ctl")["id"]
        self.post({"switch.test_auto": CONTROLLER})
        with self.assertRaisesRegex(server.ToolError, "Ctl takes 20–60 °C"):
            call("accessory_command", id=two, action="heat", value=19)
        call("accessory_command", id=two, action="preset", value="ABS")
        with self.assertRaises(server.ToolError):
            call("accessory_command", id=two, action="preset", value="PETG")

    def test_entities_picker(self):
        self.assertEqual(call("accessory_entities", kind="fan"), {"waiting": True})
        self.assertEqual(server.ha_snapshot(-1)["accessories"]["list"], ["fan"])
        self.post(entities={"fan": [{"entity_id": "fan.a", "name": "A"}]})
        self.assertEqual(self.acc.want, set())
        self.assertEqual(call("accessory_entities", kind="fan")["entities"], [{"entity_id": "fan.a", "name": "A"}])
        self.post(entities={"fan": []})
        with self.assertRaisesRegex(server.ToolError, r"Home Assistant has no fan entities \(fan\.\*\)"):
            call("accessory_entities", kind="fan")
        self.assertEqual(call("accessory_entities", kind="heater"), {"waiting": True})
        self.assertEqual(server.ha_snapshot(-1)["accessories"]["list"], ["climate", "controller"])
        self.now += 120  # a stale answer is asked for again
        self.connected()
        self.post(entities={"fan": [{"entity_id": "fan.a", "name": "A"}]})
        self.now += 120
        self.connected()
        self.assertEqual(call("accessory_entities", kind="fan"), {"waiting": True})

    def test_tools_refuse_at_once_when_not_connected(self):
        acc_id = self.add()["id"]
        text = "Home Assistant isn't connected: pair it in Settings"
        for seen in (None, "old"):
            self.acc.seen = None if seen is None else self.now - 16
            for tool, args in (("accessory_command", {"id": acc_id, "action": "off"}), ("accessory_entities", {"kind": "fan"})):
                with self.assertRaisesRegex(server.ToolError, text):
                    call(tool, **args)
            self.assertEqual((self.acc.queue, self.acc.want), ([], set()))
        self.acc.seen = self.now - 15  # exactly 15 s is still connected
        call("accessory_command", id=acc_id, action="off")

    def test_not_connected_reasons(self):
        acc_id = self.add()["id"]
        self.acc.seen = None
        self.assertEqual(self.view(acc_id)["reason"], "Home Assistant isn't connected: pair it in Settings")
        self.connected()
        self.assertEqual(self.view(acc_id)["reason"],
                         "Waiting for Home Assistant: update the Pygmy integration to 0.2.6 if this stays")
        self.acc.states["climate.test_chamber"] = CLIMATE
        self.assertIsNone(self.view(acc_id)["reason"])
        self.now += 16
        self.assertEqual(self.view(acc_id)["reason"], "Home Assistant isn't connected: pair it in Settings")
        self.connected()
        with mock.patch.object(server, "ha_mode", lambda: "mqtt"):
            self.assertIn("set Home Assistant to Integration in Settings", self.view(acc_id)["reason"])
            with self.assertRaisesRegex(server.ToolError, "set Home Assistant to Integration"):
                call("accessory_command", id=acc_id, action="off")


class Http(Fixture):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PYGMY_HA_MQTT_HOST", None)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def send(self, body, token=TOKEN):
        req = urllib.request.Request(self.base + "/ha/accessories", data=json.dumps(body).encode())
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read() or b"null")

    def test_post_auth_and_mode(self):
        acc_id = self.add()["id"]
        self.assertEqual(self.send({"states": {}}, token=None)[0], 401)
        code, data = self.send({"unit": "°C", "states": {"climate.test_chamber": CLIMATE}})
        self.assertEqual((code, data), (200, {"ok": True}))
        self.assertEqual(self.view(acc_id)["current"], 38.5)
        self.assertEqual(self.send({"states": 5})[0], 400)
        self.assertIn("states", self.send({"states": 5})[1]["error"])
        with mock.patch.object(server, "ha_mode", lambda: "mqtt"):
            code, data = self.send({"states": {}})
            self.assertEqual((code, data["error"]), (503, "Home Assistant is set to MQTT in Pygmy settings"))


class Mirror(Fixture):
    """Each printer accessory is a sensor on that printer's Home Assistant device."""

    def setUp(self):
        super().setUp()
        self.bridge.accessories = lambda alias: [a for a in server.accessories_load() if a["printer"] == alias]

    def topic(self, acc_id, alias="p1"):
        return f"homeassistant/sensor/pygmy_{alias}/acc_{acc_id}/config"

    def test_mirror_config(self):
        acc = [{"id": "ab12", "name": "Chamber heater"}]
        found = {t: c for t, c in ha_mqtt.discovery("p1", "One", accessories=acc)}
        cfg = found["homeassistant/sensor/pygmy_p1/acc_ab12/config"]
        self.assertEqual(cfg["unique_id"], "pygmy_p1_acc_ab12")
        self.assertEqual(cfg["name"], "Chamber heater")
        self.assertEqual(cfg["device"]["identifiers"], ["pygmy_p1"])
        self.assertIn(".get('ab12')", cfg["value_template"])
        self.assertIn("or 'unknown'", cfg["value_template"])
        self.assertIn(".get('ab12')", cfg["json_attributes_template"])
        self.assertEqual(cfg["json_attributes_topic"], "pygmy/p1/state")
        flat = ha_mqtt.flat_state({"accessories": [{"id": "ab12", "state": "heat", "entity_id": "climate.test_chamber",
                                                    "current": 38.5, "target": 45, "kind": "heater"}]})
        self.assertEqual(flat["accessories"], {"ab12": {"state": "heat", "entity_id": "climate.test_chamber",
                                                         "current_temperature": 38.5, "temperature": 45}})

    def test_add_publishes_and_unshare_clears(self):
        acc_id = self.add()["id"]
        snap = server.ha_snapshot(-1)
        cfg = snap["configs"][self.topic(acc_id)]
        self.assertEqual(cfg["unique_id"], f"pygmy_p1_acc_{acc_id}")
        server.tool_set_ha_share({"printer": "p1", "on": False})
        self.assertNotIn(self.topic(acc_id), server.ha_snapshot(-1)["configs"])
        self.assertEqual(self.view(acc_id)["id"], acc_id)  # still usable in the app
        server.tool_set_ha_share({"printer": "p1", "on": True})
        again = server.ha_snapshot(-1)["configs"][self.topic(acc_id)]
        self.assertEqual(again["unique_id"], cfg["unique_id"])

    def test_unshared_printer_gets_no_mirror(self):
        server.tool_set_ha_share({"printer": "p1", "on": False})
        acc_id = self.add()["id"]
        self.assertNotIn(self.topic(acc_id), server.ha_snapshot(-1)["configs"])

    def test_rename_updates_mirror(self):
        acc_id = self.add()["id"]
        call("accessory_rename", id=acc_id, name="Heater X")
        self.assertEqual(server.ha_snapshot(-1)["configs"][self.topic(acc_id)]["name"], "Heater X")

    def test_remove_accessory_clears_mirror(self):
        acc_id = self.add()["id"]
        self.assertIsNotNone(server.ha_snapshot(-1)["configs"].get(self.topic(acc_id)))
        before = server.ha_snapshot(-1)["seq"]
        call("accessory_remove", id=acc_id)
        self.assertIsNone(server.ha_snapshot(before)["configs"][self.topic(acc_id)])

    def test_room_devices_never_mirror(self):
        room = self.add("room", "fan", "fan.test_purifier")["id"]
        topics = [t for t in server.ha_snapshot(-1)["configs"] if f"acc_{room}" in t]
        self.assertEqual(topics, [])

    def test_remove_printer_clears_mirror(self):
        acc_id = self.add()["id"]
        self.bridge.remove_alias("p1")
        self.assertNotIn(self.topic(acc_id), server.ha_snapshot(-1)["configs"])


if __name__ == "__main__":
    unittest.main()
