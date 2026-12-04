"""A .gcode.3mf is already sliced: it goes to the Files list, never to the Print now slicer. Run: python3 -m unittest discover -s tests"""
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from pygmy import server  # noqa: E402

PAGE = (ROOT / "src" / "pygmy" / "app.html").read_text()


class ServerRefusal(unittest.TestCase):
    def setUp(self):
        server.CFG.update(printers={"a1": 1}, tokens={}, control=True)

    def test_print_now_refuses_a_sliced_file(self):
        for name in ("Box.gcode.3mf", "Box.GCODE.3MF"):
            with self.assertRaises(server.ToolError) as ctx:
                server.upload_model("a1", name, b"pk", draft=True)
            self.assertEqual(str(ctx.exception), "This file is already sliced: it goes to Files, not to Print now.")
        with self.assertRaises(server.ToolError):
            server.upload_model("a1", "Box.gcode.3mf", b"pk")


class AppRouting(unittest.TestCase):
    """Task 6: a sliced file stays in Print now, only on printers it fits."""
    def test_upload_handler_keeps_a_sliced_file_in_print_now(self):
        handler = PAGE[PAGE.index('$("mfile").onchange'):]
        handler = handler[:handler.index('async function pnFetch(')]
        self.assertRegex(handler, r"/\\\.gcode\\\.3mf\$/i\.test\(f\.name\)")
        self.assertIn("/upload/", handler)
        self.assertIn("pnSliced(", handler)
        self.assertNotIn("showFiles()", handler)

    def test_pn_sliced_asks_every_printer_with_the_file(self):
        self.assertIn("function pnSliced(", PAGE)
        body = PAGE[PAGE.index("async function pnSliced("):]
        body = body[:body.index("\nfunction ", 10)] if "\nfunction " in body[10:] else body
        self.assertRegex(body, r'printer_info", \{ printer: [a-z]+, file_id')
        self.assertIn("PN.fits", body)
        self.assertIn("pnReady(", body)
        self.assertIn("PN.sliced = true", body)

    def test_none_fits_warning_and_no_print(self):
        self.assertIn("none of your printers matches", PAGE)
        self.assertIn("Sliced for ${", PAGE)
        gate = PAGE[PAGE.index("function pnGcodeGate("):]
        gate = gate[:gate.index("\n}\n")]
        self.assertIn("pnacts", gate)
        self.assertIn("pnwarn", gate)

    def test_a_sliced_job_is_never_resliced_or_staled(self):
        auto = PAGE[PAGE.index("function pnAutoSlice("):]
        auto = auto[:auto.index("\n}\n")]
        self.assertIn("PN.gcode", auto)
        stale = PAGE[PAGE.index("function pnStale("):]
        stale = stale[:stale.index("\n}\n")]
        self.assertIn("PN.gcode", stale)

    def test_printer_menu_lists_only_fitting_printers(self):
        menu = PAGE[PAGE.index("function paintPrinterOptions("):]
        menu = menu[:menu.index("\n}\n")]
        self.assertIn("PN.fits", menu)
        self.assertRegex(PAGE, r"async function pnDefaultPrinter\(among")


class FixRound1(unittest.TestCase):
    def test_ready_open_clears_the_sliced_file_state(self):
        h = PAGE[PAGE.index('button[data-rr]'):]
        h = h[:h.index("\n};")]
        self.assertIn("pnNewModel()", h)  # clears PN.gcode and PN.fits with the rest of the old job

    def test_gate_only_for_an_uploaded_file_and_a_fitting_printer(self):
        gate = PAGE[PAGE.index("function pnGcodeGate("):]
        gate = gate[:gate.index("\n}\n")]
        self.assertIn("PN.id", gate)
        self.assertIn("PN.fits[PN.printer] === null", gate)
        self.assertIn("pnWarnPaint()", gate)

    def test_mode_step_hidden_for_a_sliced_file(self):
        self.assertIn("(n === 3 && (!open[3] || PN.gcode))", PAGE)

    def test_select_printer_keeps_the_summary_of_a_sliced_file(self):
        sel = PAGE[PAGE.index("function selectPrinter("):]
        sel = sel[:sel.index("\n}\n")]
        self.assertIn("if (!PN.id && !PN.fileId)", sel)  # an open job, a sliced file included, is left alone


class FixRound2(unittest.TestCase):
    def test_gate_moves_to_a_fitting_printer(self):
        gate = PAGE[PAGE.index("function pnGcodeGate("):]
        gate = gate[:gate.index("\n}\n")]
        self.assertIn("pnDefaultPrinter(ok)", gate)
        self.assertIn("paintPrinterOptions()", gate)
        self.assertIn("loadPnInfo()", gate)

    def test_sliced_job_marked_before_the_first_await_and_load_new_respects_it(self):
        body = PAGE[PAGE.index("async function pnSliced("):]
        body = body[:body.index("\n}\n")]
        self.assertLess(body.index("PN.gcode = true"), body.index("await loadStep2"))
        load = PAGE[PAGE.index("async function loadNew("):]
        load = load[:load.index("\n}\n")]
        self.assertIn("!PN.gcode", load)


if __name__ == "__main__":
    unittest.main()
