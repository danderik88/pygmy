"""The Home Assistant contract: what /ha/snapshot answers and what the bridge sends to an MQTT broker, byte for byte.

The pygmy-ha integration and every installed Home Assistant depend on these topics, entity ids and shapes.
After a wanted change, rewrite tests/data/ha_golden.json with: python tests/test_ha_golden.py
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import FakeClock, installed, make_app, server  # noqa: E402
from ha import bridge as ha_bridge  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "data" / "ha_golden.json"
NAMES = {"a1": "Bench A1", "p1s": "Shop P1S", "sv08": "Klipper", "hidden": "Not shared"}


def slots(unit, *materials):
    return [{"slot": f"{unit}{i + 1}", "material": m, "name": f"{m} Basic", "color": "FF0000FF", "remain": 80 - i * 10,
             "active": i == 0, "empty": m is None, "profile_id": "GFL99"} for i, m in enumerate(materials)]


STATUS = {
    "a1": {"connected": True, "state": "RUNNING", "progress": 35, "remaining_time": 42, "layer_num": 12, "total_layers": 80,
           "subtask_name": "benchy", "speed_level": 2, "hms_count": 0, "chamber_light": True, "stage": 0,
           "temperatures": {"nozzle": 215, "nozzle_target": 215, "bed": 60, "bed_target": 60},
           "queue_files": ["benchy.gcode.3mf"], "ready_files": ["clip.gcode.3mf"], "requests_pending": 1,
           "accessories": [{"id": "ab12", "name": "Chamber", "kind": "heater", "state": "heat", "entity_id": "climate.chamber"}],
           "ams_units": [{"unit": "A", "humidity": 3, "temp": 24, "slots": slots("A", "PLA", "PETG", "ABS", None)}]},
    "p1s": {"connected": True, "state": "IDLE", "progress": 0, "hms_count": 0, "chamber_light": False,
            "temperatures": {"nozzle": 25, "bed": 24}, "ams_units": [
                {"unit": "A", "serial": "00600A000008996", "model": "AMS 2 Pro", "humidity": 2, "humidity_raw": 30, "temp": 25,
                 "dry_time": 0, "info": "x", "drying": False, "dry_target": None, "slots": slots("A", "PETG", "PLA")}]},
    "sv08": {"connected": True, "state": "IDLE", "lights": [{"name": "caselight", "label": "Case", "on": True},
                                                          {"name": "output_pin rear", "label": "Rear", "on": False}]},
    "hidden": {"connected": True, "state": "IDLE"},
}
ACCESSORIES = [{"id": "ab12", "kind": "heater", "name": "Chamber", "entity_id": "climate.chamber", "printer": "a1"},
               {"id": "cd34", "kind": "dryer", "name": "Dryer", "entity_id": "sensor.dryer", "printer": "p1s"}]


class Broker:
    """A connected paho client that only records what it is told to send."""

    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, retain=False):
        self.sent.append([topic, payload, retain])
        return mock.Mock(rc=0)

    def subscribe(self, topic):
        self.sent.append(["subscribe", topic, None])


def dump():
    """{"snapshot", "delta", "mqtt"} of four fixed printers, through the same start_ha as a real server."""
    env = {"PYGMY_RTSP_USER": "u", "PYGMY_RTSP_PASS": "p", "PYGMY_PUBLIC_HOST": "pygmy.lan", "STATE_DIRECTORY": "/nonexistent",
           "PYGMY_HA_NAMES": ",".join(f"{a}={n}" for a, n in NAMES.items())}
    app = make_app(clock=FakeClock(), cfg={"printers": {a: a for a in STATUS}, "tokens": {}, "control": True})
    rows = [("*", "instance_id", "0123456789abcdef"), ("*", "ha_mode", "integration"), ("hidden", "ha_share", "off"),
            ("*", "accessories", json.dumps(ACCESSORIES))]
    with app.db:
        app.db.executemany("INSERT INTO settings VALUES (?, ?, ?)", rows)
    with mock.patch.dict("os.environ", env, clear=True), installed(app), mock.patch("threading.Thread"), mock.patch("sys.stderr"), \
            mock.patch.object(ha_bridge, "status_dict", lambda app, args: dict(STATUS[args["printer"]])), \
            mock.patch.object(ha_bridge, "pygmy_lists", lambda app, alias: {}):
        server.start_ha()
        bridge = app.ha
        bridge.epoch = "e" * 16
        bridge.publish_states()
        bridge.put("pygmy/a1/photo", b"\xff\xd8jpeg", retain=True)
        out = {"snapshot": server.ha_snapshot(-1)}
        since = bridge.seq
        server.tool_set_ha_share({"printer": "p1s", "on": False})
        out["delta"] = server.ha_snapshot(since)
        server.tool_set_ha_share({"printer": "p1s", "on": True})
        bridge.client = broker = Broker()
        bridge._on_connect(broker, None, None, mock.Mock(is_failure=False), None)
        bridge.publish_states()
        out["mqtt"] = [[t, p.decode("latin-1") if isinstance(p, bytes) else p, r] for t, p, r in broker.sent]
    return out


def text(data):
    return json.dumps(data, indent=1, ensure_ascii=False) + "\n"  # unsorted: the order is part of what is compared


class Golden(unittest.TestCase):
    maxDiff = 4000

    def test_snapshot_and_mqtt_are_unchanged(self):
        golden, now = json.loads(GOLDEN.read_text(encoding="utf-8")), json.loads(text(dump()))
        for part in golden:
            with self.subTest(part=part):
                self.assertEqual(now[part], golden[part])
        self.assertEqual(text(now), text(golden))

    def test_the_golden_covers_every_kind_of_topic(self):
        golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
        topics = " ".join(t for t, _payload, _retain in golden["mqtt"])
        for part in ("pygmy_a1/ams_a1/", "pygmy_a1/acc_ab12/", "pygmy_ams_00600a000008996/", "pygmy_sv08/light_output_pin_rear/"):
            self.assertIn(part, topics)
        self.assertNotIn("pygmy_hidden/state", json.dumps(golden["snapshot"]["configs"]))
        self.assertEqual(set(golden["snapshot"]["live"]), {"a1", "p1s", "sv08"})
        self.assertIn("dryers", golden["snapshot"]["accessories"])
        self.assertIn(None, golden["delta"]["configs"].values())


if __name__ == "__main__":
    GOLDEN.write_text(text(dump()), encoding="utf-8")
    print(f"wrote {GOLDEN}")
