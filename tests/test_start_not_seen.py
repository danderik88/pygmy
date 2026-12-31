"""A start the printer never ran says what the printer did. Run: python3 -m unittest discover -s tests"""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from testkit import FakeLink as Reporting, installed, make_app, server  # noqa: E402
from core import commands  # noqa: E402
from tools import filament, print_send, print_start  # noqa: E402

UPLOAD = {"name": "air_test.gcode.3mf"}


class FakeLink:
    def __init__(self, start_reply=None):
        self.start_reply = start_reply


def note(raw):
    with mock.patch.object(print_send, "read_status", return_value=raw), mock.patch.object(print_send, "load_upload", return_value=UPLOAD):
        return server.start_not_seen_note("alpha", {"file_id": 7})


def note_with_reply(raw, start_reply):
    link = FakeLink(start_reply)
    with mock.patch.object(print_send, "read_status", return_value=raw), \
            mock.patch.object(print_send, "load_upload", return_value=UPLOAD), \
            mock.patch.object(print_send, "link_of", return_value=link):
        return server.start_not_seen_note("alpha", {"file_id": 7})


class StartNotSeenNote(unittest.TestCase):
    def test_job_received_but_file_not_loaded(self):
        text = note({"state": "IDLE", "subtask_name": "air_test"})
        self.assertIn("received the job", text)
        self.assertIn("rejected the file", text)

    def test_command_ignored(self):
        text = note({"state": "FINISH", "subtask_name": "old_job"})
        self.assertEqual(text, "the printer is still FINISH: it did not start the job")

    def test_print_error_is_named(self):
        self.assertIn("print error 50348044", note({"state": "IDLE", "subtask_name": "air_test", "print_error": 50348044}))

    def test_no_note_while_the_printer_is_busy(self):
        self.assertEqual(note({"state": "RUNNING", "subtask_name": "air_test"}), "")

    def test_no_note_when_the_status_cannot_be_read(self):
        with mock.patch.object(print_send, "read_status", side_effect=server.ToolError("offline")):
            self.assertEqual(server.start_not_seen_note("alpha", {"file_id": 7}), "")

    def test_printer_answered_fail_without_reason(self):
        text = note_with_reply({"state": "IDLE", "subtask_name": "air_test"}, {"result": "fail", "at": time.time()})
        self.assertIn('answered the start with result "fail"', text)
        self.assertIn("no reason", text)

    def test_printer_answered_fail_with_reason(self):
        text = note_with_reply({"state": "IDLE", "subtask_name": "air_test"}, {"result": "fail", "reason": "bad mapping", "at": time.time()})
        self.assertIn("(reason: bad mapping)", text)

    def test_stale_reply_leaves_note_unchanged(self):
        base = note({"state": "IDLE", "subtask_name": "air_test"})
        text = note_with_reply({"state": "IDLE", "subtask_name": "air_test"}, {"result": "fail", "at": time.time() - 600})
        self.assertEqual(text, base)

    def test_no_reply_leaves_note_unchanged(self):
        base = note({"state": "IDLE", "subtask_name": "air_test"})
        text = note_with_reply({"state": "IDLE", "subtask_name": "air_test"}, None)
        self.assertEqual(text, base)


START_UPLOAD = {"name": "air_test.gcode.3mf", "weight_g": 10, "filament": "PLA", "nozzle": 0.4, "time_s": 600}


def prepare_summary(ams_units, feed_note=None, args=None, filaments=None, raw=None, db=None):
    captured = {}

    def fake_issue_token(app, alias, action, params, summary, photo_url=None, **_sheet):
        captured["summary"] = summary
        return []

    patches = {
        "require_support": mock.DEFAULT, "assert_unlocked": mock.DEFAULT,
        "blocked_reason": None, "load_profile": {},
    }
    file_and_spools = {
        "load_upload": START_UPLOAD, "upload_color": None, "check_compatible": None, "plate_mismatch": None,
        "filament_note": "", "feed_for": (0, feed_note), "store_photo": "url", "stored_feed": None, "start_photo_on": True,
        "snapshot_jpeg": b"jpg", "image_content": {}, "spool_sheet": {},  # the sheet's spool rows are covered by test_spool_confirm
    }
    # each value is what the patched function returns (a bare dict would replace the function itself)
    patches = {k: v if v is mock.DEFAULT else mock.Mock(return_value=v) for k, v in patches.items()}
    status = {"state": "IDLE", "ams_units": ams_units, **(raw or {})}
    app = make_app(db=db, links={"alpha": Reporting(status)}, cfg={"printers": {"alpha": 1}, "tokens": {}, "control": True})
    with installed(app), mock.patch.multiple(commands, **patches), \
            mock.patch.multiple(print_start, **{k: mock.Mock(return_value=v) for k, v in file_and_spools.items()}), \
            mock.patch.object(filament, "upload_filaments", return_value=filaments or []), \
            mock.patch.object(server.library, "read", side_effect=FileNotFoundError), \
            mock.patch.object(commands, "issue_token", side_effect=fake_issue_token):
        server.tool_prepare_print_start({"printer": "alpha", "file_id": 7, **(args or {})})
    return captured["summary"]


class PrepareDryingNote(unittest.TestCase):
    def test_drying_unit_is_named(self):
        text = prepare_summary([{"unit": "A", "drying": False}, {"unit": "HT", "drying": True}])
        self.assertIn("AMS HT is drying", text)
        self.assertNotIn("AMS A is drying", text)

    def test_no_note_without_drying(self):
        self.assertNotIn("is drying", prepare_summary([{"unit": "A", "drying": False}]))


class PrepareColourNote(unittest.TestCase):
    def test_colour_note_is_shown(self):
        text = prepare_summary([], feed_note="the file asks for PETG #0ACC38, none loaded in that colour: using A4 PETG #17A040")
        self.assertIn("Colour: the file asks for", text)

    def test_no_colour_note(self):
        self.assertNotIn("Colour:", prepare_summary([], feed_note=None))


AMS_UNITS = {"ams": [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA"}, {"id": 1, "tray_type": "PETG"}]}]}
PETG = [{"id": 1, "type": "PETG", "color": "#000000"}]


class PrepareSlot(unittest.TestCase):
    def test_slot_is_chosen_and_stored_like_print_now(self):
        db = mock.Mock()
        text = prepare_summary([], args={"slot": "A2"}, filaments=PETG, raw=AMS_UNITS, db=db)
        self.assertIn("Slot: A2 (chosen).", text)
        db.execute.assert_called_once_with("UPDATE uploads SET feed=? WHERE file_id=?", ("[1]", 7))
        db.commit.assert_called_once()

    def test_slot_holding_another_material_is_refused(self):
        with self.assertRaises(server.ToolError) as ctx:
            prepare_summary([], args={"slot": "A1"}, filaments=PETG, raw=AMS_UNITS, db=mock.Mock())
        self.assertIn("Slot A1 holds PLA, the file needs PETG", str(ctx.exception))

    def test_slot_needs_a_one_filament_file(self):
        two = [{"id": 1, "type": "PETG"}, {"id": 2, "type": "PLA"}]
        with self.assertRaises(server.ToolError) as ctx:
            prepare_summary([], args={"slot": "A2"}, filaments=two, raw=AMS_UNITS, db=mock.Mock())
        self.assertIn("one-filament", str(ctx.exception))


def wait(start_reply, timeout_s):
    link = FakeLink(start_reply)
    reads = {"read_status": mock.Mock(return_value={"connected": True, "state": "IDLE", "subtask_name": "air_test"}), "link_of": mock.Mock(return_value=link)}
    with mock.patch.multiple(commands, **reads), mock.patch.multiple(print_send, **reads), \
            mock.patch.object(print_send, "load_upload", return_value=UPLOAD), \
            mock.patch.object(commands, "load_profile", return_value={"start_timeout_s": timeout_s}):
        began = time.monotonic()
        result = server.wait_for_outcome("alpha", "start", {"file_id": 7})
        elapsed = time.monotonic() - began
        return result, elapsed, server.start_not_seen_note("alpha", {"file_id": 7})


class StartFailEndsWait(unittest.TestCase):
    def test_fail_reply_ends_the_wait(self):
        (state, seen), elapsed, detail = wait({"at": time.time(), "result": "fail"}, 30)
        self.assertFalse(seen)
        self.assertLess(elapsed, 3)
        self.assertIn('answered the start with result "fail"', detail)

    def test_success_reply_keeps_waiting(self):
        (state, seen), elapsed, _ = wait({"at": time.time(), "result": "success"}, 1)
        self.assertFalse(seen)
        self.assertGreaterEqual(elapsed, 1)

    def test_old_fail_reply_keeps_waiting(self):
        (_, _), elapsed, _ = wait({"at": time.time() - 600, "result": "fail"}, 1)
        self.assertGreaterEqual(elapsed, 1)


if __name__ == "__main__":
    unittest.main()
