"""What moving the axes, changing options and setting spools answer, what reaches the printer, and the rows left in the database.

After a wanted change, rewrite tests/data/commands_golden.json with: python tests/test_commands_golden.py
"""
import contextlib
import io
import itertools
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import FakeClock, installed, make_app, server  # noqa: E402
import library  # noqa: E402
import onboard  # noqa: E402
import slicer  # noqa: E402
import test_pygmy_direct as direct_tests  # noqa: E402
from moonraker_link import MoonrakerLink  # noqa: E402
from test_pygmy_print_start import make_3mf  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "data" / "commands_golden.json"
NOW = 1_800_000_000.0
JPEG = b"\xff\xd8fake-jpeg"
TABLES = ("commands", "locks", "tokens", "settings", "uploads")
LIMITS = {f"{heater}_{name}": {"value": value, "source": "test"} for heater, name, value in (
    ("nozzle", "max_c", 300), ("nozzle", "confirm_above_c", 250), ("bed", "max_c", 100), ("bed", "confirm_above_c", 80))}
PROFILE = {"model": "A1", "slicer_model": "A1", "command_timeout_s": 0.05, "supports": {"start": True, "stop": True, "pause": True}, "limits": LIMITS}
STORE = {"a1": "N2S", "p1": "C12", "p2": "N7", "kl": "KLIPPER-SV08"}


def tray(i, material=None, color=None, profile=None):
    return {"id": str(i), **({"tray_type": material, "tray_color": color, "tray_info_idx": profile} if material else {})}


class Bambu(direct_tests.FakeLink):
    """The real link, fed by hand: `sent` keeps every payload, and the light and the targets follow the command."""

    def __init__(self, alias, sent):
        self.sent, self.name = sent, alias
        super().__init__(state="IDLE")
        self.alias = alias

    def publish(self, payload):
        if not self.can_send:
            return False
        self.sent.append([self.name, json.loads(json.dumps(payload))])
        if payload.get("system", {}).get("command") == "ledctrl":
            self.feed({"print": {"lights_report": [{"node": "chamber_light", "mode": payload["system"]["led_mode"]}]}})
        param = payload.get("print", {}).get("param")
        if param and param.startswith("M140 S"):
            self.feed({"print": {"bed_target_temper": int(param[6:])}})
        if param and param.startswith("M104 T0 S"):
            self.feed({"print": {"nozzle_target_temper": int(param[9:])}})
        if payload.get("print", {}).get("command") == "stop":
            self.feed({"print": {"gcode_state": "FAILED"}})
        return True


class Klipper(MoonrakerLink):
    """The real link; `state` is what it reports, G-code and HTTP commands go to `sent`."""

    def __init__(self, sent):
        super().__init__("kl", "127.0.0.1", port=1)
        self.sent, self.fans, self.lights = sent, ["fan_generic chamber_fan"], ["output_pin caselight"]
        self.objects = {"objects": [{"name": n, "center": [x, 50], "polygon": []} for n, x in (("cube_1", 40), ("cube_2", 90), ("bad;name", 140))],
                        "excluded_objects": [], "current_object": "cube_1"}
        self.state = {"connected": True, "state": "IDLE", "hms_errors": [], "lights": [{"name": "output_pin caselight", "on": True}],
                      "chamber_light": True, "temperatures": {}, "chamber_heater": {"min": 20, "max": 65, "target": 0},
                      "axes": {"homed": "", "min": [-5, -5, -2], "max": [300, 300, 260], "pos": [10.0, 20.0, 30.0]}}

    def snapshot(self):
        return json.loads(json.dumps(self.state))

    def gcode(self, text):
        self.sent.append(["kl", text])
        return True

    def _send(self, method, path, **query):
        self.sent.append(["kl", method, path, query])
        return True

    def print_objects(self):
        return self.objects


class Feed:
    def latest(self, **_):
        return JPEG


@contextlib.contextmanager
def world(tmp):
    """An A1, a P1S, a P2S with two AMS and a Klipper printer; fixed time and tokens; nothing leaves this process."""
    tmp, sent, clock = Path(tmp), [], FakeClock(0.0)
    links = {alias: Bambu(alias, sent) for alias in ("a1", "p1", "p2")}
    links["kl"] = Klipper(sent)
    for alias in STORE:
        (tmp / f"{alias}.json").write_text(json.dumps({**PROFILE, "kind": "moonraker"} if alias == "kl" else PROFILE))
    onboard.save_store(tmp / "printers.json", {alias: {"host": "h", "name": alias.upper(), "model": model} for alias, model in STORE.items()})
    app = make_app(clock=clock, cfg={"printers": {alias: i for i, alias in enumerate(STORE, 1)}, "tokens": {}, "control": True, "profiles": str(tmp),
                        "public_url": "http://pygmy.test"}, db=None, links=links, feeds={alias: Feed() for alias in links})
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("PYGMY_")}, "STATE_DIRECTORY": str(tmp)}
    ids = itertools.count(1)
    with mock.patch.dict("os.environ", env, clear=True), installed(app), contextlib.ExitStack() as stack:
        server.open_db(str(tmp / "state.db"))
        stack.callback(app.db.close)
        stack.enter_context(mock.patch.multiple(library, FOLDER=library.FOLDER, CAP=library.CAP))
        library.setup(str(tmp / "files"))
        slicer.setup("", "")
        stack.enter_context(mock.patch("secrets.token_urlsafe", lambda n=32: f"token-{next(ids):04d}"))
        stack.enter_context(mock.patch("time.time", lambda: NOW))
        stack.enter_context(mock.patch("time.sleep", lambda s: None))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        app.app_call.on = False  # an agent: it gets the plate photo
        yield app, links, clock, sent


def dump():
    """[[what happened, result, what reached the printers], ...]"""
    steps, keys = [], itertools.count(1)

    def note(what, result):
        steps.append([what, json.loads(json.dumps(result)), sent[:]])
        sent.clear()

    def call(tool, printer="a1", key=True, **args):
        """One tools/call; a control command gets a fresh key. Returns the answer, or {} after a refusal."""
        if key and "idempotency_key" in server.TOOLS[tool][2]["properties"]:
            args.setdefault("idempotency_key", f"key-{next(keys):06d}")
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {"printer": printer, **args}}}
        result = server.dispatch(msg)["result"]
        shown = [json.loads(c["text"]) if c["type"] == "text" else {"type": c["type"], "bytes": len(c["data"])} for c in result["content"]]
        note([tool, printer, args], {"isError": result["isError"], "content": shown})
        return {} if result["isError"] else shown[-1]

    def confirm(what, printer="a1", **args):
        """prepare_<what>, then confirm_<what> when a token came back."""
        token = call(f"prepare_{what}", printer, **args).get("confirm_token")
        if token:
            call(f"confirm_{what}", printer, token=token)
        return token

    def feed(alias, **report):
        links[alias].feed({"print": report})

    with tempfile.TemporaryDirectory() as tmp, world(tmp) as (app, links, clock, sent):
        def rest():
            clock.now += 1000  # the last move is over

        # --- Motion, A1: homed is what Pygmy did, Z comes down freely only at the safe pose ---
        note("axes before", server.axes_of("a1"))
        call("move", x=-48, y=0, z=10)
        call("prepare_move", x=1, y=1, z=20)
        call("prepare_home", axes="z")
        confirm("home", axes="xy")
        token = confirm("home", axes="all")
        call("confirm_home", token=token)  # used
        call("confirm_home", token="nonsense")
        call("confirm_home", token="nonsense", idempotency_key="short")
        call("move", x=-48, z=10)
        call("move", x=-48, y=256, z=100)
        call("prepare_move", x=300, y=0, z=10)
        call("prepare_move", x=10, y=10, z=0.5)
        call("prepare_move", x=10, y=10, z=5)
        call("prepare_move")
        confirm("move", x=10, y=20, z=100)
        call("move", y=30)  # still moving
        rest()
        call("move", y=30.5, idempotency_key="key-replayed")
        call("move", y=30.5, idempotency_key="key-replayed")
        call("move", y=31, idempotency_key="key-replayed")
        rest()
        call("move", z=50)
        call("move", x=-48, y=256, z=50)
        rest()
        note("axes after", server.axes_of("a1"))
        server.set_plate_pending("a1", True)
        call("prepare_home", axes="all")
        call("move", y=100)
        confirm("move", y=100)
        rest()
        confirm("home", axes="xy")
        server.set_plate_pending("a1", False)
        app.app_call.on = True  # the phone: no photo
        call("prepare_home", axes="all")
        app.app_call.on = False
        links["a1"].can_send = False
        confirm("home", axes="all")
        links["a1"].can_send = True
        for state in ("RUNNING", "PAUSE"):
            feed("a1", gcode_state=state)
            call("prepare_home", axes="all")
            call("move", y=10)
        feed("a1", gcode_state="IDLE")
        for tool, extra in (("jog", {"axis": "x", "distance": 1}), ("home", {"axes": "all"}), ("motors_off", {})):
            call(tool, **extra)  # Klipper only
        links["a1"].drops += 1
        call("move", y=10)  # the link dropped: homing lost
        # P1S: the printer says it is homed; the cutter corner is refused
        call("prepare_move", "p1", x=128, y=128, z=20)
        feed("p1", home_flag=7)
        for target in ({"x": 0, "y": 0, "z": 20}, {"x": 10, "y": 20, "z": 20}, {"x": 128, "y": 128, "z": 251}, {"x": -1, "y": 128, "z": 20}):
            call("prepare_move", "p1", **target)
        confirm("move", "p1", x=0, y=40, z=20)
        rest()
        call("prepare_move", "p1", x=40, y=0)  # crosses the corner
        call("move", "p1", z=15)
        confirm("move", "p1", z=15)
        rest()
        call("move", "p1", x=128, y=128)
        feed("p1", home_flag=0)
        note("p1 axes after M18", server.axes_of("p1"))
        # A model nobody measured
        call("prepare_home", "p2", axes="xy")
        call("move", "p2", x=1, y=1, z=20)
        note("envelopes", {alias: server.envelope_of(alias) for alias in STORE})
        note("measured", {alias: server.motion_measured(alias) for alias in STORE})
        # Klipper
        confirm("home", "kl", axes="xy")
        call("home", "kl", axes="z")
        call("home", "kl", axes="xy", idempotency_key="key-kl-home")
        call("home", "kl", axes="xy", idempotency_key="key-kl-home")
        call("jog", "kl", axis="x", distance=10)
        call("prepare_move", "kl", x=1, y=1, z=20)
        links["kl"].state["axes"]["homed"] = "xyz"
        call("jog", "kl", axis="x", distance=10, idempotency_key="key-kl-jog")
        call("jog", "kl", axis="x", distance=10, idempotency_key="key-kl-jog")
        call("jog", "kl", axis="y", distance=1)
        rest()
        for axis, distance in (("z", -29.5), ("x", -100), ("x", 101), ("e", 1), ("z", -5.25)):
            call("jog", "kl", axis=axis, distance=distance)
        rest()
        confirm("move", "kl", x=100, y=100, z=50)
        rest()
        server.set_plate_pending("kl", True)
        call("home", "kl", axes="all")
        server.set_plate_pending("kl", False)
        call("home", "kl", axes="all")
        call("motors_off", "kl")
        links["kl"].state["state"] = "RUNNING"
        call("motors_off", "kl")
        call("jog", "kl", axis="x", distance=1)
        links["kl"].state["axes"] = None
        call("prepare_move", "kl", x=1)
        links["kl"].state.update(state="IDLE", axes={"homed": "xyz", "min": [0, 0, 0], "max": [300, 300, 260], "pos": [10, 20, 30]})

        # --- Options and maintenance ---
        for alias in ("a1", "kl"):
            call("set_print_speed", alias, level=2)  # not printing
            links[alias].feed({"print": {"gcode_state": "RUNNING"}}) if alias == "a1" else links[alias].state.update(state="RUNNING")
            call("set_print_speed", alias, level=3)
            call("set_print_speed", alias, level=5)
            for fan, percent in (("part", 50), ("aux", 100), ("chamber", 1), ("part", 101), ("left", 1)):
                call("set_fan", alias, fan=fan, percent=percent)
            call("clear_errors", alias)
            call("set_light", alias, on=True)
            call("set_light", alias, on=False, light="output_pin caselight")
            call("set_light", alias, on="yes")
        call("set_detector", module="spaghetti_detector", enabled=True, sensitivity="high")
        call("set_detector", module="airprint_detector", enabled=False)
        call("set_detector", module="nose", enabled=True)
        call("set_detector", module="airprint_detector", enabled=1)
        call("set_detector", module="airprint_detector", enabled=True, sensitivity="max")
        for option in ("auto_recovery", "sound_enable", "nozzle_blob_detect", "pygmy_spaghetti", "pygmy_spaghetti_pause", "pygmy_start_photo"):
            call("set_print_option", option=option, enabled=False)
        call("set_print_option", option="auto_recovery")
        call("set_print_option", option="nothing", enabled=True)
        call("set_print_option", option="pygmy_flow_cali", mode="auto")
        call("set_print_option", option="pygmy_flow_cali", mode="maybe")
        call("set_print_option", option="pygmy_default_process", process="Fine")
        call("set_print_option", option="pygmy_default_process", process="")
        call("set_print_option", option="filament_sensor:runout", enabled=True)
        links["kl"].raw["filament_switch_sensor runout"] = {"enabled": False}
        call("set_print_option", "kl", option="filament_sensor:runout", enabled=True)
        call("set_print_option", "kl", option="filament_sensor:a b", enabled=True)
        note("switches", [server.spaghetti_watch_on("a1"), server.spaghetti_pause_on("a1"), server.start_photo_on("a1"), server.flow_cali("a1"),
                          server.start_photo_on("p1"), server.flow_cali("p1")])
        call("dismiss_spaghetti")
        watch = app.watches["a1"] = mock.Mock(verdict="warning", print="cube", muted=False, score=0.5, error=None, paused=None)
        call("dismiss_spaghetti")
        note("watch", [watch.muted, watch.verdict])
        # Skip objects
        feed("a1", subtask_name="cube")
        app.objects_cache["a1", "cube"] = ([{"id": str(i), "label": f"cube {i}", "n": i, "bbox": None, "polygon": None, "skipped": False, "current": False}
                                            for i in (1, 2, 3)], None, None)
        for args in ({}, {"objects": ["9"]}, {"objects": ["1", "2", "3"]}, {"objects": ["1"], "obj_ids": [1]}, {"obj_ids": ["1"]}):
            call("prepare_skip_objects", **args)
        confirm("skip_objects", obj_ids=[1])
        note("skipped", sorted(app.skipped["a1", "cube"]))
        confirm("skip_objects", "kl", objects=["cube_2"])
        call("prepare_skip_objects", "kl", objects=["bad;name"])
        call("prepare_skip_objects", "kl", obj_ids=[1])
        sheet = call("prepare_skip_objects", "kl", objects=["cube_2"])
        links["kl"].state["subtask_name"] = "other"
        call("confirm_skip_objects", "kl", token=sheet.get("confirm_token"))
        # Stop, calibration
        call("prepare_calibration", items=["vibration"])  # printing
        confirm("stop")
        call("prepare_stop")
        confirm("calibration", items=["vibration", "bed_leveling"])
        note("axes after a calibration", "a1" in app.axes)
        call("prepare_calibration", items=["nose"])
        # Temperatures
        call("set_temperature", heater="bed", target=60)
        call("set_temperature", heater="bed", target=90)
        call("set_temperature", heater="nozzle", target=400)
        call("set_temperature", heater="ear", target=1)
        confirm("temperature", heater="nozzle", target=280)
        call("set_temperature", "kl", heater="chamber", target=0)
        call("prepare_temperature", "kl", heater="chamber", target=80)
        call("prepare_temperature", heater="chamber", target=40)
        call("recheck", "kl", key=False)
        # A prompt of the printer
        links["a1"].serial = "03919A000000000"  # the catalogue of buttons is per model
        feed("a1", print_error=0x07FF8007, job_id="77", subtask_id="88", gcode_state="PAUSE")
        call("prepare_answer", code="07FF8007", action=999)
        call("prepare_answer", code="DEADBEEF", action=7)
        call("prepare_answer", "kl", code="07FF8007", action=7)
        confirm("answer", code="07FF8007", action=7)
        sheet = call("prepare_answer", code="07FF8007", action=8)
        feed("a1", print_error=0, gcode_state="IDLE")
        call("confirm_answer", token=sheet.get("confirm_token"))
        # The external spool
        for tray_now, sensor in (("255", 0), ("254", 1)):
            feed("a1", ams={"tray_now": tray_now, "ams": []}, hw_switch_state=sensor)
            confirm("load_filament")
            confirm("unload_filament")
        note("filament change", [server.filament_change({"ams_status": s, "stage": st, "tray_now": t, "ams": a}) for s, st, t, a in (
            (0, 0, 254, []), (0x102, 0, 254, []), (0x105, 22, 1, [{}]), (0x105, 0, 1, [{}]), (0x107, 22, 1, [{}]), (0x1FF, 0, 1, [{}]))])

        # --- Nozzle, spools, AMS, plate ---
        call("set_nozzle", diameter=0.6, type="hardened_steel")
        call("set_nozzle", diameter=0.5, type="hardened_steel")
        call("set_nozzle", diameter=0.4, type="brass")
        call("set_spool", profile_id="GFL99", color="FF0000FF")
        call("set_spool", profile_id="GFL99", color="ff0000ff")
        call("set_spool", profile_id="nope", color="FF0000FF")
        call("set_spool", "kl", profile_id="GFG99", color="00FF00FF")
        note("stored spool", server.stored_spool("kl"))
        feed("p2", ams={"tray_now": "0", "ams": [
            {"id": "0", "info": "3", "tray": [tray(0, "PLA", "FFFFFFFF", "GFA00"), tray(1, "PETG", "FF0000FF", "GFG99"), tray(2), tray(3, "PLA", "FF0000FF", "GFL99")]},
            {"id": "128", "info": "4", "tray": [tray(0, "PA", "000000FF", "GFN99")]},
            {"id": "1", "info": "1", "tray": [tray(0)]}]}, vt_tray=tray(254, "PLA", "0000FFFF", "GFL99"))
        for slot in ("A2", "HT1", "Z9"):
            call("set_spool", "p2", profile_id="GFL99", color="FF0000FF", slot=slot)
            call("read_filament", "p2", slot=slot)
        feed("p2", gcode_state="RUNNING")
        call("set_spool", "p2", profile_id="GFL99", color="FF0000FF", slot="A2")
        call("set_spool", "p2", profile_id="GFL99", color="FF0000FF")
        call("read_filament", "p2", slot="A2")
        call("read_filament", "p2", slot="HT1")
        call("ams_dry", "p2", unit="A", action="start", temp=55, hours=8)
        feed("p2", gcode_state="IDLE")
        for args in ({"unit": "A", "action": "start", "temp": 55, "hours": 8}, {"unit": "HT", "action": "start", "temp": 85, "hours": 12},
                     {"unit": "A", "action": "stop"}, {"unit": "A", "action": "start", "temp": 85, "hours": 8}, {"unit": "A", "action": "start", "temp": 55, "hours": 25},
                     {"unit": "B", "action": "start", "temp": 55, "hours": 8}, {"unit": "D", "action": "stop"}, {"unit": "A", "action": "pause"}):
            call("ams_dry", "p2", **args)
        call("set_plate", plate="Cool Plate")
        call("set_plate", plate="Glass")
        # Which spool feeds a file
        one = server.upload_file("one.gcode.3mf", make_3mf(model="A1", colors=("#FFFFFF",)))
        two = server.upload_file("two.gcode.3mf", make_3mf(model="A1", filaments=("PLA", "PETG"), colors=("#FF0000", "#FF0000")))
        note("uploads", [one, two, server.load_upload(one["file_id"]), server.upload_filaments(two["file_id"]), server.upload_color(two["file_id"])])
        raw = links["p2"].snapshot()

        def tried(fn, *args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except (server.ToolError, ValueError) as err:
                return [type(err).__name__, str(err)]

        fid, both = one["file_id"], server.upload_filaments(two["file_id"])
        single, upload = server.upload_filaments(fid), server.load_upload(fid)
        note("plate", [server.plate_mismatch("a1", {**upload, "plate": p}) for p in (None, "Cool Plate", "High Temp Plate")]
             + [server.plate_mismatch("p1", {**upload, "plate": "Cool Plate"}), server.plate_type("a1"), server.plate_type("kl")])
        note("load_upload", tried(server.load_upload, 999))
        note("upload_file", tried(server.upload_file, "../x", b""))
        note("pick_slot", [tried(server.pick_slot, slot, fid, raw) for slot in ("A2", "A3", "J1", "external", "a4")])
        note("chosen_feed", tried(server.chosen_feed, fid, raw))
        note("check_compatible", [tried(server.check_compatible, {"slicer_model": m}, server.load_upload(f), raw, "#FFFFFF", f, None, "p2")
                                  for m in ("A1", "Bambu Lab P1S") for f in (fid, two["file_id"])])
        note("feeds", [tried(server.multi_feed, both, raw), tried(server.multi_feed, both, raw, [3, 254]), tried(server.multi_feed_tuple, both, {}),
                       *(tried(server.slots_feed, s, f, raw) for s, f in ((["A1", "A2"], both), (["A1"], both), (["external"], single),
                                                                         (["external", "A2"], both), (["A3"], single), (["HT"], single), (["x"], single)))])
        note("spool_sheet", [server.spool_sheet(alias, links[alias].snapshot(), upload, "#FFFFFF", f, stored)
                             for alias in ("p2", "a1", "kl") for f, stored in ((single, None), (both, [3, 1]))])
        note("token_filaments", [server.token_filaments({"file_id": fid}), server.token_filaments({"reprint": {"filament": "PLA"}})])
        note("printer_filaments", {alias: server.printer_filaments(alias, links[alias].snapshot()) for alias in links})
        note("slot_filament", [tried(server.slot_filament, "p2", raw, slot) for slot in ("A1", "A3", None)])
        note("spool ids", [[e["id"] for e in server.spool_entries("a1")], server.catalog_name("GFL04"), server.catalog_name("no"), len(server.spool_profiles("a1"))])
        call("printer_info", "p2")
        for alias in links:
            call("status", alias)
        for table in TABLES:
            note(["table", table], [list(r) for r in app.db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()])
    return steps


def text(steps):
    return "[\n" + ",\n".join(json.dumps(step, ensure_ascii=False) for step in steps) + "\n]\n"  # a step a line


class CommandsGolden(unittest.TestCase):
    maxDiff = None

    def test_every_command_is_unchanged(self):
        golden, now = json.loads(GOLDEN.read_text(encoding="utf-8")), json.loads(text(dump()))
        for want, got in zip(golden, now):
            self.assertEqual(want, got)
        self.assertEqual(len(golden), len(now))


if __name__ == "__main__":
    steps = dump()
    GOLDEN.write_text(text(steps), encoding="utf-8")
    print(f"wrote {GOLDEN}")
