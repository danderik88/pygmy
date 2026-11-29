"""H2D (O1D): read-only profile + dual-nozzle snapshot. The raw message is cut down from a real pushall (no identifiers)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "pygmy"))

import onboard  # noqa: E402
import printer_link  # noqa: E402

RAW = {
    "gcode_state": "FINISH", "bed_temper": 21.0, "bed_target_temper": 0.0, "nozzle_temper": 22.0, "nozzle_target_temper": 0.0,
    "nozzle_diameter": "0.4", "nozzle_type": "HS01", "lights_report": [{"mode": "off", "node": "chamber_light"}],
    "device": {
        "ctc": {"info": {"temp": 23}, "state": 0},
        "extruder": {"info": [{"id": 0, "temp": 21}, {"id": 1, "temp": 22}], "state": 33042},
        "nozzle": {"info": [{"id": 0, "diameter": 0.4, "type": "HS01"}, {"id": 1, "diameter": 0.4, "type": "HS01"}]},
    },
}


class H2D(unittest.TestCase):
    def test_profile_is_read_only_plus_stop(self):
        profile = onboard.model_profile("O1D")
        self.assertEqual(profile["model"], "H2D")
        self.assertEqual(profile["limits"]["nozzle_max_c"]["value"], 350)
        self.assertEqual(profile["limits"]["bed_max_c"]["value"], 120)
        self.assertTrue(profile["supports"]["stop"])
        self.assertFalse(profile["supports"]["start"])  # Print now stays off until the dual-extruder mapping is validated

    def test_both_nozzles_and_chamber(self):
        snap = printer_link.to_snapshot(RAW)
        self.assertEqual([n["temp"] for n in snap["nozzles"]], [21, 22])
        self.assertEqual(snap["nozzles"][1]["nozzle_type"], "hardened_steel")
        self.assertEqual(snap["chamber_temp"], 23)

    def test_left_nozzle_printing_from_b4(self):
        # Live on an H2D, 2026-11-28: left extruder (id 1) printing 245/245 from B4, right one idle at 72/25.
        raw = {**RAW, "nozzle_temper": 72, "nozzle_target_temper": 25, "ams": {"tray_now": "3"},
               "device": {**RAW["device"], "extruder": {"state": 33042, "info": [
                   {"id": 0, "temp": 25 << 16 | 72, "snow": 0}, {"id": 1, "temp": 245 << 16 | 245, "snow": 259}]},
                   "ctc": {"info": {"temp": 34}}}}
        snap = printer_link.to_snapshot(raw)
        self.assertEqual((snap["temperatures"]["nozzle"], snap["temperatures"]["nozzle_target"]), (245, 245))
        self.assertEqual([(n["temp"], n["target"], n["active"]) for n in snap["nozzles"]], [(72, 25, False), (245, 245, True)])
        self.assertEqual(snap["tray_now"], 7)  # B4, not the bare slot number 3
        self.assertEqual(snap["chamber_temp"], 34)

    def test_sources(self):
        self.assertEqual([printer_link.tray_index(s) for s in (0, 259, 128 << 8, 0xFEFF, 254 << 8)], [0, 7, 128, 255, 254])

    def test_external_holders_from_vir_slot(self):
        snap = printer_link.to_snapshot({**RAW, "vir_slot": [{"id": "254", "tray_type": "PLA"}, {"id": "255"}]})
        self.assertEqual(snap["vt_tray"][0]["tray_type"], "PLA")

    def test_single_nozzle_printer_unchanged(self):
        snap = printer_link.to_snapshot({"gcode_state": "IDLE", "nozzle_type": "HS01", "nozzle_diameter": "0.4", "chamber_temper": 5})
        self.assertEqual(len(snap["nozzles"]), 1)
        self.assertEqual(snap["chamber_temp"], 5)


if __name__ == "__main__":
    unittest.main()
