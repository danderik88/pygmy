"""prepare_answer / confirm_answer: answer a printer prompt with the buttons Bambu gives it."""
import json
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from pygmy import server  # noqa: E402
import test_pygmy_direct as direct_tests  # noqa: E402
from tools import options  # noqa: E402

PROFILE = {"command_timeout_s": 0.3, "supports": {"stop": True, "start": True}}


class AnswerTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        (tmp / "a1.json").write_text(json.dumps(PROFILE))
        server.CFG.update(printers={"a1": 1}, tokens={}, control=True, profiles=str(tmp))
        server.open_db(str(tmp / "state.db"))
        self.link = server.LINKS["a1"] = direct_tests.FakeLink(state="PAUSE")
        self.link.serial = "03919A000000000"
        self.link.feed({"print": {"print_error": 0x07FF8007, "job_id": "77", "subtask_id": "88"}})

    def tearDown(self):
        server.DB.close()
        server.LINKS.clear()
        server.CFG.pop("control", None)
        self.tmp.cleanup()

    def prepare(self, action, code="07FF8007"):
        return json.loads(server.tool_prepare_answer({"printer": "a1", "code": code, "action": action})[0]["text"])

    def confirm(self, token):
        return server.tool_confirm_answer({"printer": "a1", "token": token,
                                           "idempotency_key": "key-" + secrets.token_hex(6)})

    def test_attention_lists_answers(self):
        item = server.status_dict({"printer": "a1"})["attention"][0]
        self.assertEqual(item["answers"], [{"id": 7, "label": "Filament extruded, continue"},
                                           {"id": 8, "label": "Not extruded yet, retry"}])
        self.assertEqual(item["actions"], ["resume", "stop", "ignore"])

    def test_confirm_sends_ams_control_done(self):
        text = self.prepare(7)
        self.assertIn("Filament extruded, continue", text["summary"])
        self.assertEqual(json.loads(self.confirm(text["confirm_token"])[0]["text"])["outcome"], "sent")
        self.assertEqual(self.link.published[-1]["print"]["command"], "ams_control")
        self.assertEqual(self.link.published[-1]["print"]["param"], "done")

    def test_answer_forgets_homing(self):
        server.AXES["a1"] = {"x": True}
        self.addCleanup(server.AXES.clear)
        self.confirm(self.prepare(7)["confirm_token"])
        self.assertNotIn("a1", server.AXES)

    def test_resume_type_carries_err_and_job(self):
        payload = options.ANSWER_PAYLOADS[2]({"full_code": "0500400E"}, {"job_id": "77"})
        self.assertEqual(payload["print"], {"command": "resume", "err": "0500400E", "param": "reserve", "job_id": "77"})

    def test_clean_print_error_payload(self):
        payload = options.ANSWER_PAYLOADS[11]({"full_code": "07FF8007"}, {"subtask_id": "88"})
        self.assertEqual(payload["print"], {"command": "clean_print_error", "subtask_id": "88", "print_error": 0x07FF8007})

    def test_code_cleared_refuses(self):
        text = self.prepare(7)
        self.link.feed({"print": {"print_error": 0}})
        with self.assertRaises(server.ToolError) as cm:
            self.confirm(text["confirm_token"])
        self.assertIn("non lo chiede più", str(cm.exception))
        self.assertEqual(self.link.published, [])

    def test_action_outside_fault_actions_refused(self):
        for action in (9, 6, 999):
            with self.assertRaises(server.ToolError):
                self.prepare(action)

    def test_unknown_code_refused(self):
        with self.assertRaises(server.ToolError):
            self.prepare(7, code="DEADBEEF")

    def test_klipper_refused(self):
        server.LINKS["a1"] = server.MoonrakerLink.__new__(server.MoonrakerLink)
        with self.assertRaises(server.ToolError):
            self.prepare(7)

    def test_registered(self):
        for name in ("prepare_answer", "confirm_answer"):
            self.assertIn(name, server.TOOLS)
        self.assertIn(server.CONFIRM_RULE, server.TOOLS["confirm_answer"][1])


if __name__ == "__main__":
    unittest.main()
