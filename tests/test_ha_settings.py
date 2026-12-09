import os
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from pygmy import ha_mqtt, server  # noqa: E402

APP = (ROOT / "src" / "pygmy" / "app.html").read_text()


class HomeAssistantSettings(unittest.TestCase):
    """The Home Assistant section says how to get the entities (MQTT) as well as the camera."""

    def test_section_is_always_shown_and_names_the_mqtt_settings(self):
        self.assertIn('sec("ha", "Home Assistant", "", camOptions())', APP)
        opt, st = APP.split('$("optrows").innerHTML', 1)[1].split('$("setrows").innerHTML', 1)
        self.assertNotIn('sec("ha"', opt)  # Settings, so it works with no printer
        self.assertIn('sec("ha"', st)
        self.assertNotIn('camUrls ? sec("ha"', APP)
        for name in ("Integration", "pygmy_&lt;printer&gt;_state"):
            self.assertIn(name, APP)

    def test_env_template_and_readme_document_the_bridge(self):
        env = (ROOT / "_template.env").read_text()
        readme = (ROOT / "README.md").read_text()
        # the public copy uses the same PYGMY_ names: test the part both share
        for name in ("HA_MQTT_HOST", "HA_MQTT_USER", "HA_MQTT_PASSWORD"):
            self.assertIn(name, env)
            self.assertIn(name, readme)


ENV = {"PYGMY_HA_MQTT_HOST": "192.0.2.10", "PYGMY_HA_MQTT_PORT": "1884", "PYGMY_HA_MQTT_USER": "u", "PYGMY_HA_MQTT_PASSWORD": "pw"}


class MqttSwitch(unittest.TestCase):
    def setUp(self):
        self.db = server.LockedDB(sqlite3.connect(":memory:", check_same_thread=False))
        self.db.executescript(server.SCHEMA)
        self.patches = [mock.patch.object(server, "DB", self.db), mock.patch.object(server, "HA", None),
                        mock.patch.dict(os.environ, ENV)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def bridge(self):
        b = ha_mqtt.HaBridge(None, 1883, None, None, ["a1"], lambda a: {}, None)
        b.put("pygmy/a1/state", "{}")
        server.HA = b
        return b

    def test_seed_from_env(self):
        got = server.ha_mqtt_get()
        self.assertEqual(got["mode"], "mqtt")
        self.assertIs(got["password_set"], True)
        self.assertEqual((got["host"], got["port"], got["user"]), ("192.0.2.10", 1884, "u"))

    def test_password_write_only(self):
        server.ha_mqtt_get()
        got = server.ha_mqtt_set({"mode": "integration", "host": "h", "port": 1883, "user": "u2", "password": ""})
        self.assertNotIn("password", got)
        self.assertIs(got["password_set"], True)
        self.assertEqual(server._ha_rows()["ha_mqtt_password"], "pw")
        self.assertEqual(server._ha_rows()["ha_mqtt_user"], "u2")

    def test_off_stops_transport(self):
        b = self.bridge()
        b.client = mock.Mock()
        b.client.is_connected.return_value = False
        server.ha_mqtt_set({"mode": "off"})
        self.assertIsNone(b.client)
        self.assertIn("pygmy/a1/state", b.store)
        self.assertEqual(server.ha_mqtt_get()["mode"], "off")

    def test_on_connects_and_reports_failure(self):
        b = self.bridge()
        with mock.patch.object(b, "connect_mqtt", return_value="broker h:1883 refused the login") as c:
            got = server.ha_mqtt_set({"mode": "mqtt", "host": "h", "port": 1883, "user": "u", "password": "x"})
        c.assert_called_once_with("h", 1883, "u", "x")
        self.assertEqual(got["error"], "broker h:1883 refused the login")

    def test_missing_user_gives_a_reason(self):
        b = self.bridge()
        with mock.patch.object(b, "connect_mqtt") as c:
            got = server.ha_mqtt_set({"mode": "mqtt", "host": "h", "port": 1883, "user": ""})
        c.assert_not_called()
        self.assertIn("user and password, or neither", got["error"])

    def test_start_logs_why_mqtt_stays_off(self):
        os.environ["PYGMY_HA_MQTT_PASSWORD"] = ""
        with mock.patch("sys.stderr") as err, mock.patch.dict(server.CFG, {"printers": {}}), \
                mock.patch.object(server.onboard, "load_store", return_value={}), \
                mock.patch.object(server, "store_path", return_value=Path("x")), \
                mock.patch.object(server.ha_mqtt.HaBridge, "start"):
            server.start_ha()
        self.assertIsNone(server.HA.client)
        self.assertIn("user and password, or neither", "".join(c.args[0] for c in err.write.call_args_list))

    def test_connect_mqtt_reports_refusal_and_keeps_store(self):
        b = self.bridge()
        fake = mock.Mock()
        with mock.patch("paho.mqtt.client.Client", return_value=fake):
            fake.loop_start.side_effect = lambda: b._on_connect(fake, None, None, mock.Mock(is_failure=True, __str__=lambda s: "Not authorized"), None)
            why = b.connect_mqtt("h", 1883, "u", "p", wait=1)
        self.assertEqual(why, "broker h:1883 refused the login")
        self.assertIn("pygmy/a1/state", b.store)

    def test_invalid_on_disconnects_old_broker(self):
        b = self.bridge()
        old = b.client = mock.Mock()
        old.is_connected.return_value = False
        got = server.ha_mqtt_set({"mode": "mqtt", "host": "other", "port": 1883, "user": "", "password": ""})
        self.assertIsNone(b.client)
        old.disconnect.assert_called()
        self.assertIn("user and password, or neither", got["error"])
        self.assertEqual(server._ha_rows()["ha_mqtt_host"], "other")

    def test_no_bridge_gives_a_reason(self):
        got = server.ha_mqtt_set({"mode": "mqtt", "host": "h", "port": 1883, "user": "u", "password": "p"})
        self.assertIn("not running", got["error"])

    def test_connect_exception_becomes_reason_and_fields_are_saved(self):
        b = self.bridge()
        with mock.patch.object(b, "connect_mqtt", side_effect=OSError("boom")):
            got = server.ha_mqtt_set({"mode": "mqtt", "host": "h2", "port": 1883, "user": "u", "password": "p"})
        self.assertIn("boom", got["error"])
        self.assertEqual(server._ha_rows()["ha_mqtt_host"], "h2")

    def test_connect_mqtt_success_clears_stale_reason(self):
        b = self.bridge()
        b.reason = "stale"
        fake = mock.Mock()
        with mock.patch("paho.mqtt.client.Client", return_value=fake):
            fake.loop_start.side_effect = lambda: b._on_connect(fake, None, None, mock.Mock(is_failure=False), None)
            why = b.connect_mqtt("h", 1883, "u", "p", wait=1)
        self.assertIsNone(why)
        self.assertIsNone(b.reason)

    def test_app_load_failure_shows_reason_once(self):
        self.assertIn("haLoadError", APP)
        self.assertIn("Could not load the Home Assistant settings", APP)

    def test_anonymous_broker_is_allowed(self):
        b = self.bridge()
        os.environ.update(PYGMY_HA_MQTT_USER="", PYGMY_HA_MQTT_PASSWORD="")
        with mock.patch.object(b, "connect_mqtt", return_value=None) as c:
            got = server.ha_mqtt_set({"mode": "mqtt", "host": "h", "port": 1883, "user": ""})
        c.assert_called_once_with("h", 1883, "", "")
        self.assertIsNone(got["error"])

    def test_app_loads_settings_once_while_pending(self):
        self.assertIn("if (haLoading) return", APP)
        self.assertNotIn('haLoadError = "";', APP)
        self.assertNotIn("192.168.0.10", APP)

    def test_status_lists_only_for_home_assistant(self):
        raw = {"connected": True, "state": "IDLE"}
        with mock.patch.object(server, "status_of", return_value=raw), \
                mock.patch.object(server, "plate_clear_pending", return_value=False), \
                mock.patch.object(server, "pygmy_lists", return_value={"ready_files": ["x"]}):
            self.assertNotIn("ready_files", server.status_dict({"printer": "a1"}))
            self.assertEqual(server.ha_status("a1")["ready_files"], ["x"])

    def row(self, key):
        r = self.db.execute("SELECT value FROM settings WHERE printer='*' AND key=?", (key,)).fetchone()
        return r and r[0]

    def test_migrates_mqtt_install(self):
        os.environ.clear()
        self.db.execute("INSERT INTO settings VALUES ('*', 'ha_mqtt_on', '1')")
        self.assertEqual(server.ha_mode(), "mqtt")

    def test_migrates_env_install(self):
        self.assertEqual(server.ha_mode(), "mqtt")

    def test_explicit_mqtt_off_beats_env(self):
        self.db.execute("INSERT INTO settings VALUES ('*', 'ha_mqtt_on', '0')")  # env host is set by ENV
        self.assertEqual(server.ha_mode(), "integration")

    def test_new_install_is_integration(self):
        os.environ.clear()
        self.assertEqual(server.ha_mode(), "integration")

    def test_old_rows_dropped(self):
        self.db.execute("INSERT INTO settings VALUES ('*', 'ha_mqtt_on', '1')")
        self.db.execute("INSERT INTO settings VALUES ('*', 'ha_mqtt_announce', '0')")
        server.ha_mode()
        self.assertIsNone(self.row("ha_mqtt_on"))
        self.assertIsNone(self.row("ha_mqtt_announce"))
        self.assertEqual(self.row("ha_mode"), "mqtt")

    def test_set_mode_mqtt_connects(self):
        b = self.bridge()
        with mock.patch.object(b, "connect_mqtt", return_value=None) as c:
            got = server.ha_mqtt_set({"mode": "mqtt", "host": "192.0.2.5", "port": 1883, "user": "u", "password": "p"})
        self.assertEqual(c.call_args.args, ("192.0.2.5", 1883, "u", "p"))
        self.assertEqual((got["mode"], got["error"]), ("mqtt", None))

    def test_leave_mqtt_clears_discovery(self):
        b = self.bridge()
        with mock.patch.object(b, "disconnect_mqtt") as d:
            server.ha_mqtt_set({"mode": "integration"})
        d.assert_called_once_with(clear=True)

    def test_bad_mode_refused(self):
        self.bridge()
        got = server.ha_mqtt_set({"mode": "both", "host": "x"})
        self.assertEqual(got["error"], "mode must be off, integration or mqtt")
        self.assertEqual(got["mode"], "mqtt")
        self.assertNotEqual(server._ha_rows()["ha_mqtt_host"], "x")

    def test_instance_id_stable(self):
        first = server.instance_id()
        self.assertEqual(first, server.instance_id())
        self.assertRegex(first, r"^[0-9a-f]{16}$")
        self.assertEqual(self.row("instance_id"), first)


class ClearPasswordButton(unittest.TestCase):
    def test_button_wired(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        self.assertIn('h.password_set ? `<button class="btn" data-ha="clearpw">Clear login</button>`', page)
        self.assertIn('{ mode: "mqtt", user: "", clear_password: true }', page)


if __name__ == "__main__":
    unittest.main()

