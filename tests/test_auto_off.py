"""Per-printer auto power off: the pure rule, the setting tool, and the watch tick with a fake clock."""
import io
import json
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_accessories import Fixture, call  # noqa: E402
from pygmy import server  # noqa: E402

DUE = dict(hot=False, drying=False, error=False, power="on")


class Rule(unittest.TestCase):
    def test_due_after_idle_minutes(self):
        self.assertTrue(server.auto_off_due("5", 0, 300, **DUE)[0])
        cut, reason = server.auto_off_due("5", 0, 299, **DUE)
        self.assertFalse(cut)
        self.assertTrue(reason)

    def test_end_cuts_at_once(self):
        self.assertTrue(server.auto_off_due("end", 100, 100, **DUE)[0])

    def test_blockers(self):
        for key in ("hot", "drying", "error"):
            cut, reason = server.auto_off_due("end", 0, 9999, **{**DUE, key: True})
            self.assertFalse(cut)
            self.assertIn(key if key != "error" else "error", reason)

    def test_not_on_or_not_idle_or_off(self):
        self.assertFalse(server.auto_off_due("end", 0, 9999, **{**DUE, "power": "off"})[0])
        self.assertFalse(server.auto_off_due("5", None, 9999, **DUE)[0])
        self.assertFalse(server.auto_off_due("off", 0, 9999, **DUE)[0])


class Tick(Fixture):
    def setUp(self):
        super().setUp()
        self.snap = {"connected": True, "state": "IDLE", "temperatures": {"nozzle": 25, "bed": 24}, "ams": [], "hms_errors": []}
        for patch in (mock.patch.object(server, "status_of", lambda args: self.snap),
                      mock.patch.object(server, "ha_mode", lambda: "integration"),
                      mock.patch.dict(server.POWER_WATCH, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)
        self.relay = self.add("p1", "power", "switch.relay")
        self.post({"switch.relay": {"state": "on"}})

    def queued(self):
        return [c for _, c in self.acc.queue if c["action"] == "off"]

    def test_set_tool_validates(self):
        with self.assertRaisesRegex(server.ToolError, "power"):
            call("set_auto_off", printer="p2", value="5")
        with self.assertRaisesRegex(server.ToolError, "one of"):
            call("set_auto_off", printer="p1", value="7")
        self.assertEqual(server.auto_off_get("p1"), "off")
        call("set_auto_off", printer="p1", value="15")
        self.assertEqual(server.auto_off_get("p1"), "15")
        with mock.patch.object(server, "read_status", lambda alias: self.snap):
            info = json.loads(server.tool_printer_info({"printer": "p1"})[0]["text"])
        self.assertEqual(info["auto_off"], "15")

    def test_idle_timer_queues_one_off(self):
        call("set_auto_off", printer="p1", value="5")
        server.power_tick(1000)
        server.power_tick(1299)
        self.assertEqual(self.queued(), [])
        server.power_tick(1300)
        server.power_tick(1315)
        self.assertEqual(len(self.queued()), 1)

    def test_new_print_resets_idle(self):
        call("set_auto_off", printer="p1", value="5")
        server.power_tick(1000)
        self.snap["state"] = "RUNNING"
        server.power_tick(1200)
        self.snap["state"] = "FINISH"
        server.power_tick(1250)
        server.power_tick(1500)
        self.assertEqual(self.queued(), [])
        server.power_tick(1550)
        self.assertEqual(len(self.queued()), 1)

    def test_end_mode_needs_a_finished_print(self):
        call("set_auto_off", printer="p1", value="end")
        server.power_tick(1000)
        self.assertEqual(self.queued(), [])  # just switched on, nothing was printed
        self.snap["state"] = "RUNNING"
        server.power_tick(1010)
        self.snap["state"] = "FINISH"
        server.power_tick(1020)
        self.assertEqual(len(self.queued()), 1)

    def test_end_after_restart_in_finish(self):
        call("set_auto_off", printer="p1", value="end")
        self.snap["state"] = "FINISH"
        server.power_tick(1000)
        self.assertEqual(len(self.queued()), 1)

    def test_set_tool_while_finish_then_tick_cuts(self):
        self.snap["state"] = "FINISH"
        call("set_auto_off", printer="p1", value="end")
        server.power_tick(1000)
        self.assertEqual(len(self.queued()), 1)

    def test_end_retries_after_120s_if_still_on(self):
        call("set_auto_off", printer="p1", value="end")
        self.snap["state"] = "FINISH"
        server.power_tick(1000)
        server.power_tick(1100)
        self.assertEqual(len(self.queued()), 1)
        server.power_tick(1121)
        self.assertEqual(len(self.queued()), 2)

    def test_timer_retries_after_120s_if_still_on(self):
        call("set_auto_off", printer="p1", value="5")
        server.power_tick(1000)
        server.power_tick(1300)
        server.power_tick(1400)
        self.assertEqual(len(self.queued()), 1)
        server.power_tick(1421)
        self.assertEqual(len(self.queued()), 2)

    def test_stale_finish_after_power_on_is_not_a_print(self):
        call("set_auto_off", printer="p1", value="end")
        self.snap["state"] = "FINISH"
        self.post({"switch.relay": {"state": "off"}})
        server.power_tick(1000)
        self.post({"switch.relay": {"state": "on"}})
        server.power_tick(1010)
        self.assertEqual(self.queued(), [])
        self.snap["state"] = "RUNNING"
        server.power_tick(1020)
        self.snap["state"] = "FINISH"
        server.power_tick(1030)
        self.assertEqual(len(self.queued()), 1)

    def test_failed_is_never_cut(self):
        for mode in ("end", "5"):
            POW = server.POWER_WATCH
            POW.clear()
            call("set_auto_off", printer="p1", value=mode)
            self.snap["state"] = "RUNNING"
            server.power_tick(1000)
            self.snap["state"] = "FAILED"
            err = io.StringIO()
            with redirect_stderr(err):
                server.power_tick(1010)
                server.power_tick(5000)
            self.assertEqual(self.queued(), [])
            self.assertIn("print failed, waiting for you", err.getvalue())

    def test_hot_waits_for_cooldown(self):
        call("set_auto_off", printer="p1", value="end")
        self.snap["state"] = "RUNNING"
        server.power_tick(1000)
        self.snap.update(state="FINISH", temperatures={"nozzle": 200, "bed": 30})
        server.power_tick(1010)
        self.assertEqual(self.queued(), [])
        self.snap["temperatures"] = {"nozzle": 40, "bed": 30}
        server.power_tick(1020)
        self.assertEqual(len(self.queued()), 1)

    def test_ha_down_logs_reason_and_does_nothing(self):
        call("set_auto_off", printer="p1", value="5")
        self.acc.seen = None
        err = io.StringIO()
        with redirect_stderr(err):
            server.power_tick(1000)
            server.power_tick(9000)
        self.assertEqual(self.queued(), [])
        self.assertIn("Home Assistant", err.getvalue())


if __name__ == "__main__":
    unittest.main()
