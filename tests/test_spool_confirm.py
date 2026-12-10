"""The start sheet lists the spool per colour; confirm_print_start takes an optional `slots` override.

Run: .venv/bin/python -m unittest tests.test_spool_confirm
"""
import base64
import io
import json
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))
from pygmy import server  # noqa: E402
import test_pygmy_print_start as base  # noqa: E402  (module import: its own tests are not collected again here)
from test_pygmy_print_start import make_3mf, payload  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\nfake-plate"


def with_png(data, plate=1):
    buf = io.BytesIO(data)
    with zipfile.ZipFile(buf, "a") as z:
        z.writestr(f"Metadata/plate_{plate}.png", PNG)
    return buf.getvalue()


def tray(i, material, color):
    return {"id": i, "tray_type": material, "tray_color": color}


class SpoolConfirmTest(base.PrintStartTest):
    def setUp(self):
        super().setUp()
        server.PRINTER_FILES.clear()
        spawn = mock.patch.object(server, "PF_SPAWN", lambda fn: None)
        spawn.start()
        self.addCleanup(spawn.stop)

    def file(self, filaments=("PLA",), colors=None, png=False):
        data = make_3mf(filaments=filaments, colors=colors)
        return server.upload_file("cubo.gcode.3mf", with_png(data) if png else data)["file_id"]

    def confirm_slots(self, token, slots, key="start-key-1"):
        return server.tool_confirm_print_start({"printer": "a1", "token": token, "idempotency_key": key, "slots": slots})

    def two_colours(self):
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF"), tray(1, "PETG", "FF0000FF"),
                                                tray(3, "PLA", "FF0000FF")]}]
        return self.file(filaments=("PLA", "PLA"), colors=("#FFFFFF", "#FF0000"))

    def test_sheet_has_feed_and_trays(self):
        sheet = payload(self.prepare(self.two_colours()))
        self.assertIn("summary", sheet)
        self.assertFalse(sheet["fixed"])
        self.assertEqual(sheet["feed"], [
            {"index": 0, "type": "PLA", "color": "#FFFFFF", "slot": "A1", "auto": "A1"},
            {"index": 1, "type": "PLA", "color": "#FF0000", "slot": "A4", "auto": "A4"}])
        self.assertEqual(sheet["trays"], [
            {"slot": "A1", "label": "AMS 1 slot 1", "type": "PLA", "color": "#FFFFFF", "empty": False},
            {"slot": "A2", "label": "AMS 1 slot 2", "type": "PETG", "color": "#FF0000", "empty": False},
            {"slot": "A4", "label": "AMS 1 slot 4", "type": "PLA", "color": "#FF0000", "empty": False}])

    def test_multicolour_no_external(self):
        """Like Bambu: a multi-colour plate never offers the external spool, even when it holds the colour."""
        self.state["vt_tray"] = [{"id": 254, "tray_type": "PLA", "tray_color": "00FF00FF"}]
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF")]}]
        sheet = payload(self.prepare(self.file(filaments=("PLA", "PLA"), colors=("#FFFFFF", "#00FF00"))))
        self.assertNotIn("external", [t["slot"] for t in sheet["trays"]])
        self.assertEqual([(f["slot"], f["auto"]) for f in sheet["feed"]], [("A1", "A1"), ("A1", "A1")])

    def test_single_colour_keeps_external_last(self):
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF")]}]
        sheet = payload(self.prepare(self.file(colors=("#FFFFFF",))))
        self.assertEqual([t["slot"] for t in sheet["trays"]], ["A1", "external"])

    def test_multicolour_unmatched_auto_null(self):
        self.state["vt_tray"] = [{"id": 254, "tray_type": "PETG", "tray_color": "FF0000FF"}]
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF")]}]
        file_id = self.file(filaments=("PLA", "PETG"), colors=("#FFFFFF", "#FF0000"))
        server.DB.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps([0, 254]), file_id))
        sheet = payload(self.prepare(file_id))
        self.assertEqual(sheet["feed"][1], {"index": 1, "type": "PETG", "color": "#FF0000", "slot": None, "auto": None})
        self.assertEqual(sheet["feed"][0]["slot"], "A1")

    def test_unmatched_opens_sheet(self):
        """Like Bambu: no AMS tray of a colour's material opens the sheet with that row unmatched."""
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF")]}]
        sheet = payload(self.prepare(self.file(filaments=("PLA", "PETG"), colors=("#FFFFFF", "#FF0000"))))
        self.assertEqual([(f["slot"], f["auto"]) for f in sheet["feed"]], [("A1", "A1"), (None, None)])
        with mock.patch.object(server.ftps, "download",
                               return_value=make_3mf(filaments=("PLA", "PETG"), colors=("#FFFFFF", "#FF0000"))):
            sheet = payload(server.tool_prepare_reprint({"printer": "a1", "name": "cubo.gcode.3mf"}))
        self.assertEqual(sheet["feed"][1]["slot"], None)

    def test_confirm_unmatched_without_slots_says_why(self):
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF"), tray(1, "PLA", "000000FF")]}]
        token = payload(self.prepare(self.file(filaments=("PLA", "PETG"), colors=("#FFFFFF", "#FF0000"))))["confirm_token"]
        with self.assertRaisesRegex(server.ToolError, "Colour 2 needs PETG: no AMS slot holds it. "
                                                      "Load it in the AMS or pick a slot"):
            self.confirm(token)
        self.link.start_print.assert_not_called()
        self.upload_ftp.assert_not_called()
        # The token stays valid: once PETG is loaded, the same confirm starts.
        self.state["ams"][0]["tray"].append(tray(2, "PETG", "FF0000FF"))
        self.assertEqual(payload(self.confirm(token))["outcome"], "confirmed")
        self.link.start_print.assert_called_once_with("cubo.gcode.3mf", (0, 2))

    def test_confirm_saved_external_multicolour_uses_ams(self):
        """A saved Print now pick of the external spool is dropped like on the sheet: that colour goes to its AMS match."""
        file_id = self.two_colours()
        server.DB.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps([0, 254]), file_id))
        sheet = payload(self.prepare(file_id))
        self.assertEqual([f["slot"] for f in sheet["feed"]], ["A1", "A4"])
        self.assertEqual(payload(self.confirm(sheet["confirm_token"]))["outcome"], "confirmed")
        self.link.start_print.assert_called_once_with("cubo.gcode.3mf", (0, 3))

    def test_confirm_saved_external_multicolour_unmatched(self):
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF")]}]
        file_id = self.file(filaments=("PLA", "PETG"), colors=("#FFFFFF", "#FF0000"))
        server.DB.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps([0, 254]), file_id))
        token = payload(self.prepare(file_id))["confirm_token"]
        with self.assertRaisesRegex(server.ToolError, "Colour 2 needs PETG: no AMS slot holds it. "
                                                      "Load it in the AMS or pick a slot"):
            self.confirm(token)
        self.link.start_print.assert_not_called()
        self.upload_ftp.assert_not_called()
        self.assertIsNotNone(server.peek_token(token, "a1", "start"))  # still valid

    def test_stale_saved_pick_falls_back(self):
        """Saved picks now holding another material (A2: PETG) or empty (A3) fall back to the AMS best match."""
        file_id = self.two_colours()
        server.DB.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps([1, 2]), file_id))
        sheet = payload(self.prepare(file_id))
        self.assertEqual([f["slot"] for f in sheet["feed"]], ["A1", "A4"])
        self.assertEqual(payload(self.confirm(sheet["confirm_token"]))["outcome"], "confirmed")
        self.link.start_print.assert_called_once_with("cubo.gcode.3mf", (0, 3))

    def test_confirm_slots_refused_external_multicolour(self):
        token = payload(self.prepare(self.two_colours()))["confirm_token"]
        with self.assertRaisesRegex(server.ToolError, "The external spool can't be used in a multi-colour print: pick an AMS slot"):
            self.confirm_slots(token, ["A1", "external"])
        self.link.start_print.assert_not_called()
        self.upload_ftp.assert_not_called()

    def test_sheet_presets_the_print_now_choice(self):
        file_id = self.two_colours()
        server.DB.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps([3, 0]), file_id))
        sheet = payload(self.prepare(file_id))
        self.assertEqual([(f["slot"], f["auto"]) for f in sheet["feed"]], [("A4", "A1"), ("A1", "A4")])

    def test_sheet_fixed_without_ams(self):
        sheet = payload(self.prepare(self.file(colors=("#00FF00",))))
        self.assertTrue(sheet["fixed"])
        self.assertEqual(sheet["feed"], [{"index": 0, "type": "PLA", "color": "#00FF00", "slot": "external", "auto": "external"}])

    def test_library_sheet_has_thumb(self):
        sheet = payload(self.prepare(self.file(png=True)))
        self.assertEqual(base64.b64decode(sheet["thumb"]), PNG)
        self.assertIsNone(payload(self.prepare(self.file()))["thumb"])

    def test_reprint_sheet_has_thumb(self):
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF")]}]
        with mock.patch.object(server.ftps, "download", return_value=with_png(make_3mf(colors=("#FFFFFF",)))):
            sheet = payload(server.tool_prepare_reprint({"printer": "a1", "name": "cubo.gcode.3mf"}))
        self.assertEqual(base64.b64decode(sheet["thumb"]), PNG)
        self.assertEqual(sheet["feed"], [{"index": 0, "type": "PLA", "color": "#FFFFFF", "slot": "A1", "auto": "A1"}])
        token = sheet["confirm_token"]
        self.assertEqual(payload(self.confirm(token))["outcome"], "confirmed")

    def test_klipper_reprint_sheet_has_thumb_and_is_fixed(self):
        link = mock.Mock(spec=server.MoonrakerLink)
        link.snapshot.side_effect = lambda: json.loads(json.dumps(self.state))
        link.thumbnail.return_value = PNG
        server.PRINTER_FILES["a1"] = {"files": [{"name": "cubo.gcode", "path": "cubo.gcode", "when": 1, "result": "ok",
                                                 "on_printer": True}], "error": None, "at": 9e18, "gen": 0, "running": False}
        with mock.patch.object(server, "link_of", return_value=link):
            sheet = payload(server.tool_prepare_reprint({"printer": "a1", "name": "cubo.gcode"}))
        self.assertEqual(base64.b64decode(sheet["thumb"]), PNG)
        self.assertTrue(sheet["fixed"])
        self.assertEqual(sheet["feed"][0]["slot"], "external")

    def test_confirm_without_slots_unchanged(self):
        token = payload(self.prepare(self.two_colours()))["confirm_token"]
        self.assertEqual(payload(self.confirm(token))["outcome"], "confirmed")
        self.link.start_print.assert_called_once_with("cubo.gcode.3mf", (0, 3))

    def test_confirm_slots_override_single(self):
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF"), tray(1, "PLA", "000000FF")]}]
        token = payload(self.prepare(self.file(colors=("#FFFFFF",))))["confirm_token"]
        self.assertEqual(payload(self.confirm_slots(token, ["a2"]))["outcome"], "confirmed")
        self.link.start_print.assert_called_once_with("cubo.gcode.3mf", (1,))

    def test_confirm_slots_multicolour_mapping(self):
        token = payload(self.prepare(self.two_colours()))["confirm_token"]
        self.assertEqual(payload(self.confirm_slots(token, ["A4", "A1"]))["outcome"], "confirmed")
        self.link.start_print.assert_called_once_with("cubo.gcode.3mf", (3, 0))

    def test_confirm_slots_on_reprint(self):
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF"), tray(1, "PLA", "000000FF")]}]
        with mock.patch.object(server.ftps, "download", return_value=make_3mf(colors=("#FFFFFF",))):
            token = payload(server.tool_prepare_reprint({"printer": "a1", "name": "cubo.gcode.3mf"}))["confirm_token"]
        self.assertEqual(payload(self.confirm_slots(token, ["A2"]))["outcome"], "confirmed")
        self.assertEqual(self.link.start_print.call_args.args[1], (1,))

    def test_confirm_slots_refused_empty(self):
        token = payload(self.prepare(self.two_colours()))["confirm_token"]
        with self.assertRaisesRegex(server.ToolError, "AMS 1 slot 3 is empty"):
            self.confirm_slots(token, ["A1", "A3"])
        self.link.start_print.assert_not_called()
        self.upload_ftp.assert_not_called()
        # The refusal keeps the token: a valid choice still starts.
        self.assertEqual(payload(self.confirm_slots(token, ["A1", "A4"], key="start-key-2"))["outcome"], "confirmed")

    def test_confirm_slots_refused_material(self):
        token = payload(self.prepare(self.two_colours()))["confirm_token"]
        with self.assertRaisesRegex(server.ToolError, "AMS 1 slot 2 holds PETG, colour 2 needs PLA"):
            self.confirm_slots(token, ["A1", "A2"])
        self.link.start_print.assert_not_called()
        self.upload_ftp.assert_not_called()

    def test_confirm_slots_refused_shape(self):
        token = payload(self.prepare(self.two_colours()))["confirm_token"]
        for slots, word in ((["A1"], "2 filaments"), (["A1", "Z9"], "Unknown slot Z9"), ("A1", "list")):
            with self.subTest(slots=slots), self.assertRaisesRegex(server.ToolError, word):
                self.confirm_slots(token, slots)
        self.link.start_print.assert_not_called()

    def test_confirm_slots_checked_again_at_send(self):
        """The tray emptied between the check and the send: nothing is sent."""
        token = payload(self.prepare(self.two_colours()))["confirm_token"]
        params = server.peek_token(token, "a1", "start")
        self.state["ams"] = [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF")]}]
        with self.assertRaisesRegex(server.ftps.UploadError, "AMS 1 slot 4 is empty"):
            server.send_command("k", "a1", "start", {**params, "slots": ["A1", "A4"]}, server.read_status("a1"))
        self.link.start_print.assert_not_called()


for _name in [n for n in dir(base.PrintStartTest) if n.startswith("test_")]:
    setattr(SpoolConfirmTest, _name, None)  # only the spool tests run here

if __name__ == "__main__":
    unittest.main()
