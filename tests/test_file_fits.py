"""Run with: python3 -m unittest discover -s tests"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from pygmy import server  # noqa: E402

A1 = {"model": "A1", "slicer_model": "Bambu Lab A1", "kind": "bambu"}
RAW = {"nozzles": [{"nozzle_diameter": "0.4"}]}


class FileFitsTest(unittest.TestCase):
    def test_same_model_and_nozzle_fits(self):
        self.assertIsNone(server.file_fits(A1, {"model": "Bambu Lab A1", "nozzle": "0.4"}, RAW))

    def test_other_model(self):
        reason = server.file_fits(A1, {"model": "Bambu Lab A1 mini", "nozzle": "0.4"}, RAW, "delta")
        self.assertEqual(reason, "this file was sliced for the Bambu Lab A1 mini, but delta is a Bambu Lab A1. "
                                 "Slice it again for the A1 or pick a printer that is an A1 mini.")

    def test_other_nozzle_and_filament_are_english(self):
        raw = {"nozzles": [{"nozzle_diameter": "0.4"}], "vt_tray": [{"tray_type": "PETG"}], "ams": []}
        self.assertEqual(server.file_fits(A1, {"model": "Bambu Lab A1", "nozzle": "0.6"}, raw),
                         "a 0.4 nozzle is mounted, but the file needs a 0.6 nozzle")
        reason = server.check_compatible(A1, {"model": "Bambu Lab A1", "nozzle": "0.4", "filament": "PLA"}, raw)
        self.assertEqual(reason, "PETG is loaded, but the file needs PLA")

    def test_other_nozzle(self):
        raw = {"nozzles": [{"nozzle_diameter": "0.6"}]}
        self.assertIn("a 0.6 nozzle is mounted", server.file_fits(A1, {"model": "Bambu Lab A1", "nozzle": "0.4"}, raw))

    def test_klipper_skips_nozzle(self):
        profile = {"slicer_model": "Other Klipper printer", "kind": "moonraker"}
        self.assertIsNone(server.file_fits(profile, {"model": "Generic Klipper Printer", "nozzle": "0.4"}, {}))

    def test_printer_info_with_file_id(self):
        db = sqlite3.connect(":memory:")
        db.executescript(server.SCHEMA)
        db.execute("ALTER TABLE uploads ADD COLUMN plate TEXT")
        db.execute("INSERT INTO uploads (file_id, name, model, nozzle, filament) VALUES (1, 'x', 'Bambu Lab P1S', '0.4', 'PLA')")
        link = mock.Mock(snapshot=lambda: {"connected": True, "state": "FINISH", "ams": [], "nozzles": RAW["nozzles"], "vt_tray": [{}]})
        with mock.patch.object(server, "link_of", lambda alias: link), mock.patch.object(server, "load_profile", lambda alias: A1), \
                mock.patch.object(server, "DB", db), mock.patch.object(server.library, "exists", lambda fid: True), \
                mock.patch.dict(server.CFG, {"printers": {"a1": 1}, "control": True}):
            reply = json.loads(server.tool_printer_info({"printer": "a1", "file_id": 1})[0]["text"])
            self.assertIn("is a Bambu Lab A1", reply["fits"])
            with self.assertRaises(server.ToolError):
                server.tool_printer_info({"printer": "a1", "file_id": 999})

    def test_schema_offers_optional_file_id_and_rpc_accepts_it(self):
        tool = server.TOOLS["printer_info"][2]
        self.assertEqual(tool["properties"]["file_id"]["type"], "integer")
        self.assertEqual(tool["required"], ["printer"])
        with mock.patch.object(server, "DB", None), mock.patch.dict(server.CFG, {"printers": {"a1": 1}}):
            reply = server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": "printer_info", "arguments": {"printer": "a1", "file_id": 1}}})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("File not found", reply["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
