import socket
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import installed, make_app, server  # noqa: E402
from pygmy import announce  # noqa: E402

SERVING = {"printers": {}, "tokens": {}, "port": 8765, "local_url": "http://192.0.2.5:8765"}


class Announce(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(announce, "Zeroconf")
        self.zc_class = patch.start()
        self.addCleanup(patch.stop)
        self.zc = self.zc_class.return_value

    def test_start_registers_service(self):
        self.assertIsNone(announce.Announcer().start("192.0.2.5", 8765, "abcd1234abcd1234"))
        self.zc.register_service.assert_called_once()
        info = self.zc.register_service.call_args[0][0]
        self.assertEqual(info.type, "_pygmy._tcp.local.")
        self.assertEqual(info.port, 8765)
        self.assertEqual(info.properties, {b"id": b"abcd1234abcd1234", b"path": b"/"})

    def test_start_twice_registers_once(self):
        announcer = announce.Announcer()
        announcer.start("192.0.2.5", 8765, "abcd")
        announcer.start("192.0.2.5", 8765, "abcd")
        self.zc.register_service.assert_called_once()

    def test_stop_unregisters_and_closes(self):
        announcer = announce.Announcer()
        announcer.start("192.0.2.5", 8765, "abcd")
        announcer.stop()
        announcer.stop()
        self.zc.unregister_service.assert_called_once()
        self.zc.close.assert_called_once()

    def test_any_address_uses_lan_ip(self):
        with mock.patch.object(announce, "lan_ip", return_value="192.0.2.77"):
            announce.Announcer().start("0.0.0.0", 8765, "abcd")
        info = self.zc.register_service.call_args[0][0]
        self.assertEqual(info.addresses, [socket.inet_aton("192.0.2.77")])

    def test_start_failure_returns_reason(self):
        self.zc_class.side_effect = OSError("boom")
        self.assertEqual(announce.Announcer().start("192.0.2.5", 8765, "abcd"),
                         "could not announce on the network: boom")

    def test_mode_drives_announcer(self):
        fake = mock.Mock()
        fake.start.return_value = None
        with installed(make_app(db=None, db_path="x.db", announcer=fake, cfg=SERVING)):
            server.on_ha_mode("integration")
            fake.start.assert_called_once_with("192.0.2.5", 8765, server.instance_id())
            server.on_ha_mode("mqtt")
            server.on_ha_mode("off")
        self.assertEqual(fake.stop.call_count, 2)

    def test_announcer_failure_does_not_break_mode(self):
        fake = mock.Mock()
        fake.start.return_value = "could not announce on the network: boom"
        with installed(make_app(db=None, db_path="x.db", announcer=fake, cfg=SERVING)), mock.patch("sys.stderr"):
            self.assertIsNone(server.on_ha_mode("integration"))

    def test_announcer_stop_error_keeps_mqtt_result(self):
        fake = mock.Mock()
        fake.stop.side_effect = OSError("unregister boom")
        bridge = mock.Mock()
        bridge.connect_mqtt.return_value = None
        env = {"PYGMY_HA_MQTT_HOST": "192.0.2.9"}
        with mock.patch.dict("os.environ", env, clear=True), installed(make_app(announcer=fake, ha=bridge)), mock.patch("sys.stderr"):
            self.assertIsNone(server.on_ha_mode("mqtt"))
        fake.stop.assert_called_once()
        bridge.connect_mqtt.assert_called_once()


if __name__ == "__main__":
    unittest.main()
