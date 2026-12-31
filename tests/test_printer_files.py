"""printer_files: a printer's recent files merged with Pygmy's own history, read in the background."""
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from pygmy import server  # noqa: E402
import test_filament_newprint as base  # noqa: E402
from test_filament_newprint import make_3mf  # noqa: E402
from tools import files  # noqa: E402

NOW = time.time()


def body(reply):
    return json.loads(reply[-1]["text"])


def entry(name, age, folder=""):
    return {"name": name, "path": f"{folder}{name}", "mtime": NOW - age, "size": 10}


class PrinterFiles(unittest.TestCase):
    def setUp(self):
        base.FilamentNewPrint.setUp(self)
        server.PRINTER_FILES.clear()
        self.queue = []  # background reads wait here until a test runs them
        patcher = mock.patch.object(files, "PF_SPAWN", lambda fn: self.queue.append(fn))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.link.host, self.link.access_code, self.link.fingerprint_dir = "192.0.2.5", "12345678", self.tmp.name
        self.listing = [entry("cube.gcode.3mf", 100), entry("old.gcode.3mf", 900, "cache/")]
        self.calls = 0

        def fake_list(host, code, check_cert=None, **kw):
            self.calls += 1
            if isinstance(self.listing, Exception):
                raise self.listing
            return list(self.listing)
        patcher = mock.patch.object(server.ftps, "list_files", fake_list)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_reads(self):
        while self.queue:
            self.queue.pop(0)()

    def files(self, **args):
        return body(server.tool_printer_files({"printer": "a1", **args}))

    def settled(self, **args):
        self.files(**args)
        self.run_reads()
        return self.files(**args)

    def test_files_bambu_merges_history_result(self):
        fid = server.upload_file("cube.gcode.3mf", make_3mf())["file_id"]
        server.record_print("a1", "Cube.gcode.3mf", fid)
        server.finish_print("a1", "failed", "cube")
        out = self.settled()
        self.assertIsNone(out["note"])
        self.assertIs(out["reading"], False)
        first = out["files"][0]
        self.assertEqual((first["name"], first["path"], first["result"], first["on_printer"], first["file_id"]),
                         ("cube.gcode.3mf", "cube.gcode.3mf", "failed", True, str(fid)))
        self.assertEqual(out["files"][1]["path"], "cache/old.gcode.3mf")
        self.assertIsNone(out["files"][1]["result"])

    def test_history_only_needs_a_library_copy(self):
        fid = server.upload_file("gone.gcode.3mf", make_3mf())["file_id"]
        server.record_print("a1", "gone.gcode.3mf", fid)
        server.record_print("a1", "nocopy.gcode.3mf", "999")
        out = self.settled()
        by = {f["name"]: f for f in out["files"]}
        self.assertFalse(by["gone.gcode.3mf"]["on_printer"])
        self.assertIsNone(by["gone.gcode.3mf"]["path"])
        self.assertNotIn("nocopy.gcode.3mf", by)

    def test_files_klipper_from_history(self):
        link = server.LINKS["a1"] = server.MoonrakerLink("a1", "192.0.2.7", api_key="k", port=1)
        jobs = [{"filename": "a.gcode", "end_time": NOW - 10, "status": "completed"},
                {"filename": "b.gcode", "end_time": NOW - 20, "status": "cancelled"},
                {"filename": "c.gcode", "end_time": NOW - 30, "status": "klippy_shutdown"},
                {"filename": "d.gcode", "end_time": NOW - 40, "status": "completed"}]

        def request(method, path, **query):
            if path == "/server/history/list":
                return {"result": {"jobs": jobs}}
            return {"result": [{"path": "a.gcode"}, {"path": "b.gcode"}, {"path": "c.gcode"}]}
        with mock.patch.object(link, "_request", request):
            out = self.settled()
        got = [(f["name"], f["result"], f["on_printer"]) for f in out["files"]]
        self.assertEqual(got, [("a.gcode", "ok", True), ("b.gcode", "failed", True), ("c.gcode", None, True)])
        self.assertEqual(self.calls, 0)

    def test_files_dedupes_by_name_latest_wins(self):
        self.listing = [entry("cube.gcode.3mf", 100), entry("CUBE.3mf", 500, "cache/")]
        server.record_print("a1", "cube.gcode.3mf", None)
        server.finish_print("a1", "failed", "cube")
        server.record_print("a1", "cube.gcode.3mf", None)
        server.finish_print("a1", "ok", "cube")
        out = self.settled()
        self.assertEqual(len(out["files"]), 1)
        self.assertEqual(out["files"][0]["result"], "ok")
        self.assertEqual(out["files"][0]["path"], "cube.gcode.3mf")

    def test_files_limit_and_all(self):
        self.listing = [entry(f"f{i}.gcode.3mf", i * 10) for i in range(8)]
        self.assertEqual(len(self.settled()["files"]), 5)
        self.assertEqual(len(self.files(limit=2)["files"]), 2)
        self.assertEqual(len(self.files(limit=0)["files"]), 8)
        self.assertEqual([f["name"] for f in self.files(limit=3)["files"]], ["f0.gcode.3mf", "f1.gcode.3mf", "f2.gcode.3mf"])

    def test_first_call_returns_history_at_once_with_a_note(self):
        server.record_print("a1", "cube.gcode.3mf", None)
        out = self.files()
        self.assertEqual(out["note"], "Reading the files on a1…")
        self.assertIs(out["reading"], True)
        self.assertEqual([f["name"] for f in out["files"]], ["cube.gcode.3mf"])
        self.assertEqual(self.calls, 0)
        self.assertEqual(len(self.queue), 1)

    def test_files_cached(self):
        self.settled()
        self.files()
        self.files()
        self.assertEqual((self.calls, self.queue), (1, []))

    def test_only_one_refresh_at_a_time(self):
        self.files()
        self.files()
        self.assertEqual(len(self.queue), 1)

    def test_stale_cache_is_served_while_it_refreshes(self):
        self.settled()
        server.PRINTER_FILES["a1"]["at"] -= 61
        out = self.files()
        self.assertEqual(len(out["files"]), 2)
        self.assertIsNone(out["note"])
        self.assertIs(out["reading"], True)  # the app asks again until the fresh listing is in
        self.assertEqual(len(self.queue), 1)
        self.files()
        self.assertEqual(len(self.queue), 1)
        self.listing = [entry("new.gcode.3mf", 1)]
        self.run_reads()
        out = self.files()
        self.assertEqual([f["name"] for f in out["files"]], ["new.gcode.3mf"])
        self.assertIs(out["reading"], False)

    def test_invalidate_refreshes_on_next_call(self):
        self.settled()
        server.invalidate_printer_files("a1")
        self.assertEqual(len(self.files()["files"]), 2)  # still served
        self.assertEqual(len(self.queue), 1)

    def test_invalidate_beats_a_read_in_flight(self):
        self.files()
        server.invalidate_printer_files("a1")
        self.run_reads()  # the old read lands after the invalidation: it must not count as fresh
        self.files()
        self.assertEqual(len(self.queue), 1)

    def test_a_hung_read_is_given_up_and_cannot_overwrite_a_newer_one(self):
        self.files()
        hung = self.queue.pop()
        self.files()
        self.assertEqual(self.queue, [])  # still reading: no second read yet
        server.PRINTER_FILES["a1"]["started"] -= files.PF_DEAD + 1
        self.files()
        self.assertEqual(len(self.queue), 1)  # the dead read no longer blocks a new one
        self.run_reads()
        self.listing = [entry("stale.gcode.3mf", 1)]
        hung()  # the old read finally returns
        self.assertEqual([f["name"] for f in self.files()["files"]], ["cube.gcode.3mf", "old.gcode.3mf"])
        self.assertEqual(self.queue, [])

    def test_unexpected_error_shows_only_its_class(self):
        self.listing = ValueError("secret detail")
        with mock.patch.object(files.traceback, "print_exc") as log:
            out = self.settled()
        self.assertEqual(out["note"], "Could not read the files on a1: unexpected error (ValueError)")
        log.assert_called_once()

    def test_spawn_failure_returns_history_with_a_note(self):
        server.record_print("a1", "cube.gcode.3mf", None)

        def broken(fn):
            raise RuntimeError("can't start new thread")
        with mock.patch.object(files, "PF_SPAWN", broken), mock.patch.object(files.traceback, "print_exc"):
            out = self.files()
        self.assertEqual(out["note"], "Could not read the files on a1: could not start a background read")
        self.assertEqual([f["name"] for f in out["files"]], ["cube.gcode.3mf"])
        self.assertFalse(server.PRINTER_FILES["a1"]["running"])

    def test_late_read_for_a_removed_printer_is_dropped(self):
        self.files()
        server.PRINTER_FILES.pop("a1")
        self.run_reads()  # must not raise
        self.assertNotIn("a1", server.PRINTER_FILES)

    def test_files_printer_unreachable_keeps_history(self):
        server.record_print("a1", "cube.gcode.3mf", None)
        self.listing = server.ftps.NetworkError("timed out")
        out = self.settled()
        self.assertEqual(out["note"], "Could not read the files on a1: timed out")
        self.assertEqual([f["name"] for f in out["files"]], ["cube.gcode.3mf"])

    def test_failed_refresh_keeps_last_good_listing(self):
        self.settled()
        server.PRINTER_FILES["a1"]["at"] -= 61
        self.listing = server.ftps.LoginError("access code refused")
        self.files()
        self.run_reads()
        out = self.files()
        self.assertEqual(out["note"], "Could not read the files on a1: access code refused")
        self.assertEqual(len(out["files"]), 2)

    def test_note_uses_the_display_name(self):
        with mock.patch.object(files, "app_names_models", lambda app: ({"a1": "Bravo"}, {})):
            self.assertEqual(self.files()["note"], "Reading the files on Bravo…")

    def test_files_unknown_printer_says_why(self):
        with self.assertRaises(server.ToolError) as cm:
            server.tool_printer_files({"printer": "nope"})
        self.assertIn("Unknown printer", str(cm.exception))

    def test_bad_limit_says_why(self):
        for bad in (-1, "5", True):
            with self.assertRaises(server.ToolError):
                server.tool_printer_files({"printer": "a1", "limit": bad})

    def test_registered_as_a_read_tool(self):
        self.assertIn("printer_files", server.TOOLS)
        self.assertFalse(server.TOOLS["printer_files"][3])


if __name__ == "__main__":
    unittest.main()
