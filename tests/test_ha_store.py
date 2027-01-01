"""HA bridge topic store: works without MQTT, keeps seq numbers, rings events."""
import json
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from pygmy.ha import mqtt as ha_mqtt  # noqa: E402
from pygmy.ha import const as ha_const  # noqa: E402

STATUS = {"connected": True, "state": "RUNNING", "progress": 42, "remaining_time": 17, "layer_num": 3,
          "total_layers": 90, "subtask_name": "x", "speed_level": 2, "hms_count": 0, "chamber_light": True,
          "temperatures": {"nozzle": 220, "nozzle_target": 220, "bed": 60, "bed_target": 60}}


def bridge(read=lambda a: STATUS):
    return ha_mqtt.HaBridge(None, None, None, None, ["a1"], read, None)


class HaStoreTest(unittest.TestCase):
    def test_store_without_mqtt(self):
        b = bridge()
        b.refresh_discovery("a1")
        b.publish_states()
        self.assertIn("pygmy/a1/state", b.store)
        self.assertTrue(any(t.endswith("/pygmy_a1/progress/config") for t in b.store))
        self.assertEqual(json.loads(b.store["pygmy/a1/state"])["progress"], 42)

    def test_put_seq_and_removal(self):
        b = bridge()
        b.put("x/config", "{}", retain=True)
        b.put("x/config", "", retain=True)
        self.assertIsNone(b.store["x/config"])
        self.assertEqual(b.changed["x/config"], b.seq)

    def test_events_ring(self):
        b = bridge()
        for i in range(60):
            b.put("pygmy/a1/event", json.dumps({"event_type": "finished", "n": i}))
        self.assertEqual(len(b.events), 50)
        self.assertEqual(b.events[0][0], 11)
        self.assertEqual(b.events[0][1], "a1")
        self.assertNotIn("pygmy/a1/event", b.store)

    def test_disconnected_client_does_not_mark_state_sent(self):
        b = bridge()
        b.client = mock.Mock()
        b.client.is_connected.return_value = False
        b.publish_states()
        self.assertNotIn("a1", b.last)
        self.assertIn("pygmy/a1/state", b.store)
        b.client.is_connected.return_value = True
        b.client.publish.return_value = mock.Mock(rc=0)
        b.publish_states()
        self.assertIn("a1", b.last)

    def test_connect_replays_retained_and_tombstones_only(self):
        b = bridge()
        b.put("x/config", "{}", retain=True)
        b.put("y/config", "{}", retain=True)
        b.put("y/config", "", retain=True)
        b.put("pygmy/a1/state", "{}")
        c = mock.Mock()
        c.publish.return_value = mock.Mock(rc=0)
        b.client = c
        b._on_connect(c, None, None, mock.Mock(is_failure=False), None)
        sent = {call.args[0]: call.args[1] for call in c.publish.call_args_list}
        self.assertEqual(sent["x/config"], "{}")
        self.assertEqual(sent["y/config"], "")
        self.assertNotIn("pygmy/a1/state", sent)
        self.assertEqual(sent[ha_const.AVAILABILITY], "online")

    def test_tick_feeds_store_while_broker_is_down(self):
        status = dict(STATUS)
        b = bridge(lambda a: status)
        b.client = mock.Mock()
        b.client.is_connected.return_value = False
        b.tick()
        status["progress"] = 43
        b.tick()
        self.assertEqual(json.loads(b.store["pygmy/a1/state"])["progress"], 43)
        b.client.publish.assert_not_called()

    def test_events_reach_the_ring_while_broker_is_down(self):
        status = dict(STATUS)
        b = bridge(lambda a: status)
        b.client = mock.Mock()
        b.client.is_connected.return_value = False
        b.publish_states()
        status["state"] = "FINISH"
        b.publish_states()
        self.assertEqual([e[2]["event_type"] for e in b.events], ["finished"])

    def test_unchanged_state_is_not_restored_while_down(self):
        b = bridge()
        b.client = mock.Mock()
        b.client.is_connected.return_value = False
        b.publish_states()
        seq = b.seq
        b.publish_states()
        self.assertEqual(b.seq, seq)

    def test_start_builds_discovery_even_with_a_broker_that_never_answers(self):
        b = ha_mqtt.HaBridge("192.0.2.10", 1883, "", "", ["a1"], lambda a: STATUS, None)
        fake = mock.Mock()
        fake.is_connected.return_value = False
        with mock.patch("paho.mqtt.client.Client", return_value=fake), mock.patch("threading.Thread"):
            b.start()
        self.assertTrue(any(t.endswith("/pygmy_a1/progress/config") and v for t, v in b.store.items()))
        fake.username_pw_set.assert_not_called()  # both empty: anonymous broker

    def test_switch_off_clears_retained_discovery(self):
        b = bridge()
        b.refresh_discovery("a1")
        c = b.client = mock.Mock()
        c.is_connected.return_value = True
        b.disconnect_mqtt()
        sent = [(call.args[0], call.args[1]) for call in c.publish.call_args_list]
        configs = [t for t, _ in sent if t.endswith("/config")]
        self.assertEqual(set(configs), {t for t in b.store if t.endswith("/config")})
        self.assertTrue(all(v == "" for t, v in sent if t.endswith("/config")))
        self.assertEqual(sent[-1], (ha_const.AVAILABILITY, "offline"))
        self.assertTrue(any(v for t, v in b.store.items() if t.endswith("/config")))  # the store keeps them

    def test_reconnect_to_same_broker_keeps_discovery(self):
        b = bridge()
        b.refresh_discovery("a1")
        b.host, b.port = "h", 1883
        old = b.client = mock.Mock()
        old.is_connected.return_value = True
        with mock.patch("paho.mqtt.client.Client"):
            b.connect_mqtt("h", 1883, "u", "p", wait=0)
        self.assertFalse([c for c in old.publish.call_args_list if c.args[0].endswith("/config")])

    def test_concurrent_connects_leave_one_live_client(self):
        import threading
        import time
        b = bridge()
        made = []

        def slow_client(*_a, **_k):
            c = mock.Mock()
            c.is_connected.return_value = False
            made.append(c)
            time.sleep(0.05)  # widen the window two unserialised saves would race in
            return c

        with mock.patch("paho.mqtt.client.Client", side_effect=slow_client):
            threads = [threading.Thread(target=b.connect_mqtt, args=("h", 1883, "u", "p"), kwargs={"wait": 0})
                       for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(made), 2)
        live = [c for c in made if not c.disconnect.called]
        self.assertEqual(live, [b.client])


if __name__ == "__main__":
    unittest.main()
