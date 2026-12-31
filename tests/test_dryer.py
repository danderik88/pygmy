"""Filament dryer accessory: kind, AMS link, protocol keys, views, commands, AMS overlays."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_accessories as base  # noqa: E402
from pygmy import server  # noqa: E402
from tools import accessories  # noqa: E402

call = base.call


def bay(n, state="off", **extra):
    return {"bay": n, "state": state, "temp": 24.0, "target": 50, "min": 20, "max": 70, "humidity": 41,
            "hours": None, "hours_min": 0.5, "hours_max": 48, "left_s": None, "running": None, **extra}


def dryer_state(*bays, name="Test dryer", state="off"):
    return {"state": state, "name": name, "dryer": {"bays": list(bays)}}


FOUR = dryer_state(bay(1, "heat", target=55, humidity=18, hours=6, left_s=12000, running=True),
                   bay(2), bay(3), bay(4), state="heat")
ONE = dryer_state(bay(1, "off", hours_min=None, hours_max=None))


def ams_raw(*materials, model="AMS", unit="0"):
    return {"ams": [{"id": unit, "model": model,
                     "tray": [{"id": str(i), "tray_type": m} for i, m in enumerate(materials) if m]}]}


def listing(entity="climate.test_dryer_bay_1", device="dev-dryer", members=()):
    return {"dryer": [{"entity_id": entity, "device_id": device, "name": "Test dryer", "bays": 4,
                       "members": list(members) or [entity]}]}


class Dryer(base.Fixture):
    def setUp(self):
        super().setUp()
        self.raw = ams_raw("PLA", "PETG", None, "ASA")

    @property
    def raw(self):
        """What p1 reports."""
        return self.app.links["p1"].state

    @raw.setter
    def raw(self, state):
        self.app.links["p1"].state = state

    def dryer(self, state=FOUR, ams="A", entity="climate.test_dryer_bay_1", **extra):
        self.post({entity: state}, entities=listing(entity))
        return self.add("p1", "dryer", entity, ams=ams, **extra)

    def err(self, **args):
        with self.assertRaises(server.ToolError) as ctx:
            call("accessory_command", **args)
        return str(ctx.exception)

    def queued(self):
        return [c for _t, c in self.acc.queue]


class Add(Dryer):
    def test_add_dryer_and_link(self):
        item = self.dryer()
        self.assertEqual(item["ams"], "A")
        self.assertEqual(accessories.accessories_load(self.app)[0]["device_id"], "dev-dryer")
        view = self.view(item["id"])
        self.assertEqual((view["ams"], view["per_bay"], len(view["bays"])), ("A", True, 4))
        call("accessory_link", id=item["id"], ams=None)
        self.assertIsNone(self.view(item["id"])["ams"])
        self.assertEqual(call("accessory_link", id=item["id"], ams="a")["ams"], "A")

    def test_dryer_missing_from_listing_refused(self):
        self.post({"climate.test_dryer_bay_1": FOUR}, entities={"dryer": []})
        with self.assertRaisesRegex(server.ToolError, "^climate.test_dryer_bay_1 is not in Home Assistant's filament dryer list: "
                                                      "pick the dryer from the list$"):
            self.add("p1", "dryer", "climate.test_dryer_bay_1")
        self.assertEqual(accessories.accessories_load(self.app), [])

    def test_old_list_without_device_id_is_tolerated(self):
        self.post({"climate.test_dryer_bay_1": ONE}, entities={"dryer": [{"entity_id": "climate.test_dryer_bay_1", "name": "Old"}]})
        self.assertIsNone(self.add("p1", "dryer", "climate.test_dryer_bay_1")["ams"])
        self.assertIsNone(accessories.accessories_load(self.app)[0]["device_id"])

    def test_dryer_not_room(self):
        with self.assertRaisesRegex(server.ToolError, "A filament dryer belongs to one printer, not the room: add it from that printer's Options"):
            self.add("room", "dryer", "climate.test_dryer_bay_1")

    def test_ams_link_rules(self):
        with self.assertRaisesRegex(server.ToolError, "^This printer has no AMS C$"):
            self.dryer(ams="C")
        self.dryer()
        self.post({"climate.test_other": ONE}, entities={"dryer": listing("climate.test_other", "dev-2")["dryer"]})
        with self.assertRaisesRegex(server.ToolError, "^AMS A is already fed by Test dryer$"):
            self.add("p1", "dryer", "climate.test_other", ams="A")

    def test_snapshot_dryers_key(self):
        self.dryer()
        self.post(entities={"controller": [{"entity_id": "switch.test_auto", "device_id": "dev1", "name": "Chamber"}]})
        self.add("p2", "heater", "switch.test_auto")
        down = accessories.accessories_down(self.app)
        self.assertEqual(down["dryers"], [{"entity_id": "climate.test_dryer_bay_1", "device_id": "dev-dryer"}])
        self.assertNotIn("watch", down)
        self.assertEqual(down["controllers"], [{"entity_id": "switch.test_auto", "device_id": "dev1"}])

    def test_dryer_device_hidden_from_pickers(self):
        self.dryer()
        self.post(entities={"fan": [{"entity_id": "fan.test_dryer_fan", "device_id": "dev-dryer", "name": "Fan"},
                                    {"entity_id": "fan.lab", "device_id": "dev-lab", "name": "Lab"}]})
        self.assertEqual([e["entity_id"] for e in call("accessory_entities", kind="fan")["entities"]], ["fan.lab"])
        self.post(entities={"switch": [{"entity_id": "switch.test_dryer_start", "device_id": "dev-dryer", "name": "Start"}]})
        with self.assertRaisesRegex(server.ToolError, "switch.test_dryer_start belongs to the filament dryer Test dryer: "
                                                      "Pygmy drives only its heater, timer and start switch"):
            self.add("p1", "switch", "switch.test_dryer_start")

    def test_dryer_with_used_member_refused(self):
        self.add("p2", "switch", "switch.test_dryer_start")
        self.post({"climate.test_dryer_bay_1": FOUR},
                  entities=listing(members=["climate.test_dryer_bay_1", "switch.test_dryer_start"]))
        with self.assertRaisesRegex(server.ToolError, "^switch.test_dryer_start on this device is already the accessory "
                                                      "switch.test_dryer_start of p2: remove it first$"):
            self.add("p1", "dryer", "climate.test_dryer_bay_1")

    def test_part_refused_without_picker_cache(self):
        self.post({"climate.test_dryer_bay_1": FOUR},
                  entities=listing(members=["climate.test_dryer_bay_1", "switch.test_dryer_bay_1_fan"]))
        self.add("p1", "dryer", "climate.test_dryer_bay_1")
        self.acc.entities.clear()
        with self.assertRaisesRegex(server.ToolError, "^switch.test_dryer_bay_1_fan belongs to the filament dryer Test dryer: "
                                                      "Pygmy drives only its heater, timer and start switch$"):
            self.add("p1", "switch", "switch.test_dryer_bay_1_fan")

    def test_picker_lists_dryers_without_members(self):
        self.post(entities=listing())
        entry = call("accessory_entities", kind="dryer")["entities"][0]
        self.assertEqual((entry["entity_id"], entry["bays"], "members" in entry), ("climate.test_dryer_bay_1", 4, False))


class Views(Dryer):
    def test_dry_profile_match(self):
        names = {m: (server.dry_profile(m) or (None,))[0] for m in ("PETG-CF", "PA6-CF", "PAHT", "pla", "PVA", "Generic PLA")}
        self.assertEqual(names, {"PETG-CF": "PETG", "PA6-CF": "PA", "PAHT": "PA", "pla": "PLA", "PVA": None, "Generic PLA": "PLA"})

    def test_suggest(self):
        mixed = server.dryer_suggest(["PLA", "PETG"], 20, 70)
        self.assertEqual(mixed, {"temp": 55, "hours": 6, "rh": 35, "why": "Mixed PLA and PETG: dried at the PLA temperature"})
        self.assertEqual(server.dryer_suggest(["PETG"], 20, 60, "AMS A"),
                         {"temp": 60, "hours": 12, "rh": 30, "why": "PETG in AMS A"})
        self.assertIsNone(server.dryer_suggest(["PLA", "PVA"], None, None))
        self.assertIsNone(server.dryer_suggest([], None, None))
        self.assertEqual(server.dryer_suggest(["PLA"], 60, None)["temp"], 60)

    def test_bay_text(self):
        bays = accessories.dryer_bays(self.app, FOUR)
        self.assertEqual(bays[0]["text"], "Drying at 55 °C · 3 h 20 left · 18 %")
        self.assertEqual(bays[1]["text"], "Off")
        self.assertEqual(server.dryer_text(bays), "1 of 4 bays drying")
        two = dryer_state(bay(1, "heat"), bay(2, "heat"), bay(3), bay(4))
        self.assertEqual(server.dryer_text(accessories.dryer_bays(self.app, two)), "2 of 4 bays drying")
        self.assertEqual(server.dryer_text(accessories.dryer_bays(self.app, dryer_state(bay(1), bay(2)))), "Off")
        item = self.dryer(two)
        self.assertEqual(self.view(item["id"])["text"], "2 of 4 bays drying")

    def test_waiting_reason_without_dryer_block(self):
        self.post({"climate.test_dryer_bay_1": {"state": "heat", "name": "Old"}}, entities=listing())
        item = self.add("p1", "dryer", "climate.test_dryer_bay_1")
        self.assertIn("0.2.8", self.view(item["id"])["reason"])
        self.assertEqual(self.view(item["id"])["bays"], [])

    def test_ams_overlay_per_bay(self):
        self.dryer()
        units = server.status_dict({"printer": "p1"})["ams_units"]
        slots = units[0]["slots"]
        self.assertEqual(slots[1]["bay"]["n"], 2)
        self.assertEqual(slots[1]["bay"]["text"], "Off")
        self.assertEqual(slots[1]["bay"]["suggest"]["temp"], 65)
        self.assertEqual(slots[0]["bay"]["text"], "Drying at 55 °C · 3 h 20 left · 18 %")
        self.assertEqual(units[0]["dryer"]["text"], "1 of 4 bays drying")
        self.assertIsNone(slots[2]["bay"]["suggest"])
        self.assertEqual(units[0]["suggest"]["why"], "Mixed PLA, PETG and ASA: dried at the PLA temperature")

    def test_lone_bay_two_is_still_per_bay(self):
        item = self.dryer(dryer_state(bay(2)))
        view = self.view(item["id"])
        self.assertTrue(view["per_bay"])
        slots = server.status_dict({"printer": "p1"})["ams_units"][0]["slots"]
        self.assertEqual([s.get("bay", {}).get("n") for s in slots], [None, 2, None, None])
        self.assertEqual(self.err(id=item["id"], action="dry", value={"temp": 50}), "Test dryer has bays 2–2: say which one")
        self.assertEqual(self.err(id=item["id"], action="dry", value={"temp": 50, "bay": 1}), "Test dryer has bays 2–2")

    def test_ams_overlay_one_bay(self):
        self.dryer(ONE)
        slots = server.status_dict({"printer": "p1"})["ams_units"][0]["slots"]
        self.assertEqual([s["bay"]["n"] for s in slots], [1, 1, 1, 1])
        self.assertEqual(slots[0]["bay"]["text"], "Off")

    def test_dry_presets_in_status(self):
        presets = server.status_dict({"printer": "p1"})["dry_presets"]
        self.assertEqual(presets[0], {"label": "PLA", "temp": 55, "hours": 6, "rh": 35})
        self.assertEqual([p["label"] for p in presets], [p[0] for p in server.DRY_PROFILES])

    def test_unit_suggest_clamped_to_native_range(self):
        self.raw = ams_raw("PA", None, None, None, model="AMS 2 Pro")
        self.assertEqual(server.status_dict({"printer": "p1"})["ams_units"][0]["suggest"]["temp"], 65)

    def test_ams_dry_names_dryer(self):
        self.dryer()
        with self.assertRaisesRegex(server.ToolError, "^This AMS has no heater: its dryer Test dryer can be started from the app$"):
            server.tool_ams_dry({"printer": "p1", "unit": "A", "action": "start", "temp": 55, "hours": 6})



class Commands(Dryer):
    def test_dry_ranges(self):
        item = self.dryer()
        i = item["id"]
        self.assertEqual(self.err(id=i, action="dry", value={"temp": 80, "bay": 2}), "Test dryer bay 2 takes 20–70 °C")
        self.assertEqual(self.err(id=i, action="dry", value={"temp": 50, "hours": 60, "bay": 2}),
                         "Test dryer bay 2's timer takes 0.5–48 h")
        self.assertEqual(self.err(id=i, action="dry", value={"temp": 50, "bay": 5}), "Test dryer has bays 1–4")
        self.assertEqual(self.err(id=i, action="dry", value={"temp": 50, "rh": 120, "bay": 1}),
                         "Test dryer bay 1's target humidity takes 0–100 %")
        self.assertEqual(self.queued(), [])
        call("accessory_command", id=i, action="dry", value={"temp": 50, "hours": 6, "bay": 2})
        self.assertEqual(self.queued()[0]["value"], {"temp": 50, "hours": 6, "bay": 2})
        self.assertEqual(self.queued()[0]["action"], "dry")
        call("accessory_command", id=i, action="dry", value={"temp": 50, "bay": 3, "rh": 30})
        self.assertEqual(self.queued()[1]["value"], {"temp": 50, "bay": 3, "rh": 30})
        call("accessory_command", id=i, action="off", value={"bay": 2})
        self.assertEqual(self.queued()[2]["value"], {"bay": 2})

    def test_no_timer_and_one_bay(self):
        i = self.dryer(ONE, ams=None)["id"]
        self.assertEqual(self.err(id=i, action="dry", value={"temp": 50, "hours": 4}),
                         "Test dryer has no timer in Home Assistant: it dries until you press Stop")
        self.assertEqual(self.err(id=i, action="dry", value={"temp": 99}), "Test dryer takes 20–70 °C")
        self.assertEqual(self.err(id=i, action="dry", value={"temp": 50, "bay": 2}), "Test dryer has one bay")
        call("accessory_command", id=i, action="dry", value={"temp": 50})
        self.assertEqual(self.queued()[0]["value"], {"temp": 50})
        call("accessory_command", id=i, action="off")
        self.assertEqual(self.queued()[1]["value"], {})

    def test_dry_one_tap(self):
        i = self.dryer()["id"]
        call("accessory_command", id=i, action="dry", value={"bay": 2})
        self.assertEqual(self.queued()[0]["value"], {"bay": 2, "temp": 65, "hours": 12, "rh": 30})
        self.assertEqual(self.err(id=i, action="dry", value={"bay": 3}), "AMS A slot 3 is empty: nothing to dry")
        self.raw = ams_raw("PVA", "PLA", None, None)
        self.assertEqual(self.err(id=i, action="dry", value={"bay": 1}), "No drying profile for PVA: set the temperature and hours")
        j = self.dryer(ONE, ams=None, entity="climate.test_solo")["id"]
        self.assertEqual(self.err(id=j, action="dry", value={}), "Test dryer feeds no AMS: set the temperature and hours")
        call("accessory_link", id=i, ams=None)
        call("accessory_link", id=j, ams="A")
        self.raw = ams_raw(None, None, None, None)
        self.assertEqual(self.err(id=j, action="dry", value={}), "AMS A is empty: nothing to dry")

    def test_one_tap_slot_or_unit_missing(self):
        self.raw = ams_raw("PLA", model="AMS HT", unit="128")  # an AMS HT has one slot
        i = self.dryer(ams="HT")["id"]
        self.assertEqual(self.err(id=i, action="dry", value={"bay": 3}), "AMS HT has no slot 3")
        self.raw = {"ams": []}
        self.assertEqual(self.err(id=i, action="dry", value={"bay": 1}), "This printer has no AMS HT")

    def test_per_bay_needs_a_bay(self):
        i = self.dryer()["id"]
        for action, value in (("dry", {"temp": 50}), ("off", {}), ("off", None)):
            self.assertEqual(self.err(id=i, action=action, value=value), "Test dryer has bays 1–4: say which one")
        self.assertEqual(self.queued(), [])

    def test_temperature_sanity(self):
        i = self.dryer()["id"]
        for bad in (float("nan"), float("inf")):
            self.assertEqual(self.err(id=i, action="dry", value={"temp": bad, "bay": 1}), "Test dryer bay 1 needs a temperature in °C")
        loose = dryer_state(bay(1, min=None, max=None))
        j = self.dryer(loose, ams=None, entity="climate.test_loose")["id"]
        self.assertEqual(self.err(id=j, action="dry", value={"temp": 90}), "Test dryer takes up to 70 °C")
        call("accessory_command", id=j, action="dry", value={"temp": 70})

    def test_no_dryer_suggest_without_bays(self):
        self.post({"climate.test_dryer_bay_1": {"state": "heat", "name": "Old"}}, entities=listing())
        self.add("p1", "dryer", "climate.test_dryer_bay_1", ams="A")
        self.assertIsNone(server.status_dict({"printer": "p1"})["ams_units"][0]["dryer"]["suggest"])
