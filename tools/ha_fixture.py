"""Write output/ha_fixture.json: a /ha/snapshot body (plus events) for a fake A1 with AMS and a fake P1S, for the integration tests."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from pygmy.ha import mqtt as ha_mqtt  # noqa: E402

NAMES = {"a1": "A1 Mini Bench", "p1s": "P1S Shop"}


def status(progress, state, slots=()):
    out = {"connected": True, "state": state, "progress": progress, "remaining_time": 42, "layer_num": 12,
           "total_layers": 80, "subtask_name": "benchy", "speed_level": 2, "hms_count": 0, "chamber_light": True,
           "temperatures": {"nozzle": 215, "nozzle_target": 215, "bed": 60, "bed_target": 60}}
    if slots:
        out["ams_units"] = [{"unit": "A", "humidity": 3, "temp": 24, "slots": [
            {"slot": f"A{i + 1}", "material": "PLA", "name": "PLA Basic", "color": color, "remain": 80 - i * 10,
             "active": i == 0, "empty": False} for i, color in enumerate(slots)]}]
    return out


def main(path=None):
    sts = {"a1": status(35, "RUNNING", ("FF0000FF", "00FF00FF", "0000FFFF", "FFFFFFFF")), "p1s": status(0, "IDLE")}
    sts["a1"]["ams_units"].append({"unit": "B", "serial": "00600A000008996", "model": "AMS 2 Pro", "humidity": 2, "humidity_raw": 30,
                                   "temp": 25, "dry_time": 0, "info": "x", "drying": False, "dry_target": None, "slots": [
                                       {"slot": "B1", "material": "PETG", "name": "PETG Basic", "color": "FFFFFFFF", "remain": 90,
                                        "active": False, "empty": False}]})
    sts["a1"].update({"queue_files": ["benchy.gcode.3mf", "cube.gcode.3mf"], "ready_files": ["clip.gcode.3mf"],
                      "requests_pending": 1})
    bridge = ha_mqtt.HaBridge(None, None, None, None, list(sts), lambda a: sts[a], None, names=NAMES)
    bridge.publish_states()  # learns the layout (AMS slots) and the states
    for alias in sts:
        bridge.refresh_discovery(alias)
    bridge.put("pygmy/a1/photo", b"\xff\xd8fake-jpeg\xff\xd9")  # last-print photo: /ha/snapshot shows it as photo:<seq>
    configs, states = {}, {}
    for topic, payload in bridge.store.items():
        if payload is None:
            continue
        if topic.endswith("/config"):
            configs[topic] = json.loads(payload)
        elif isinstance(payload, bytes):
            states[topic] = f"photo:{bridge.changed[topic]}"
        else:
            states[topic] = payload
    live = {a: {"stream_source": f"rtsp://user:pass@pygmy.local:8554/{a}", "name": NAMES[a]} for a in sts}
    events = [{"seq": 1, "alias": "a1", "event_type": "finished", "title": NAMES["a1"], "message": "Print finished"},
              {"seq": 2, "alias": "p1s", "event_type": "spaghetti", "title": NAMES["p1s"], "message": "Spaghetti detected"}]
    out = Path(path) if path else ROOT / "output" / "ha_fixture.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"epoch": bridge.epoch, "seq": bridge.seq, "configs": configs, "states": states, "live": live, "events": events}, indent=1))
    print(f"wrote {out} ({len(configs)} configs, {len(states)} states)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
