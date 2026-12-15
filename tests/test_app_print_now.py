"""Task 7: Print now Standard/Custom sheet, upload query on the server."""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from pygmy import server  # noqa: E402

PAGE = (ROOT / "src" / "pygmy" / "app.html").read_text()
TOKEN = "t" * 40


class ModelPut(unittest.TestCase):
    def test_put_forwards_engine_slot_choices(self):
        server.CFG.update(printers={"a1": 1}, tokens={"iphone": TOKEN}, control=True)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        seen = {}

        def fake_upload(alias, name, data, engine=None, choices=None, slot=None, draft=False):
            seen.update(alias=alias, name=name, engine=engine, choices=choices, slot=slot)
            return {"request_id": 1}

        choices = {"supports": "auto", "walls": 3, "reorient": True}
        url = (f"http://127.0.0.1:{httpd.server_address[1]}/model/a1/part.3mf"
               f"?engine=server&slot=A1&choices={urllib.parse.quote(json.dumps(choices))}")
        req = urllib.request.Request(url, data=b"mesh", method="PUT")
        req.add_header("Authorization", "Bearer " + TOKEN)
        with mock.patch.object(server, "upload_model", fake_upload):
            with urllib.request.urlopen(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
        self.assertEqual(seen, {"alias": "a1", "name": "part.3mf", "engine": "server",
                                "choices": choices, "slot": "A1"})

    def test_no_query_keeps_the_plain_upload(self):
        self.assertEqual(server.parse_model_put("/model/a1/part.3mf"), ("a1", "part.3mf", None, None, None))

    def test_choices_must_be_a_json_object(self):
        for bad in ('["x"]', "nope", '"text"'):
            with self.assertRaises(server.ToolError):
                server.parse_model_put("/model/a1/part.3mf?choices=" + urllib.parse.quote(bad))


class PrinterInfoOrcaCad(unittest.TestCase):
    STATUS = {"connected": True, "state": "FINISH", "hms_errors": [], "ams": [], "tray_now": 255,
              "nozzles": [{}], "vt_tray": []}

    def info(self, cfg):
        with mock.patch.object(server, "read_status", lambda alias: self.STATUS), \
                mock.patch.object(server, "load_profile", lambda alias: {"model": "A1"}), \
                mock.patch.object(server.slicer, "available", lambda: False), \
                mock.patch.object(server, "DB", None), \
                mock.patch.dict(server.CFG, {"printers": {"a1": 1}, **cfg}):
            return json.loads(server.tool_printer_info({"printer": "a1"})[0]["text"])

    def test_printer_info_orca_cad_flag(self):
        self.assertFalse(self.info({"orca_wake_url": None})["orca_cad"])
        self.assertTrue(self.info({"orca_wake_url": "http://orca-cad/wake"})["orca_cad"])


class AppPage(unittest.TestCase):
    def test_print_settings_needles(self):
        for text in ("Customize", "Set this spool in Filament first", "Send to Orca-Cad", "Re-orient",
                     'id="pspool"', 'id="pcustomrows"'):
            self.assertIn(text, PAGE)
        for text in ("Print settings", "Print now", "3MF files keep the designer's orientation"):
            self.assertIn(text, PAGE)

    def test_no_maker_name_in_new_text(self):
        for pattern in (r'<div class="card" id="psettings".*?</section>',):
            block = re.search(pattern, PAGE, re.S).group(0)
            for word in ("Bambu", "BBL"):
                self.assertNotIn(word, block)

    def test_too_big_note_is_shown_as_is(self):
        en_table = PAGE.split("const EN = [", 1)[1].split("];", 1)[0]
        self.assertNotIn("Too big for this printer", en_table)
        self.assertIn("const enNote", PAGE)

    def test_en_table_print_now_fixes(self):
        en_table = PAGE.split("const EN = [", 1)[1].split("];", 1)[0]
        self.assertIn(r"/copies: da 1 a 20/", en_table)
        self.assertIn("Copies: 1 to 20", en_table)
        self.assertIn(r"/Profilo di .* mancante/", en_table)
        self.assertIn("This printer's profile is missing", en_table)

    def test_app_js_parses(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not on PATH")
        blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", PAGE, re.S)
        self.assertTrue(blocks)
        for i, code in enumerate(blocks):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / f"app{i}.js"
                path.write_text(code)
                run = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)


class LinkFieldSaysWhy(unittest.TestCase):
    def _problem(self, text):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not on PATH")
        fn = re.search(r"function pnLinkProblem.*?\n}\n", PAGE, re.S).group(0)
        run = subprocess.run([node, "-e", fn + "console.log(JSON.stringify(pnLinkProblem(%s)))" % json.dumps(text)],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_unsupported_host_and_bad_text_get_a_message(self):
        self.assertEqual(self._problem("https://example.org/m/1"),
                         "This link isn't supported: paste a Printables link, or download the file and use Upload file.")
        self.assertEqual(self._problem("hello"), "That doesn't look like a link")
        self.assertEqual(self._problem("  "), "")

    def test_server_error_is_shown_inline(self):
        self.assertIn('pnLinkNote(e.message)', PAGE)


if __name__ == "__main__":
    unittest.main()


class SeveralPlates(unittest.TestCase):
    """A request that came out as several plates lists them all (2026-11-23: only the first one showed)."""
    def test_the_app_lists_every_plate_with_print_queue_and_add_all(self):
        html = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()
        for needle in ("pnReadyMany", "paintPlates", 'data-pp="', 'data-pq="', 'data-pall="1"', 'id="pnplates"'):
            self.assertIn(needle, html)
        self.assertIn("(r.plates || []).length > 1", html)
        self.assertIn("pnStartPrint(id, null, printer, PN.plateIds.filter", html)  # printing one queues the rest


class CrashBanner(unittest.TestCase):
    """A script error showed as a black page on an installed app (2026-11-23): it now says what failed."""
    def test_an_uncaught_error_is_shown_with_a_reload_button(self):
        html = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()
        self.assertIn('addEventListener("error"', html)
        self.assertIn("Pygmy hit an error", html)


def _body(name):
    """Source of `function name(...) {...}` in the page, up to the next top-level function."""
    m = re.search(r"\n(?:async )?function %s\(.*?(?=\n(?:async )?function |\n\$\(|\nconst |\nlet )" % name, PAGE, re.S)
    assert m, name
    return m.group(0)


class PrinterDefaultAndAutoSlice(unittest.TestCase):
    """Task 4: the printer picks itself and the slice starts by itself, once, without loading the server."""
    def test_functions_and_last_printer_key_exist(self):
        for needle in ("function pnDefaultPrinter(", "pygmy_last_printer", "function pnAutoSlice(", "function pnSliceKey("):
            self.assertIn(needle, PAGE)

    def test_auto_slice_is_called_from_model_ready_and_the_panel_close_but_not_from_stale(self):
        self.assertIn("pnAutoSlice()", _body("pnModelReady"))
        self.assertIn("pnAutoSlice()", _body("loadPnInfo"))
        self.assertIn("if (closing) pnAutoSlice()", PAGE)
        self.assertNotIn("pnAutoSlice", _body("pnStale"))

    def test_auto_slice_guards_and_has_no_timer(self):
        body = _body("pnAutoSlice")
        self.assertIn("pnEdit", body)
        self.assertIn("PN.slicedKey", body)
        self.assertIn("PN.again = true", body)
        self.assertNotIn("setTimeout(", body)

    def test_poll_reads_again_and_the_slice_button_is_kept_for_errors(self):
        self.assertIn("PN.again", _body("pnApply"))
        self.assertIn("Slice again", PAGE)
        self.assertIn('id="pnslice"', PAGE)

    def test_last_printer_is_stored_where_a_print_starts_and_a_job_is_queued(self):
        self.assertIn("pnRememberPrinter(alias)", _body("pnStartPrint"))
        self.assertIn("pnRememberPrinter(", PAGE.split('$("pnqueue").onclick', 1)[1].split("pnReset()", 1)[0])

    def test_fix_round_1_rules(self):
        self.assertIn("pnDefaultPrinter()", _body("loadNew"))                      # a fresh job gets the default printer
        self.assertIn("PN.slicedKey = null", _body("pnStale"))                     # changed and changed back re-slices
        paint = _body("paintSteps")
        for needle in ("PN.running", "PN.requesting", "PN.fileId"):                # the Slice button rule
            self.assertIn(needle, paint)
        self.assertIn("PN.requesting", _body("pnPoll"))                            # poll ignores records while slice_request is out
        self.assertIn("PN.running || PN.requesting) return", PAGE)                 # no second slice
        self.assertIn("PN.pickerFor = null", PAGE.split('id="platesheet"', 1)[1][:400])  # Cancel on the picker
        self.assertNotIn("PN.again &&", _body("pnApply"))                          # drop by key, not only when again
        self.assertIn("pnRememberPrinter(printer)", PAGE.split('$("pnplates").onclick', 1)[1][:1500])

    def test_fix_round_2_dropped_results_and_printer_change(self):
        apply_ = _body("pnApply")
        self.assertIn("PN.dropped.has(r.file_id)", apply_)      # A: a dropped ready record is ignored
        self.assertIn("PN.dropped ||= new Set()).add(r.file_id)", apply_)
        self.assertIn("PN.dropped", _body("pnStale"))
        self.assertNotIn("pnStale()", _body("selectPrinter"))   # B: the header picker leaves an open job alone (final review 3)


class OnePageLayout(unittest.TestCase):
    """Task 5: one page, summary rows with a pencil, the result block at the bottom."""
    def test_no_step_numbers_and_a_pencil(self):
        self.assertNotIn('class="stepnum"', PAGE)
        self.assertIn("✎", PAGE)
        self.assertIn('data-edit="1"', PAGE)
        self.assertIn('data-edit="2"', PAGE)

    def test_paint_steps_keeps_earlier_summaries(self):
        body = _body("paintSteps")
        self.assertNotIn("n >= cur", body)
        self.assertNotIn("n > cur", body)
        self.assertNotIn("const cur", body)

    def test_link_and_upload_share_the_top_row_and_copies_sit_in_the_model_panel(self):
        step1 = PAGE.index('id="step1"')
        self.assertLess(PAGE.index('id="pnurl"'), step1)
        self.assertLess(PAGE.index('id="mfile"'), step1)
        self.assertGreater(PAGE.index('id="pncopies"'), step1)
        self.assertIn("copies", _body("paintSteps"))

    def test_queue_and_orca_cad_are_links_next_to_print(self):
        for id_ in ("pnprint", "pnqueue", "porca"):
            self.assertIn(f'id="{id_}"', PAGE)
        self.assertLess(PAGE.index('id="porca"'), PAGE.index('id="pnresult"'))  # offered without a slice
        self.assertGreater(PAGE.index('id="porca"'), PAGE.index('id="pnurl"'))
        self.assertEqual(PAGE.count('addEventListener("input", () => { pnStale(); paintSteps(); })'), 1)
        self.assertIn('$("porca").onclick', PAGE)
        self.assertIn('$("pnqueue").onclick', PAGE)

    def test_closing_a_panel_still_slices(self):
        self.assertIn("if (closing) pnAutoSlice()", PAGE)


def _handler(start, end="\n};"):
    h = PAGE[PAGE.index(start):]
    return h[:h.index(end)]


class FinalReview(unittest.TestCase):
    """Final whole-branch review (2026-12-01): one fix wave."""
    def test_1_queueing_an_uploaded_sliced_file_does_not_own_it(self):
        self.assertIn("own: !PN.gcode", _handler('$("pnqueue").onclick'))

    def test_2_ready_open_starts_from_a_clean_job(self):
        h = _handler("button[data-rr]")
        self.assertIn("pnNewModel()", h)
        self.assertLess(h.index("pnNewModel()"), h.index("PN.id = r.id"))
        self.assertLess(h.index("pnNewModel()"), h.index("pnEdit = 4"))

    def test_3_header_picker_leaves_an_open_job_alone(self):
        sel = _body("selectPrinter")
        self.assertIn("if (!PN.id && !PN.fileId)", sel)
        self.assertNotIn("pnStale()", sel)
        self.assertNotIn("loadPnInfo()", sel)

    def test_4_choosing_a_printer_keeps_the_panel_open(self):
        self.assertNotIn("pnEdit = 0", _handler('$("pnprinter").onchange'))

    def test_5_editing_while_slicing_says_so_under_the_result(self):
        self.assertIn("PN.running || PN.sliced", _body("pnProgress"))
        self.assertIn("Slicing again with your changes…", _body("pnStale"))
        self.assertIn("Slicing again with your changes…", _body("pnApply"))
        self.assertNotIn('pnProgress(PN.sliced ?', _body("pnApply"))

    def test_6_new_model_clears_orca_cad_and_copies(self):
        body = _body("pnNewModel")
        self.assertIn("paintPorca()", body)
        self.assertIn('$("pncopies").value = 1', body)

    def test_7_none_fits_counts_printers_that_could_not_be_checked(self):
        gate = _body("pnGcodeGate")
        self.assertIn('"unknown"', gate)
        self.assertIn("none of your online printers matches", gate)
        self.assertIn("none of your printers matches", gate)

    def test_8_thingiverse_links_are_accepted(self):
        # The server takes both; the page text keeps naming Printables only (test_app_html: no "Thingiverse" in the page)
        self.assertIn("(printables|thingiverse)\\.com", PAGE)

    def test_9_plate_picker_only_on_the_print_now_tab(self):
        auto = _body("pnAutoSlice")
        self.assertIn('$("tab-new").offsetParent', auto)
        self.assertLess(auto.index('$("tab-new").offsetParent'), auto.index("openPlatePicker()"))

    def test_10_closing_a_ready_file_says_it_stays_ready(self):
        h = _handler('$("pnclear").onclick')
        self.assertIn("pnEdit === 4", h)
        self.assertIn("It stays in Ready to print", h)

    def test_11_sim_recorder_waits_for_the_result_not_the_hidden_slice_button(self):
        rec = (ROOT / "tools" / "sim" / "record.mjs").read_text()
        self.assertNotIn('click("#pnslice")', rec)
        self.assertNotIn('getElementById("pnslice")', rec)


class SharedCurrentPrinter(unittest.TestCase):
    """Print now follows the one selected printer and shows a switch for it."""
    def test_default_is_the_selected_printer(self):
        self.assertIn("among.includes(PRINTER)) return PRINTER", _body("pnDefaultPrinter"))

    def test_header_switch_opens_the_same_picker_and_shows_the_name(self):
        self.assertIn('id="pnpick"', PAGE)
        self.assertIn('$("pick").onclick = $("pnpick").onclick = showPrinters', PAGE)
        self.assertIn('$("pnpname").textContent', _body("loadQueue"))

    def test_changing_printer_in_print_now_changes_it_everywhere(self):
        self.assertIn("selectPrinter(v)", PAGE.split('$("pnprinter").onchange', 1)[1].split("};", 1)[0])
