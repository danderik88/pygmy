"""What the status, printer info, files, objects, preview and camera tools answer for Bambu and Klipper printers.

After a wanted change, rewrite tests/data/files_golden.json with: python tests/test_files_golden.py
"""
import base64
import io
import itertools
import json
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import server  # noqa: E402
import camera  # noqa: E402
import ftps  # noqa: E402
import go2rtc  # noqa: E402
from test_commands_golden import NOW, STORE, text, tray, world  # noqa: E402
from test_skip_objects import PNG, make_orca_3mf  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "data" / "files_golden.json"
CUBES = [(99, "cube_a"), (119, "cube_b"), (139, "cube_c")]
TABLES = ("prints", "error_codes", "settings")


class DeadFeed:
    def latest(self, **_):
        raise camera.CameraError("no answer")


def project_3mf():
    """An unsliced project with a picture per plate."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in (1, 2):
            z.writestr(f"Metadata/plate_{n}.png", PNG + bytes([n]))
    return buf.getvalue()


def uploaded_3mf():
    """make_orca_3mf with the printer model and the estimates an upload is checked for."""
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(make_orca_3mf(CUBES))) as src, zipfile.ZipFile(buf, "w") as z:
        for name in src.namelist():
            data = src.read(name)
            if name == "Metadata/project_settings.config":
                data = json.dumps({"printer_model": "A1", "nozzle_diameter": ["0.4"]}).encode()
            elif name == "Metadata/slice_info.config":
                data = data.replace(b"<plate>", b'<plate><metadata key="prediction" value="1405"/><metadata key="weight" value="9.15"/>')
            z.writestr(name, data)
    return buf.getvalue()


def dump():
    """[[what happened, result], ...]"""
    steps = []

    def note(what, result):
        steps.append([what, json.loads(json.dumps(result))])

    def call(tool, printer="a1", app=False, **args):
        """One tools/call, by an agent or by the app. Pictures are shown by their size."""
        kit.app_call.on = app
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {"printer": printer, **args}}}
        result = server.dispatch(msg)["result"]
        kit.app_call.on = False
        note([tool, printer, args], {"isError": result["isError"], "content": [
            json.loads(c["text"]) if c["type"] == "text" else {"type": c["type"], "bytes": len(c["data"])} for c in result["content"]]})

    def reads():
        """Wait for the background reads of the printers' files."""
        for thread in threading.enumerate():
            if thread.name == "printer-files":
                thread.join(10)

    def listed(printer, **args):
        call("printer_files", printer, **args)
        reads()
        call("printer_files", printer, **args)

    def feed(alias, **report):
        links[alias].feed({"print": report})

    cubes = make_orca_3mf(CUBES)
    on_printer = {"cache/cubes.gcode.3mf": cubes, "zeros.gcode.3mf": b"\0" * 5000}
    listing = [{"name": p.rsplit("/", 1)[-1], "path": p, "mtime": NOW - 100 * i, "size": len(d)} for i, (p, d) in enumerate(on_printer.items(), 1)]

    def read_until(host, code, path, enough, check_cert=None, **_):
        if path not in on_printer:
            raise ftps.NotFoundError("550")
        data = on_printer[path]
        for i in range(0, len(data), 512):
            if enough(data[i:i + 512]):
                return data[:i + 512], True
        return data, False

    def moonraker(method, path, **query):
        if path == "/server/history/list":
            return {"result": {"jobs": [{"filename": "a.gcode", "status": "completed", "end_time": NOW - 50}, {"filename": "gone.gcode", "status": "error", "start_time": NOW - 60},
                                        {"filename": "a.gcode", "status": "cancelled", "end_time": NOW - 500}, {"status": "completed"}]}}
        if path == "/server/files/list":
            return {"result": [{"path": "a.gcode"}, {"path": "never_printed.gcode"}]}
        raise OSError(f"no {path}")

    with tempfile.TemporaryDirectory() as tmp, world(tmp) as (kit, links, _clock, _sent), \
            mock.patch.object(ftps, "list_files", lambda *a, **k: listing), mock.patch.object(ftps, "read_until", read_until), \
            mock.patch.object(go2rtc, "webrtc_answer", lambda alias, offer: f"answer to {offer} from {alias}"):
        links["kl"]._request = moonraker
        links["kl"].thumbnail = lambda name: PNG if name == "a.gcode" else None

        # --- Status and printer info ---
        for alias in STORE:
            call("status", alias)
            call("printer_info", alias)
        feed("a1", gcode_state="PAUSE", subtask_name="cubes", print_error=0x07018007, hms=[
            {"attr": 0x07002000, "code": 0x00020002}, {"attr": 0x05000100, "code": 0x00030004}, {"attr": 0x03000100, "code": 0x00010001}],
            vt_tray=tray(254, "PETG", "00FF00FF", "GFG99"))
        for tool in ("status", "printer_info", "hms_diagnose"):
            call(tool)
        call("hms_diagnose", "kl")
        feed("p1", home_flag=7, chamber_temper=5)
        feed("p2", gcode_state="RUNNING", chamber_temper=41, ams={"tray_now": "0", "ams": [
            {"id": "0", "info": "3", "tray": [tray(0, "PLA", "FFFFFFFF", "GFA00"), tray(1, "ABS", "FF0000FF", "GFB99"), tray(2), tray(3)]},
            {"id": "128", "info": "4", "tray": [tray(0, "PA", "000000FF", "GFN99")]}]})
        links["kl"].state.update(state="RUNNING", subtask_name="a", chamber_temp=33.5, idle_error="Probe missed")
        links["kl"].state["filament_switch_sensor runout"] = {"enabled": True, "filament_detected": False}
        links["kl"].state["axes"]["homed"] = "xy"
        kit.watches["p2"] = mock.Mock(verdict="warning", score=0.4, error=None, paused=True)
        server.set_plate_pending("p1", True)
        for alias in ("p1", "p2", "kl"):
            call("status", alias)
            call("printer_info", alias)
        links["kl"].state["axes"] = None
        call("status", "kl")
        call("status", "nobody")
        call("printer_info", file_id=99)
        call("error_log")

        # --- History and files ---
        mine = server.upload_file("mine.gcode.3mf", uploaded_3mf())["file_id"]
        call("printer_info", file_id=mine)
        for name, fid, result in (("Cubes.3mf", None, "ok"), ("mine.gcode.3mf", mine, "failed"), ("lost.3mf", 77, "ok"), ("open.3mf", None, None)):
            server.record_print("a1", name, fid)
            if result:
                server.finish_print("a1", result, name.lower())
        note("history", [server.print_history("a1", 10), sorted(server.reachable_file_ids()), sorted(server.history_file_ints()), sorted(server.history_file_ids())])
        listed("a1")
        call("printer_files", limit=1)
        call("printer_files", limit=0)
        call("printer_files", limit=-1)
        listed("kl", limit=0)
        links["p2"].host = None
        with mock.patch.object(ftps, "list_files", mock.Mock(side_effect=ftps.FtpError("timed out"))):
            listed("p2")
        server.invalidate_printer_files("a1")
        note("invalidated", kit.printer_files["a1"]["at"])
        for args in ({"path": "cache/cubes.gcode.3mf"}, {"path": "cache/cubes.gcode.3mf"}, {"path": "zeros.gcode.3mf"}, {"path": "no.gcode.3mf"}, {"file_id": mine}, {"file_id": 77}, {}, {"file_id": "7"}):
            call("printer_file_thumb", app=True, **args)
        call("printer_file_thumb", "kl", app=True, path="a.gcode")
        call("printer_file_thumb", "kl", app=True, path="b.gcode")
        call("file_preview", app=True, file_id=mine)
        call("file_preview", app=True, file_id=77)
        kit.db.execute("INSERT INTO print_requests (id, printer, url, created, facts) VALUES (5, 'a1', '', 0, '{}')")
        kit.db.execute("INSERT INTO models VALUES (5, ?)", (project_3mf(),))
        for plate in (1, 2, 3, "x"):
            call("plate_preview", app=True, id=5, plate=plate)
        call("plate_preview", app=True, id=6, plate=1)

        # --- Objects and previews of the print running now ---
        call("print_objects", "p1")  # idle
        call("print_objects")  # the file on the printer
        call("print_preview", app=True)
        note("cached", sorted(map(list, kit.objects_cache)))
        kit.skipped["a1", "cubes"] = {"119"}
        feed("a1", s_obj=[99])
        call("print_objects")
        for job in ("zeros", "nowhere", "mine"):
            feed("a1", subtask_name=job, s_obj=[])
            if job == "mine":
                server.record_print("a1", "mine.gcode.3mf", mine)
            call("print_objects")
            call("print_preview", app=True)
        feed("a1", gcode_state="FINISH")
        call("print_objects")
        call("print_preview", app=True)
        note("forgotten", [len(kit.objects_cache), len(kit.skipped)])
        links["kl"].state["axes"] = {"homed": "xyz", "min": [-5, -5, -2], "max": [300, 300, 260], "pos": [10, 20, 30]}
        links["kl"].raw["print_stats"] = {"filename": "a.gcode"}
        links["kl"].objects["objects"].append({"name": "tri", "center": None, "polygon": [[1, 2], [30, 2], [30, 40]]})
        links["kl"].objects["excluded_objects"] = ["cube_2"]
        call("print_objects", "kl")
        call("print_preview", "kl", app=True)
        for objects in ({"objects": [], "excluded_objects": [], "current_object": None}, None):
            links["kl"].objects = objects
            call("print_objects", "kl")

        # --- Camera ---
        for alias in ("a1", "p1"):
            call("camera_snapshot", alias)
            call("plate_photo", alias)
        links["p1"].can_send = False
        feed("p1", lights_report=[{"node": "chamber_light", "mode": "off"}])
        call("camera_snapshot", "p1")
        call("plate_photo", "p1")
        note("frame", base64.b64encode(server.latest_frame("a1")).decode())
        note("frame, Klipper", base64.b64encode(server.latest_frame("kl")).decode())
        kit.feeds["a1"] = DeadFeed()
        call("camera_snapshot")
        note("no frame", server.latest_frame("a1"))
        kit.feeds.clear()
        note("feeds", {alias: type(server.feed_of(alias)).__name__ for alias in STORE})
        note("one feed per printer", server.feed_of("a1") is server.feed_of("a1"))
        for alias, args in (("p2", {"offer": "sdp"}), ("p2", {}), ("a1", {"offer": "sdp"})):
            call("camera_webrtc", alias, app=True, **args)
        reads()
        for table in TABLES:
            note(["table", table], [list(r) for r in kit.db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()])
    return steps


class FilesGolden(unittest.TestCase):
    maxDiff = None

    def test_every_answer_is_unchanged(self):
        golden, now = json.loads(GOLDEN.read_text(encoding="utf-8")), json.loads(text(dump()))
        for want, got in zip(golden, now):
            self.assertEqual(want, got)
        self.assertEqual(len(golden), len(now))


if __name__ == "__main__":
    steps = dump()
    GOLDEN.write_text(text(steps), encoding="utf-8")
    print(f"wrote {GOLDEN}")
