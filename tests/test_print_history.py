"""Print history: Pygmy remembers the prints it starts."""
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from pygmy import server  # noqa: E402
from core import commands  # noqa: E402
from tools import print_send  # noqa: E402
from test_filament_newprint import FilamentNewPrint, make_3mf  # noqa: E402


class PrintHistory(FilamentNewPrint):
    def test_record_then_finish_ok(self):
        server.record_print("a1", "cube.3mf", "7")
        self.assertIsNone(server.print_history("a1", 10)[0]["result"])
        server.finish_print("a1", "ok", "cube")
        row = server.print_history("a1", 10)[0]
        self.assertEqual((row["name"], row["result"], row["file_id"]), ("cube.3mf", "ok", "7"))

    def test_finish_failed(self):
        server.record_print("a1", "cube.3mf", "7")
        server.finish_print("a1", "failed", "CUBE.gcode")
        self.assertEqual(server.print_history("a1", 10)[0]["result"], "failed")

    def test_finish_without_open_row_is_noop(self):
        server.finish_print("a1", "ok", "x")
        server.record_print("a1", "x", None)
        server.finish_print("a1", "ok", "x")
        server.finish_print("a1", "failed", "x")  # already closed: stays ok
        self.assertEqual(server.print_history("a1", 10)[0]["result"], "ok")

    def test_history_newest_first_and_limit(self):
        for i in range(3):
            server.record_print("a1", f"f{i}", str(i))
            server.finish_print("a1", "ok", f"f{i}")
        server.record_print("b1", "other", None)
        rows = server.print_history("a1", 2)
        self.assertEqual([r["name"] for r in rows], ["f2", "f1"])
        self.assertEqual(set(rows[0]), {"name", "started", "result", "file_id"})

    def test_prune_keeps_history_files(self):
        """The real upload path prunes: a file in history survives a tiny cap."""
        server.CFG.update(printers={"a1": 1}, tokens={}, control=True)
        server.library.setup(str(Path(self.tmp.name) / "files"), cap_bytes=len(make_3mf()) + 1)
        first = server.upload_file("a.gcode.3mf", make_3mf())["file_id"]
        server.record_print("a1", "a.gcode.3mf", first)
        server.upload_file("b.gcode.3mf", make_3mf())
        self.assertTrue(server.library.exists(first))
        self.assertEqual(server.history_file_ids(), {str(first)})

    def test_prune_drops_an_older_duplicate_and_keeps_the_newest(self):
        server.CFG.update(printers={"a1": 1}, tokens={}, control=True)
        server.library.setup(str(Path(self.tmp.name) / "files"), cap_bytes=2 * len(make_3mf()) + 1)
        old = server.upload_file("a.gcode.3mf", make_3mf())["file_id"]
        server.record_print("a1", "a.gcode.3mf", old)
        new = server.upload_file("a.gcode.3mf", make_3mf())["file_id"]
        server.record_print("a1", "A.gcode", new)  # same job as the first, newer
        server.upload_file("c.gcode.3mf", make_3mf())
        self.assertFalse(server.library.exists(old))
        self.assertTrue(server.library.exists(new))
        self.assertEqual(server.reachable_file_ids(), {new})

    def run_track(self, name, *states, snapshot_name=None):
        server.LAST_STATE.pop("a1", None)
        for state in states:
            server.track_plate("a1", state, snapshot_name)

    def test_track_plate_closes_row(self):
        server.record_print("a1", "cube.gcode.3mf", "1")
        self.run_track("cube", "RUNNING", "FINISH", snapshot_name="cube")
        self.assertEqual(server.print_history("a1", 1)[0]["result"], "ok")

    def test_external_print_does_not_close_pygmy_row(self):
        server.record_print("a1", "cube.gcode.3mf", "1")
        self.run_track("x", "RUNNING", "FINISH", snapshot_name="other")
        self.assertIsNone(server.print_history("a1", 1)[0]["result"])

    def test_restart_then_finish_closes_row(self):
        server.record_print("a1", "cube.gcode.3mf", "1")
        self.run_track("cube", "FINISH", snapshot_name="Cube")
        self.assertEqual(server.print_history("a1", 1)[0]["result"], "ok")

    def test_prepare_to_failed_closes_row(self):
        server.record_print("a1", "cube.gcode.3mf", "1")
        self.run_track("cube", "PREPARE", "FAILED", snapshot_name="cube")
        self.assertEqual(server.print_history("a1", 1)[0]["result"], "failed")

    def test_new_record_retires_older_open_row(self):
        server.record_print("a1", "cube", "1")
        server.record_print("a1", "cube", "2")
        server.finish_print("a1", "ok", "cube")
        rows = server.print_history("a1", 10)
        self.assertEqual([r["result"] for r in rows], ["ok", None])

    def test_unconfirmed_start_is_recorded(self):
        fid = server.upload_file("a.gcode.3mf", make_3mf())["file_id"]
        with mock.patch.object(commands, "wait_for_outcome", return_value=("IDLE", False)), \
                mock.patch.object(server.ftps, "upload"), mock.patch.object(print_send, "check_fingerprint"):
            out = server.execute("a1", "start", {"file_id": fid}, "key-unconfirmed1")
        self.assertEqual(out["outcome"], "unknown", out)
        row = server.print_history("a1", 1)[0]
        self.assertEqual((row["name"], row["result"], row["file_id"]), ("a.gcode.3mf", None, str(fid)))


if __name__ == "__main__":
    unittest.main()
