"""prepare_reprint: print a file again from the printer, else from Pygmy's copy. Run: python3 -m unittest tests.test_reprint"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))
from testkit import server  # noqa: E402
import printer_link  # noqa: E402
from test_pygmy_print_start import PrintStartTest, make_3mf, payload  # noqa: E402
from core import commands  # noqa: E402
from tools import files, print_start  # noqa: E402


class ReprintTest(PrintStartTest):
    # Inherits setUp (fake A1 link, DB, library); its own tests are skipped by overriding the loader below.
    def setUp(self):
        super().setUp()
        server.PRINTER_FILES.clear()
        spawn = mock.patch.object(files, "PF_SPAWN", lambda fn: None)  # no background read: the cache is set by hand
        spawn.start()
        self.addCleanup(spawn.stop)
        dl = mock.patch.object(server.ftps, "download", return_value=make_3mf())
        self.download = dl.start()
        self.addCleanup(dl.stop)

    def reprint(self, name="cubo.gcode.3mf"):
        return server.tool_prepare_reprint({"printer": "a1", "name": name})

    def listing(self, files):
        server.PRINTER_FILES["a1"] = {"files": files, "error": None, "at": 9e18, "gen": 0, "running": False}

    def capture(self, *a, **_):
        self.msg = printer_link.project_file(*a)
        return self.started()

    def sent(self):
        return self.link.start_print.call_args

    def test_reprint_bambu_on_printer_no_upload(self):
        self.listing([{"name": "cubo.gcode.3mf", "path": "cache/cubo.gcode.3mf", "when": 1, "result": None, "on_printer": True}])
        token = payload(self.reprint())["confirm_token"]
        self.download.assert_called_once()
        self.assertEqual(self.download.call_args[0][2], "cache/cubo.gcode.3mf")
        self.confirm(token)
        self.upload_ftp.assert_not_called()
        self.assertEqual(self.sent().args[0], "cache/cubo.gcode.3mf")
        self.assertEqual(server.print_history("a1", 5)[0]["name"], "cubo.gcode.3mf")

    def test_reprint_without_listing_tries_the_printer(self):
        self.reprint()
        self.assertEqual(self.download.call_args[0][2], "cubo.gcode.3mf")

    def test_reprint_bambu_library_fallback(self):
        file_id = self.upload()["file_id"]
        server.record_print("a1", "cubo.gcode.3mf", file_id)
        self.listing([])
        token = payload(self.reprint())["confirm_token"]
        self.confirm(token)
        self.upload_ftp.assert_called_once()
        self.assertEqual(server.print_history("a1", 5)[0]["file_id"], str(file_id))

    def test_reprint_damaged_printer_copy_uses_the_library(self):
        # A P2S served a file of zeros for files it lists: Pygmy's own copy prints the same job.
        file_id = self.upload()["file_id"]
        server.record_print("a1", "cubo.gcode.3mf", file_id)
        self.listing([{"name": "cubo.gcode.3mf", "path": "cubo.gcode.3mf", "when": 1, "result": None, "on_printer": True}])
        self.download.return_value = b"\x00" * 4096
        token = payload(self.reprint())["confirm_token"]
        self.confirm(token)
        self.upload_ftp.assert_called_once()

    def test_reprint_damaged_printer_copy_without_library_says_why(self):
        self.listing([{"name": "cubo.gcode.3mf", "path": "cubo.gcode.3mf", "when": 1, "result": None, "on_printer": True}])
        self.download.return_value = b"\x00" * 4096
        with self.assertRaisesRegex(server.ToolError, "is damaged, and Pygmy has no copy"):
            self.reprint()

    def test_reprint_nothing_left_says_why(self):
        self.listing([])
        with self.assertRaisesRegex(server.ToolError, "no longer on .* and Pygmy has no copy"):
            self.reprint()

    def test_reprint_klipper(self):
        link = mock.Mock(spec=server.MoonrakerLink)
        link.snapshot.side_effect = lambda: json.loads(json.dumps(self.state))
        link.start_print.side_effect = self.started
        self.listing([{"name": "cubo.gcode", "path": "cubo.gcode", "when": 1, "result": "ok", "on_printer": True},
                      {"name": "gone.gcode", "path": None, "when": 1, "result": "ok", "on_printer": False}])
        with mock.patch.dict(self.app.links, a1=link), mock.patch.object(commands, "load_profile", return_value={**server.PROFILE, "kind": "moonraker"} if hasattr(server, "PROFILE") else {"kind": "moonraker", "supports": {"start": True}, "limits": {}}):
            with self.assertRaisesRegex(server.ToolError, "no longer on"):
                self.reprint("gone.gcode")
            token = payload(self.reprint("cubo.gcode"))["confirm_token"]
            self.confirm(token)
        link.start_print.assert_called_once_with("cubo.gcode")
        link.upload.assert_not_called()

    def test_reprint_refused_while_busy(self):
        for state, word in (("RUNNING", "printing"), ("PAUSE", "paused")):
            self.state["state"] = state
            with self.subTest(state=state), self.assertRaisesRegex(server.ToolError, word):
                self.reprint()
        self.download.assert_not_called()

    def test_reprint_odd_name(self):
        for name in ("../x.3mf", "a/b.3mf", "", "a\nb.3mf", None):
            with self.subTest(name=name), self.assertRaisesRegex(server.ToolError, "Invalid file name"):
                self.reprint(name)
        self.download.assert_not_called()

    def test_reprint_records_history(self):
        self.listing([{"name": "cubo.gcode.3mf", "path": "cubo.gcode.3mf", "when": 1, "result": None, "on_printer": True}])
        self.confirm(payload(self.reprint())["confirm_token"])
        self.assertEqual(len(server.print_history("a1", 5)), 1)
        self.assertEqual(server.PRINTER_FILES["a1"]["at"], 0)  # cache invalidated

    def test_reprint_names_the_job_like_the_file_and_finish_closes_it(self):
        self.listing([{"name": "x.gcode.3mf", "path": "cache/x.gcode.3mf", "when": 1, "result": None, "on_printer": True}])
        self.download.return_value = make_3mf()
        self.link.start_print.side_effect = self.capture
        self.confirm(payload(self.reprint("x.gcode.3mf"))["confirm_token"])
        job = self.msg["print"]
        self.assertEqual((job["subtask_name"], job["url"]), ("x", "ftp://cache/x.gcode.3mf"))
        server.track_plate("a1", "RUNNING", "x")
        server.track_plate("a1", "FINISH", job["subtask_name"])
        self.assertEqual(server.print_history("a1", 1)[0]["result"], "ok")

    def test_reprint_odd_name_goes_through(self):
        name = "Box v2 (0.2mm) #1 \u00e8.gcode.3mf"
        self.listing([{"name": name, "path": "cache/" + name, "when": 1, "result": None, "on_printer": True}])
        self.link.start_print.side_effect = self.capture
        self.confirm(payload(self.reprint(name))["confirm_token"])
        job = self.msg["print"]
        self.assertEqual((job["subtask_name"], job["url"]), ("Box v2 (0.2mm) #1 \u00e8", "ftp://cache/" + name))

    def test_reprint_unreadable_slice_info_still_picks_the_ams(self):
        self.state["ams"] = [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF"}]}]
        self.state["vt_tray"] = [{"id": 254, "tray_type": "PETG"}]
        data = make_3mf()
        self.assertEqual(server.filaments_of(data)[0]["type"], "PLA")
        broken = data.replace(b"slice_info.config", b"slice_info.confiX")  # names in the zip differ: unreadable
        self.assertEqual(server.filaments_of(broken), [])
        job = {"name": "c", "path": "c.3mf", "plate": 1, "filament": "PLA", "filaments": []}
        raw = server.read_status("a1")
        expected = server.feed_for({"filament": "PLA"}, raw, None)[0]
        server.send_reprint("a1", job, raw)
        self.assertEqual(self.sent().args[1], (expected,))
        self.assertNotEqual(expected, 254)

    def test_reprint_network_and_login_errors_refuse_with_their_reason(self):
        self.listing([{"name": "cubo.gcode.3mf", "path": "cache/cubo.gcode.3mf", "when": 1, "result": None, "on_printer": True}])
        file_id = self.upload()["file_id"]
        server.record_print("a1", "cubo.gcode.3mf", file_id)  # a library copy exists: it must not mask the error
        for exc, word in ((server.ftps.NetworkError("download failed: reset"), "reset"),
                          (server.ftps.LoginError("The printer refused the access code"), "access code")):
            self.download.side_effect = exc
            with self.subTest(exc=exc), self.assertRaisesRegex(server.ToolError, f"Could not read cubo.gcode.3mf.*{word}"):
                self.reprint()

    def test_reprint_not_found_tries_next_path_then_library(self):
        self.download.side_effect = server.ftps.NotFoundError("550 gone")
        file_id = self.upload()["file_id"]
        server.record_print("a1", "cubo.gcode.3mf", file_id)
        payload(self.reprint())
        self.assertEqual([c[0][2] for c in self.download.call_args_list], ["cubo.gcode.3mf", "cache/cubo.gcode.3mf"])

    def test_reprint_waits_for_the_listing_read_then_says_busy(self):
        self.listing([{"name": "cubo.gcode.3mf", "path": "cubo.gcode.3mf", "when": 1, "result": None, "on_printer": True}])
        lock = server.ftps_lock("a1")
        with mock.patch.object(print_start, "FTPS_WAIT", 0.05), lock:
            with self.assertRaisesRegex(server.ToolError, "is busy reading its files, try again in a moment"):
                self.reprint()
        self.download.assert_not_called()
        payload(self.reprint())  # free again
        self.assertFalse(lock.locked())

    def test_reprint_klipper_subfolder(self):
        link = mock.Mock(spec=server.MoonrakerLink)
        link.snapshot.side_effect = lambda: json.loads(json.dumps(self.state))
        link.start_print.side_effect = self.started
        self.listing([{"name": "dir/x.gcode", "path": "dir/x.gcode", "when": 1, "result": "ok", "on_printer": True}])
        with mock.patch.dict(self.app.links, a1=link), mock.patch.object(commands, "load_profile", return_value={"kind": "moonraker", "supports": {"start": True}, "limits": {}}):
            with self.assertRaisesRegex(server.ToolError, "no longer on"):
                self.reprint("dir/y.gcode")
            self.confirm(payload(self.reprint("dir/x.gcode"))["confirm_token"])
        link.start_print.assert_called_once_with("dir/x.gcode")

    def test_reprint_refused_when_locked_before_download(self):
        self.listing([])
        with mock.patch.object(commands, "assert_unlocked", side_effect=server.ToolError("recheck first")):
            with self.assertRaisesRegex(server.ToolError, "recheck first"):
                self.reprint()
        self.download.assert_not_called()


for _name in [n for n in dir(PrintStartTest) if n.startswith("test_")]:
    setattr(ReprintTest, _name, None)  # only the reprint tests run here

if __name__ == "__main__":
    unittest.main()
