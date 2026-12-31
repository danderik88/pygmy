"""What the phone and the agents get while a file is sliced, queued and started: every reply, what reaches the printer and the slicer, and the rows left in the database.

After a wanted change, rewrite tests/data/print_golden.json with: python tests/test_print_golden.py
"""
import base64
import contextlib
import io
import itertools
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import installed, make_app, server  # noqa: E402
import fetch  # noqa: E402
import ftps  # noqa: E402
import library  # noqa: E402
import slicer  # noqa: E402
from moonraker_link import MoonrakerLink  # noqa: E402
from test_pygmy_print_start import make_3mf  # noqa: E402
from test_slicer_worker import SlicerServer, SlicerState, model_3mf  # noqa: E402
from tools import camera, files  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "data" / "print_golden.json"
NOW = 1_800_000_000.0
JPEG = b"\xff\xd8fake-jpeg"
LINK = "https://www.printables.com/model/1-cube"
TABLES = ("commands", "locks", "uploads", "settings", "print_requests", "queue", "prints")
PROFILE = {"model": "A1", "slicer_model": "A1", "command_timeout_s": 0.2, "start_timeout_s": 0.2,
           "supports": {"start": True, "stop": True}, "limits": {}}


def tray(i, material, color):
    return {"id": i, "tray_type": material, "tray_color": color, "tray_info_idx": "GFA00"}


class Bambu:
    """A printer that starts whatever it is sent; `sent` keeps what reached it."""
    host, access_code, fingerprint_dir = "h", "c", "/nonexistent"

    def __init__(self, sent, ams=()):
        self.sent, self.starts = sent, True
        self.state = {"connected": True, "state": "IDLE", "hms_errors": [], "ams": list(ams),
                      "vt_tray": [{"id": 254, **tray(254, "PLA", "FFFFFFFF")}], "nozzles": [{"nozzle_diameter": "0.4"}]}

    def snapshot(self):
        return json.loads(json.dumps(self.state))

    def start_print(self, *args, **kwargs):
        self.sent.append(["start_print", *args, kwargs])
        if self.starts:
            self.state["state"] = "PREPARE"
        return True

    def gcode(self, text):
        self.sent.append(["gcode", text])
        return True


def klipper(sent):
    link = mock.Mock(spec=MoonrakerLink)
    link.state = {"connected": True, "state": "IDLE", "hms_errors": [], "ams": [], "nozzles": []}
    link.snapshot.side_effect = lambda: json.loads(json.dumps(link.state))
    link.thumbnail.return_value = b"png"
    link.start_print.side_effect = lambda *a: (sent.append(["klipper start_print", *a]), link.state.update(state="RUNNING"))
    return link


class Feed:
    def latest(self, **_):
        return JPEG


@contextlib.contextmanager
def world(tmp):
    """Three printers, a slicer that answers at once, fixed clock and tokens; nothing leaves this process."""
    tmp, sent = Path(tmp), []
    colours = Bambu(sent, [{"id": 0, "tray": [tray(0, "PLA", "FFFFFFFF"), tray(1, "PETG", "FF0000FF"), tray(3, "PLA", "FF0000FF")]}])
    links = {"a1": Bambu(sent), "ams": colours, "kl": klipper(sent)}
    for alias in links:
        profile = {**PROFILE, "kind": "moonraker"} if alias == "kl" else PROFILE
        (tmp / f"{alias}.json").write_text(json.dumps(profile))
    app = make_app(cfg={"printers": {"a1": 1, "ams": 2, "kl": 3}, "tokens": {}, "control": True, "profiles": str(tmp),
                        "public_url": "http://pygmy.test", "orca_wake_url": None},
                   db=None, links=links, feeds={alias: Feed() for alias in links})
    state = SlicerState()
    srv = SlicerServer(("127.0.0.1", 0), state)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("PYGMY_")}, "STATE_DIRECTORY": str(tmp)}
    ids = itertools.count(1)
    with mock.patch.dict("os.environ", env, clear=True), installed(app), contextlib.ExitStack() as stack:
        stack.callback(srv.server_close)
        stack.callback(srv.shutdown)
        server.open_db(str(tmp / "state.db"))
        stack.callback(app.db.close)
        stack.callback(slicer.setup, "", "")
        stack.enter_context(mock.patch.multiple(library, FOLDER=library.FOLDER, CAP=library.CAP))
        library.setup(str(tmp / "files"))
        slicer.setup(srv.url, "secret")
        for target, name, fake in (
                (files, "PF_SPAWN", lambda fn: None), (camera, "with_light", lambda *a, **k: (JPEG, True)),
                (ftps, "upload", lambda host, code, name, data, **_: sent.append(["ftps upload", name, len(data) > 0])),
                (ftps, "download", mock.Mock(side_effect=ftps.NotFoundError("550"))),
                (fetch, "fetch_model", lambda url: ("cube.stl", b"solid x", ["other.3mf"]))):
            stack.enter_context(mock.patch.object(target, name, fake))
        stack.enter_context(mock.patch("secrets.token_urlsafe", lambda n=32: f"token-{next(ids):04d}"))
        stack.enter_context(mock.patch("time.time", lambda: NOW))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))  # failed slices log their traceback
        server.APP_CALL.on = True
        yield app, links, state, sent


def dump():
    """[[what happened, result], ...]"""
    steps = []

    def note(what, result):
        steps.append([what, json.loads(json.dumps(result))])
        return result

    def call(tool, printer="a1", **args):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {"printer": printer, **args}}}
        result = server.dispatch(msg)["result"]
        body = result["content"][-1]["text"]
        shown = [c if c["type"] == "text" else {"type": c["type"], "bytes": len(c["data"])} for c in result["content"]]
        note([tool, printer, args], {"isError": result["isError"], "content": shown})
        return {} if result["isError"] else json.loads(body)

    def upload(name="cubo.gcode.3mf", **what):
        return server.upload_file(name, make_3mf(**{"model": "A1", **what}))["file_id"]

    def start(printer, prepared, key, **args):
        call("confirm_print_start", printer, token=prepared["confirm_token"], idempotency_key=key, **args)
        links[printer].state["state"] = "FINISH"

    with tempfile.TemporaryDirectory() as tmp, world(tmp) as (app, links, slicing, sent):
        # Print start
        one, two = upload(colors=("#FFFFFF",)), upload("due.gcode.3mf", filaments=("PLA", "PLA"), colors=("#FFFFFF", "#FF0000"))
        start("a1", call("prepare_print_start", file_id=one), "key-start-1")
        call("confirm_print_start", token="token-0001", idempotency_key="key-start-2")  # refused: used
        start("ams", call("prepare_print_start", "ams", file_id=upload("scelto.gcode.3mf"), slot="A4"), "key-start-3")
        sheet = call("prepare_print_start", "ams", file_id=two)
        call("confirm_print_start", "ams", token=sheet["confirm_token"], idempotency_key="key-start-4", slots=["A1", "A2"])  # PETG
        start("ams", sheet, "key-start-5", slots=["A4", "A1"])
        call("prepare_print_start", "ams", file_id=one, slot="A2")  # refused: holds PETG
        call("prepare_print_start", file_id=999)
        call("prepare_print_start", file_id=upload("altro.gcode.3mf", model="Bambu Lab P1S"))
        call("prepare_print_start", file_id=upload("ugello.gcode.3mf", nozzle="0.6"))
        call("prepare_print_start", "nobody", file_id=one)
        links["a1"].state["ams_units"] = [{"unit": "A", "drying": True}]
        call("prepare_print_start", file_id=one)
        call("set_print_option", option="pygmy_start_photo", enabled=False)
        call("prepare_print_start", file_id=one)
        links["a1"].state["state"] = "RUNNING"
        call("prepare_print_start", file_id=one)
        call("prepare_reprint", name="cubo.gcode.3mf")
        links["a1"].state["state"] = "FINISH"
        # Reprint
        server.PRINTER_FILES["a1"] = {"files": [], "error": None, "at": 9e18, "gen": 0, "running": False}
        start("a1", call("prepare_reprint", name="cubo.gcode.3mf"), "key-start-6")  # gone from the printer: Pygmy's copy
        call("prepare_reprint", name="mai.gcode.3mf")
        call("prepare_reprint", name="../x")
        with mock.patch.object(ftps, "download", return_value=make_3mf(model="A1", colors=("#FF0000",))):
            start("ams", call("prepare_reprint", "ams", name="sopra.gcode.3mf"), "key-start-7")
        server.PRINTER_FILES["kl"] = {"files": [{"name": "dir/x.gcode", "path": "dir/x.gcode", "when": 1, "result": "ok", "on_printer": True}],
                                      "error": None, "at": 9e18, "gen": 0, "running": False}
        start("kl", call("prepare_reprint", "kl", name="dir/x.gcode"), "key-start-8", slots=["external"])
        call("prepare_reprint", "kl", name="gone.gcode")
        # A start the printer never ran, then recheck
        links["a1"].starts = False
        links["a1"].state["state"] = "IDLE"
        sheet = call("prepare_print_start", file_id=one)
        call("confirm_print_start", token=sheet["confirm_token"], idempotency_key="key-start-9")
        note("locks", app.db.execute("SELECT * FROM locks").fetchall())
        call("recheck")
        call("recheck")
        # The plate to clear
        for state in ("RUNNING", "FINISH"):
            server.track_plate("a1", state, "cubo")
            note(["plate pending after", state], server.plate_clear_pending("a1"))
        call("plate_cleared")
        note("plate pending", server.plate_clear_pending("a1"))
        note("plate_state", [server.plate_state({"connected": True, "state": s}) for s in ("RUNNING", "IDLE")])
        # Files and queue
        call("ready_files")
        call("rename_file", file_id=two, name=" due colori.gcode.3mf")
        call("rename_file", file_id=two, name="a/b")
        call("queue_add", file_id=one)
        mine = call("queue_add", file_id=two, own=True)
        call("queue_add", file_id=999)
        call("queue_list")
        call("queue_remove", id=mine["id"])
        call("queue_remove", id=mine["id"])
        call("delete_file", file_id=one)
        call("delete_file", file_id=one)
        call("queue_list")
        # Raw G-code
        call("prepare_gcode", gcode="")
        call("confirm_gcode", token=call("prepare_gcode", gcode="G28 X")["confirm_token"], idempotency_key="key-gcode-1")
        # Requests and slicing
        call("request_print", url="https://example.com/x")
        call("request_print", url=LINK, copies=21)
        call("request_print", url=LINK, engine="server")  # refused: no slot
        orca = call("request_print", url=LINK)["request_id"]
        call("print_requests", id=orca, status="blocked", note="Which one?")
        call("reply_request", request_id=orca, reply="The first")
        call("reply_request", request_id=orca, reply="Again")
        call("cancel_request", request_id=orca)
        call("cancel_request", request_id=orca)
        call("print_requests", id=orca, status="working")  # refused: cancelled
        direct = call("request_print", url=LINK, engine="server", slot="external", copies=2, choices={"infill": 20})["request_id"]
        note("slice_once", server.slice_once())
        draft = call("request_print", url=LINK, draft=True)["request_id"]
        note("slice_once", server.slice_once())
        call("print_requests")
        call("slice_request", id=draft, slots=[])
        call("slice_request", id=draft, slots=["external"], choices={"infill": 15, "reorient": True}, copies=3)
        slicing.plates = 2
        note("slice_once", server.slice_once())
        call("print_requests")
        call("print_requests", id=draft, status="started")
        call("print_requests")
        call("print_requests", id=draft, status="started")
        call("print_requests", id=direct, status="nonsense")
        slicing.plates = 1
        phone = note("upload_model draft", server.upload_model("ams", "due.3mf", model_3mf(colors=["#FFFFFF", "#FF0000"]), draft=True))["id"]
        call("slice_request", "ams", id=phone, slots=["A1", "A4"], standard=True, choices={"infill": 99, "fresh": True})
        note("slice_once", server.slice_once())
        call("print_requests", "ams")
        note("upload_model kl", server.upload_model("ams", "kl.stl", b"solid x", draft=True))
        call("slice_request", "kl", id=phone + 1, slots=["external"])
        note("slice_once", server.slice_once())
        slicing.slice_status, slicing.error_body = 422, {"error": "too small"}
        note("upload_model fails", server.upload_model("a1", "bad.stl", b"x", engine="server", slot="external"))
        note("slice_once", server.slice_once())
        note("slice_once", server.slice_once())
        # Orca profiles and cloud
        bundle = {"machines": {"Mine 0.4": {"name": "Mine 0.4", "inherits": "Base", "nozzle_diameter": ["0.4"]}},
                  "processes": {"Fine": {"name": "Fine", "compatible_printers": ["Mine 0.4"]}},
                  "filaments": {"My PLA": {"name": "My PLA", "inherits": "Generic PLA"}}}
        (Path(tmp) / "printers.json").write_text(json.dumps({"kl": {"kind": "klipper", "name": "Kl", "model": "KLIPPER-SV08", "host": "h"},
                                                             "a1": {"name": "A1", "model": "A1", "host": "h"}}))
        with mock.patch.object(slicer, "user_bundle", lambda data: json.loads(json.dumps(bundle))), \
                mock.patch.object(slicer, "orca_user", lambda: b"zip"), mock.patch.object(slicer, "orca_login", lambda *a, **k: {}), \
                mock.patch.object(slicer, "orca_status", lambda: {"logged_in": True}), contextlib.redirect_stdout(io.StringIO()):
            zipped = base64.b64encode(b"zip").decode()
            call("orca_profiles", "kl")
            call("orca_profiles", "kl", bundle_b64="?")
            call("orca_profiles", "kl", bundle_b64=zipped, machine="Other")
            call("orca_profiles", "kl", bundle_b64=zipped)
            call("orca_profiles", "kl", loaded="My PLA")
            call("orca_profiles", "kl", loaded="Not mine")
            call("orca_profiles", "a1", loaded="My PLA")
            note("user presets", server.user_presets_for("kl", [{"filament_type": "PLA"}]))
            call("orca_profiles", "kl", remove=True)
            call("orca_cloud")
            note("cloud bundle", server.load_cloud_bundle())
            call("orca_cloud", action="logout")
            note("cloud bundle", server.load_cloud_bundle())
        note("sent to the printers", sent)
        note("sent to the slicer", [{**body, "model_b64": len(body["model_b64"])} for body in slicing.requests])  # a zip holds its own time
        for table in TABLES:
            note(["table", table], [list(r) for r in app.db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()])
    return steps


def text(steps):
    return json.dumps(steps, indent=1, ensure_ascii=False) + "\n"


class PrintGolden(unittest.TestCase):
    maxDiff = None

    def test_the_whole_path_is_unchanged(self):
        golden, now = json.loads(GOLDEN.read_text(encoding="utf-8")), json.loads(text(dump()))
        for want, got in zip(golden, now):
            self.assertEqual(want, got)
        self.assertEqual(len(golden), len(now))


if __name__ == "__main__":
    steps = dump()
    GOLDEN.write_text(text(steps), encoding="utf-8")
    print(f"wrote {GOLDEN}")
