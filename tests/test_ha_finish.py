"""Pairing edge cases, English HA refusals, clearing the broker password."""
import json
import sqlite3
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import announce, ha_mqtt, server  # noqa: E402
import devices  # noqa: E402


def clean():
    devices.PENDING.clear()
    devices.REQUESTS.clear()
    devices.REQUEST_TIMES.clear()
    devices.CACHE[0] = None


class PairRequestsTool(unittest.TestCase):
    def setUp(self):
        clean()
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE settings (printer TEXT, key TEXT, value TEXT, PRIMARY KEY (printer, key))")

    def test_tool_works_without_printers_and_status_has_no_pairs(self):
        devices.request("Home Assistant", "192.0.2.5")
        with mock.patch.dict(server.CFG, {"printers": {}, "tokens": {}}), mock.patch.object(server, "DB_PATH", None):
            server.APP_CALL.on = True
            try:
                reply = server.call_tool(1, {"name": "pair_requests", "arguments": {}})
            finally:
                server.APP_CALL.on = False
        self.assertFalse(reply["result"]["isError"])
        self.assertEqual(json.loads(reply["result"]["content"][0]["text"]), [])
        with mock.patch.object(server, "status_of", return_value={}), mock.patch.object(server, "DB", None), \
                mock.patch.dict(server.CFG, {"printers": {"a1": 1}}):
            self.assertNotIn("pair_requests", server.status_dict({"printer": "a1"}))

    def test_pending_names_the_device_it_replaces(self):
        devices.add(self.db, "Home Assistant", ["imac"], "http://x.example", now=1)
        devices.request("home assistant", "192.0.2.5")
        devices.request("Other", "192.0.2.6")
        devices.request("IMAC", "192.0.2.7")
        got = {p["name"]: p["replaces"] for p in devices.pending(db=self.db)}
        self.assertEqual(got, {"home assistant": "Home Assistant", "Other": None, "IMAC": None})


class NoDatabase(unittest.TestCase):
    def test_request_503_and_no_announce(self):
        clean()
        with mock.patch.object(server, "DB_PATH", None), mock.patch.object(server, "DB", None):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
            req = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/pair/request", data=b"{}")
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 503)
            self.assertEqual(json.loads(ctx.exception.read())["error"], "Pygmy has no database: pairing needs control mode")
            fake = mock.Mock()
            with mock.patch.object(server, "ANNOUNCER", fake), mock.patch.dict(server.CFG, {"port": 1, "local_url": "http://192.0.2.5:1"}):
                server._announce_for("integration")
            fake.start.assert_not_called()
        self.assertEqual(devices.pending(), [])


class AnnouncerLock(unittest.TestCase):
    def test_concurrent_starts_register_once(self):
        with mock.patch.object(announce, "Zeroconf") as zc_class:
            zc_class.return_value.register_service.side_effect = lambda info: time.sleep(0.1)
            announcer = announce.Announcer()
            threads = [threading.Thread(target=announcer.start, args=("192.0.2.5", 8765, "abcd")) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            zc_class.return_value.register_service.assert_called_once()
            self.assertEqual(zc_class.call_count, 1)


def reachable_refusals():
    """(texts, non-literal call sites): every ToolError message in the functions that _ha_action can reach.
    The closure follows calls to functions defined in server.py, starting from _ha_action."""
    import ast
    tree = ast.parse((ROOT / "src" / "pygmy" / "server.py").read_text())
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    seen, todo = set(), ["_ha_action"]
    while todo:
        name = todo.pop()
        if name in seen or name not in funcs:
            continue
        seen.add(name)
        for node in ast.walk(funcs[name]):
            if isinstance(node, ast.Call):
                callee = node.func.id if isinstance(node.func, ast.Name) else None
                if callee in funcs:
                    todo.append(callee)
            # functions passed as arguments or kept in tables (send callbacks) are reachable too
            if isinstance(node, ast.Name) and node.id in funcs and isinstance(node.ctx, ast.Load):
                todo.append(node.id)
    texts, loose = {server.UNKNOWN}, []
    for name in sorted(seen):
        for node in ast.walk(funcs[name]):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ToolError" and node.args):
                continue
            arg = node.args[0]
            while isinstance(arg, ast.BinOp):  # "..." + ", ".join(...)
                arg = arg.left
            if isinstance(arg, ast.JoinedStr):
                texts.add("".join(v.value if isinstance(v, ast.Constant) else "x" for v in arg.values))
            elif isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                texts.add(arg.value)
            else:
                loose.append((name, ast.unparse(node)))
    return seen, texts, loose


# ToolError(<non-literal>) sites that are fine: (function, call source) -> where the text comes from, why English.
NON_LITERAL_OK = {}


class EnglishRefusals(unittest.TestCase):
    def test_every_reachable_refusal_is_english(self):
        seen, texts, loose = reachable_refusals()
        self.assertIn("printer_id", seen)  # the closure follows helpers, not a hand-kept list
        self.assertIn("run_direct", seen)
        self.assertGreater(len(texts), 30)
        self.assertEqual([site for site in loose if site not in NON_LITERAL_OK], [],
                         "ToolError with a non-literal text in the HA call graph: translate it or list it in NON_LITERAL_OK")
        for text in sorted(texts):
            with self.subTest(text=text), mock.patch("sys.stderr"):
                out = server.ha_english(text, "light")
                self.assertTrue(out.isascii(), out)
                self.assertIsNone(server.ITALIAN_WORDS.search(out), out)
                self.assertNotEqual(out, "light refused by Pygmy", text)  # a table entry, not the last resort

    def test_non_tool_errors_get_the_class_name_only(self):
        def run(alias, action, value, key):
            raise KeyError("secret-detail")
        bridge = ha_mqtt.HaBridge(None, 1883, None, None, ["a1"], lambda a: {}, run)
        with mock.patch("sys.stderr") as err:
            why = bridge.handle("pygmy/a1/cmd/pause", "PRESS")
        self.assertEqual(why, "Pygmy could not run pause: internal error (KeyError)")
        self.assertIn("Traceback", "".join(c.args[0] for c in err.write.call_args_list))

    def test_unknown_text_falls_back_naming_the_action_and_logs(self):
        with mock.patch("sys.stderr") as err:
            self.assertEqual(server.ha_english("qualcosa non previsto", "pause"), "pause refused by Pygmy")
        self.assertIn("qualcosa non previsto", "".join(c.args[0] for c in err.write.call_args_list))

    def test_unknown_action_is_english(self):
        with mock.patch.dict(server.CFG, {"printers": {"a1": 1}}):
            with self.assertRaisesRegex(server.ToolError, "may not send the action 'format'"):
                server.ha_action("a1", "format", None, "k")

    def test_bridge_refusals_are_english(self):
        def run(alias, action, value, key):
            return server.ha_action(alias, action, value, key)
        bridge = ha_mqtt.HaBridge(None, 1883, None, None, ["a1"], lambda a: {}, run)
        with mock.patch.dict(server.CFG, {"printers": {"a1": 1}}), mock.patch.object(server, "set_light",
                                                                                   side_effect=server.ToolError("Comando luce non partito")):
            cases = [("pygmy/nope", "x"), ("pygmy/ams/zz/cmd/x", "x"), ("pygmy/a1/cmd/light", "ON")]
            for topic, payload in cases:
                with self.subTest(topic=topic), mock.patch("sys.stderr"):
                    why = bridge.handle(topic, payload)
                    self.assertTrue(why and why.isascii(), why)
                    self.assertNotIn("Comando", why)


class ClearPassword(unittest.TestCase):
    def setUp(self):
        self.db = server.LockedDB(sqlite3.connect(":memory:", check_same_thread=False))
        self.db.executescript(server.SCHEMA)
        for p in (mock.patch.object(server, "DB", self.db), mock.patch.object(server, "HA", None),
                  mock.patch.dict("os.environ", {"PYGMY_HA_MQTT_HOST": "", "PYGMY_HA_MQTT_USER": "", "PYGMY_HA_MQTT_PASSWORD": ""})):
            p.start()
            self.addCleanup(p.stop)

    def test_clear_password_removes_it(self):
        server.ha_mqtt_set({"mode": "integration", "host": "h", "port": 1883, "user": "u", "password": "pw"})
        self.assertTrue(server.ha_mqtt_get()["password_set"])
        got = server.ha_mqtt_set({"clear_password": True})
        self.assertIs(got["password_set"], False)
        self.assertEqual(server._ha_rows()["ha_mqtt_password"], "")

    def test_user_without_password_is_still_refused_in_mqtt_mode(self):
        server.ha_mqtt_set({"mode": "integration", "host": "h", "port": 1883, "user": "u", "password": "pw"})
        with mock.patch.object(server, "HA", mock.Mock()):
            got = server.ha_mqtt_set({"mode": "mqtt", "clear_password": True})
        self.assertEqual(got["error"], "set both the broker user and password, or neither")
        got = server.ha_mqtt_set({"user": "", "clear_password": True})
        self.assertEqual((got["user"], got["password_set"]), ("", False))

    def test_clear_login_in_mqtt_mode_connects_anonymously(self):
        server.ha_mqtt_set({"mode": "integration", "host": "192.0.2.10", "port": 1883, "user": "u", "password": "pw"})
        ha = mock.Mock()
        ha.connect_mqtt.return_value = None
        with mock.patch.object(server, "HA", ha):
            got = server.ha_mqtt_set({"mode": "mqtt", "user": "", "clear_password": True})
        self.assertIsNone(got["error"])
        self.assertEqual(ha.connect_mqtt.call_args[0][2:], ("", ""))


if __name__ == "__main__":
    unittest.main()
