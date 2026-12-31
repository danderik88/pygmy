"""print_objects: the object list of the running print, per brand. Run: python3 -m unittest tests.test_skip_objects"""
import base64
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from pygmy import server  # noqa: E402
import test_filament_newprint as base  # noqa: E402
from tools import files, options  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\nfake-plate"
GCODE_BODY = b"G1 X1 Y1 ; the-gcode-body-marker\n" * 2000


# Real Bambu/Orca files number each object twice: plate_N.json bbox_objects "id" (154/155/156 in a real A1 mini file)
# and slice_info.config <object identify_id> (99/119/139), which is also the G-code label ("; model label id:",
# "; start printing object, unique label id: 99") and what the printer takes in skip_objects obj_list. The fixtures
# mirror that: the test ids are the identify_ids, the bbox ids are made-up others (+ BBOX_SHIFT).
BBOX_SHIFT = 100


def objects_json(*items):
    return json.dumps({"bbox_objects": [{"id": i + BBOX_SHIFT, "name": n, "bbox": [i, i, i + 10.0, i + 10.0]}
                                        for i, n in items]})


def slice_info(plate, items):
    """Metadata/slice_info.config as OrcaSlicer writes it: one <plate> with its index and <object> rows."""
    rows = "".join(f'    <object identify_id="{i}" name="{n}" skipped="false" />\n' for i, n in items)
    return (f'<?xml version="1.0" encoding="UTF-8"?>\n<config>\n  <header>\n    <header_item key="X-BBL-Client-Type" '
            f'value="slicer"/>\n  </header>\n  <plate>\n    <metadata key="index" value="{plate}"/>\n'
            f'    <metadata key="label_object_enabled" value="true"/>\n{rows}'
            f'    <filament id="1" type="PETG" color="#FFFFFF" used_m="2.74" used_g="8.24"/>\n  </plate>\n</config>\n')


def gcode(label_ids=None):
    head = b"; HEADER_BLOCK_START\n; HEADER_BLOCK_END\n"
    if label_ids is not None:
        head += f"; model label id: {','.join(str(i) for i in label_ids)}\n".encode()
    return head + GCODE_BODY


def make_3mf(plates, gcode_plate=1, png=PNG, info=None):
    """plates: {n: json text or None}; the sliced plate is gcode_plate. info: slice_info.config text; by default
    derived from the sliced plate's json (identify_id = bbox id - BBOX_SHIFT)."""
    if info is None and plates.get(gcode_plate) is not None:
        listed = json.loads(plates[gcode_plate])["bbox_objects"]
        info = slice_info(gcode_plate, [(o["id"] - BBOX_SHIFT, o["name"]) for o in listed])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for n in plates:
            z.writestr(f"Metadata/plate_{n}.png", png + bytes([n]))
        for n, text in plates.items():
            if text is not None:
                z.writestr(f"Metadata/plate_{n}.json", text)
        z.writestr("3D/3dmodel.model", b"<model/>" * 100)
        z.writestr(f"Metadata/plate_{gcode_plate}.gcode", GCODE_BODY)
        if info is not None:
            z.writestr("Metadata/slice_info.config", info)
    return buf.getvalue()


def make_orca_3mf(objects, bbox_ids=None, info_items=None, label_ids=None, boxes=None):
    """Same members, order and plate_1.json keys as a real OrcaSlicer .gcode.3mf for a Bambu printer (made-up values).

    objects: [(identify_id, name)]; bbox_ids: plate_1.json ids (default identify_id + BBOX_SHIFT); info_items: the
    slice_info.config rows (default objects); label_ids: the G-code "; model label id:" list (default the identify_ids)."""
    bbox_ids = bbox_ids or [i + BBOX_SHIFT for i, _n in objects]
    boxes = boxes or [[x, x, x + 50.0, x + 40.0] for x in (5.0, 60.0, 120.0, 150.0)]
    plate = {"bbox_all": [0.0, 0.0, 200.0, 200.0], "bed_type": "textured_plate", "filament_colors": ["#000000"],
             "filament_ids": ["GFB01"], "first_extruder": 0, "first_layer_time": 100.0, "is_seq_print": False,
             "nozzle_diameter": 0.4, "version": 2,
             "bbox_objects": [{"area": 100.5, "bbox": box, "id": b, "layer_height": 0.2, "name": n}
                              for box, b, (_i, n) in zip(boxes, bbox_ids, objects)]}
    info_items = objects if info_items is None else info_items
    label_ids = [i for i, _n in info_items] if label_ids is None else label_ids
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", b"<Types/>")
        for name in ("plate_1.png", "plate_1_small.png", "plate_no_light_1.png", "top_1.png", "pick_1.png"):
            z.writestr(f"Metadata/{name}", PNG)
        z.writestr("Metadata/plate_1.json", json.dumps(plate))
        z.writestr("3D/3dmodel.model", b"<model/>" * 100)
        z.writestr("3D/Objects/part.stl_1.model", b"<object/>" * 100)
        z.writestr("Metadata/project_settings.config", b"{}")
        z.writestr("Metadata/plate_1.gcode.md5", b"0" * 32)
        z.writestr("Metadata/plate_1.gcode", gcode(label_ids))
        z.writestr("Metadata/model_settings.config", b"<config/>")
        z.writestr("Metadata/slice_info.config", slice_info(1, info_items))
        z.writestr("Metadata/filament_sequence.json", json.dumps({"plate_1": {"sequence": []}}))
    return buf.getvalue()


def body(reply):
    return json.loads(reply[-1]["text"])


class Objects(unittest.TestCase):
    def setUp(self):
        base.FilamentNewPrint.setUp(self)
        server.PRINTER_FILES.clear()
        server.OBJECTS_CACHE.clear()
        server.SKIPPED.clear()
        self.link.host, self.link.access_code, self.link.fingerprint_dir = "192.0.2.5", "12345678", self.tmp.name
        self.link.feed({"print": {"gcode_state": "RUNNING", "subtask_name": "job"}})

    def start_request(self, data, name="job.gcode.3mf", fid=9):
        server.library.save(fid, data)
        server.DB.execute("INSERT INTO uploads (file_id, name) VALUES (?, ?)", (fid, name))
        server.DB.execute("INSERT INTO print_requests (printer, url, created, status, file_id, file_name) "
                          "VALUES ('a1', '', 0, 'started', ?, ?)", (fid, name))

    def set_listing(self, *names):
        server.PRINTER_FILES["a1"] = {"files": [{"name": n, "path": f"cache/{n}", "when": 1.0, "result": None, "on_printer": True}
                                                 for n in names], "error": None, "at": 9e18, "gen": 0, "running": False}

    def fake_read_until(self, data):
        fed = bytearray()

        def read_until(host, code, path, enough, check_cert=None, **kw):
            self.read_path = path
            for i in range(0, len(data), 4096):
                block = data[i:i + 4096]
                fed.extend(block)
                if enough(block):
                    return bytes(fed), True
            return bytes(fed), False
        self.fed = fed
        return mock.patch.object(server.ftps, "read_until", side_effect=read_until)

    def objects(self):
        return body(server.tool_print_objects({"printer": "a1"}))

    def test_bambu_objects_library_first(self):
        self.start_request(make_3mf({1: objects_json((95, "Cube"), (96, "Gear"), (97, "Ring"))}))
        with mock.patch.object(server.ftps, "read_until") as read:
            out = self.objects()
        read.assert_not_called()
        self.assertEqual([o["id"] for o in out["objects"]], ["95", "96", "97"])
        self.assertEqual([o["n"] for o in out["objects"]], [1, 2, 3])
        self.assertEqual([o["label"] for o in out["objects"]], ["Cube", "Gear", "Ring"])
        self.assertEqual(out["objects"][0]["bbox"], [95, 95, 105.0, 105.0])  # the box of bbox id 195, sent as 95
        self.assertIsNone(out["objects"][0]["polygon"])
        self.assertTrue(out["image"])
        self.assertIsNone(out["note"])

    def test_bambu_objects_ftps_partial_plate_2(self):
        data = make_3mf({1: objects_json((1, "Wrong")), 2: objects_json((7, "Cube"), (8, "Gear"))}, gcode_plate=2)
        self.set_listing("job.gcode.3mf")
        with self.fake_read_until(data):
            out = self.objects()
        self.assertEqual([o["label"] for o in out["objects"]], ["Cube", "Gear"])
        self.assertEqual(self.read_path, "cache/job.gcode.3mf")
        self.assertEqual(base64.b64decode(out["image"]), PNG + b"\x02")

    # --- ids: the printer's (identify_id), never plate_N.json's own numbering ---

    def skip_cubes(self, **kw):
        """Mirror of the real A1 mini skip_cubes.gcode.3mf: bbox ids 154/155/156, identify_id/G-code labels 99/119/139."""
        return make_orca_3mf([(99, "model.stl"), (119, "model.stl"), (139, "model.stl")], bbox_ids=[154, 155, 156],
                             boxes=[[137.6, 102.0, 157.6, 122.0], [137.6, 58.0, 157.6, 78.0], [93.6, 80.0, 113.6, 100.0]], **kw)

    def test_print_objects_carries_the_map(self):
        """The app draws only what tool_print_objects sends: the A1 mini bed and one map rect per piece."""
        self.start_request(self.skip_cubes())
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {"STATE_DIRECTORY": state}):
            (Path(state) / "printers.json").write_text(json.dumps({"a1": {"name": "a1", "model": "N1"}}))
            out = self.objects()
        self.assertEqual(out["plate"], [0, 0, 180, 180])
        self.assertEqual([(o["map"]["rect"], o["where"]) for o in out["objects"]],
                         [([137.6, 58.0, 20.0, 20.0], "back right"), ([137.6, 102.0, 20.0, 20.0], "front right"),
                          ([93.6, 80.0, 20.0, 20.0], "middle left")])

    def test_ids_are_identify_ids_skip_cubes(self):
        self.start_request(self.skip_cubes())
        out = self.objects()
        self.assertEqual([(o["id"], o["n"], o["bbox"]) for o in out["objects"]],
                         [("99", 1, [137.6, 102.0, 157.6, 122.0]), ("119", 2, [137.6, 58.0, 157.6, 78.0]),
                          ("139", 3, [93.6, 80.0, 113.6, 100.0])])
        self.assertIsNone(out["note"])

    def test_ids_are_identify_ids_e3k_style(self):
        # A real print (e3k case, 3 parts): plate_1.json ids 72/73/74, G-code labels 8/12/16 (made-up names here).
        self.start_request(make_orca_3mf([(8, "case.stl"), (12, "lid.stl"), (16, "clip.stl")], bbox_ids=[72, 73, 74]))
        out = self.objects()
        self.assertEqual([(o["id"], o["label"]) for o in out["objects"]], [("8", "case.stl"), ("12", "lid.stl"), ("16", "clip.stl")])

    def test_ids_from_printer_copy(self):
        self.set_listing("job.gcode.3mf")
        with self.fake_read_until(self.skip_cubes()):
            out = self.objects()
        self.assertEqual([o["id"] for o in out["objects"]], ["99", "119", "139"])

    def mismatch(self, data):
        self.start_request(data)
        out = self.objects()
        self.assertEqual(out["objects"], [])
        self.assertEqual(out["note"], server.OBJECTS_MISMATCH)
        return out

    def test_mismatch_count(self):
        self.mismatch(make_orca_3mf([(8, "a.stl"), (12, "b.stl")], info_items=[(8, "a.stl"), (12, "b.stl"), (16, "c.stl")]))

    def test_mismatch_names(self):
        self.mismatch(make_orca_3mf([(8, "a.stl"), (12, "b.stl")], info_items=[(12, "b.stl"), (8, "a.stl")]))

    def test_mismatch_gcode_labels(self):
        self.mismatch(make_orca_3mf([(8, "a.stl"), (12, "b.stl")], label_ids=[8, 13]))

    def test_mismatch_bad_identify_id(self):
        self.mismatch(make_orca_3mf([(8, "a.stl"), (12, "b.stl")], info_items=[(8, "a.stl"), ("x", "b.stl")]))

    def test_mismatch_duplicate_identify_id(self):
        self.mismatch(make_orca_3mf([(8, "a.stl"), (12, "b.stl")], info_items=[(8, "a.stl"), (8, "b.stl")]))

    def test_mismatch_no_slice_info(self):
        self.mismatch(make_3mf({1: objects_json((95, "Cube"), (96, "Gear"))}, info=""))

    def test_mismatch_other_plate_in_slice_info(self):
        self.mismatch(make_3mf({1: objects_json((95, "Cube"), (96, "Gear"))}, info=slice_info(2, [(95, "Cube"), (96, "Gear")])))

    def test_bambu_objects_cached_per_job(self):
        self.start_request(make_3mf({1: objects_json((1, "Cube"))}))
        self.objects()
        with mock.patch.object(server.library, "read", side_effect=AssertionError("read twice")):
            self.assertEqual(len(self.objects()["objects"]), 1)

    def test_bambu_no_object_list(self):
        self.start_request(make_3mf({1: None}))
        out = self.objects()
        self.assertEqual(out["objects"], [])
        self.assertEqual(out["note"], "This file has no object list: turn on Label objects in the slicer, slice again and print that file")

    def test_bambu_objects_library_after_direct_start(self):
        # Started with prepare/confirm_print_start (agent or app): no print request, only the prints row.
        data = make_orca_3mf([(72, "case.stl"), (73, "lid.stl"), (74, "plate.stl")])
        server.library.save(128, data)
        server.DB.execute("INSERT INTO uploads (file_id, name) VALUES (128, 'job.gcode.3mf')")
        server.record_print("a1", "job.gcode.3mf", 128)
        with mock.patch.object(server.ftps, "read_until") as read:
            out = self.objects()
        read.assert_not_called()
        self.assertEqual([(o["id"], o["label"]) for o in out["objects"]], [("72", "case.stl"), ("73", "lid.stl"), ("74", "plate.stl")])
        self.assertIsNone(out["note"])

    def test_bambu_objects_ftps_real_layout(self):
        self.set_listing("job.gcode.3mf")
        with self.fake_read_until(make_orca_3mf([(72, "case.stl"), (73, "lid.stl")])):
            out = self.objects()
        self.assertEqual([(o["id"], o["label"]) for o in out["objects"]], [("72", "case.stl"), ("73", "lid.stl")])

    def test_bambu_printer_copy_unreadable(self):
        # Seen on a real A1: FTPS hands back the file's size in zero bytes.
        self.set_listing("job.gcode.3mf")
        with self.fake_read_until(bytes(300_000)):
            out = self.objects()
        self.assertEqual(out["objects"], [])
        self.assertEqual(out["note"], "a1 sent an unreadable copy of job, so its objects are unknown. "
                                      "Start it from Pygmy next time and the list comes from Pygmy's copy")
        self.assertNotIn(("a1", "job"), server.OBJECTS_CACHE)

    def test_bambu_single_object(self):
        self.start_request(make_orca_3mf([(72, "case.stl")]))
        out = self.objects()
        self.assertEqual(len(out["objects"]), 1)
        self.assertEqual(out["note"], "This plate has a single object: nothing to skip, use Stop to end the print")

    def test_bambu_file_not_found(self):
        self.set_listing()
        with mock.patch.object(server.ftps, "read_until", side_effect=server.ftps.NotFoundError("550")):
            self.set_listing("job.gcode.3mf")
            out = self.objects()
        self.assertEqual(out["objects"], [])
        self.assertEqual(out["note"], "Could not find job on a1 or in Pygmy's library, so its objects are unknown")

    def test_bambu_skipped_merges_sent_and_reported(self):
        self.start_request(make_3mf({1: objects_json((95, "Cube"), (96, "Gear"), (97, "Ring"))}))
        server.SKIPPED[("a1", "job")] = {"95"}
        self.link.feed({"print": {"s_obj": [97]}})
        out = self.objects()
        self.assertEqual([o["skipped"] for o in out["objects"]], [True, False, True])

    def test_not_printing(self):
        self.link.feed({"print": {"gcode_state": "IDLE"}})
        out = self.objects()
        self.assertEqual(out, {"objects": [], "plate": None, "image": None, "note": "Nothing is printing on a1"})

    def klipper(self, objects, status, thumb=PNG):
        link = mock.Mock(spec=server.MoonrakerLink)
        link.snapshot.return_value = {"state": "RUNNING", "subtask_name": "cube"}
        link.raw, link.lock = {"print_stats": {"filename": "cube.gcode"}}, mock.MagicMock()
        link.thumbnail.return_value = thumb
        link.print_objects.return_value = status
        return mock.patch.dict(server.LINKS, {"a1": link}), link

    def test_klipper_objects(self):
        status = {"objects": [{"name": "A_ID_0", "center": [50, 50], "polygon": [[40, 40], [60, 40], [60, 62], [40, 62]]},
                              {"name": "B_ID_1", "center": [100, 100]},
                              {"name": "C_ID_2", "center": [150, 50], "polygon": [[140, 40], [160, 60]]}],
                  "excluded_objects": ["B_ID_1"], "current_object": "A_ID_0"}
        patch, _link = self.klipper(None, status)
        with patch:
            out = self.objects()
        a, b, c = out["objects"]
        self.assertEqual((a["id"], a["label"], a["n"], a["skipped"], a["current"]), ("A_ID_0", "A_ID_0", 1, False, True))
        self.assertEqual(a["polygon"], [[40, 40], [60, 40], [60, 62], [40, 62]])
        self.assertEqual(a["bbox"], [40, 40, 60, 62])
        self.assertEqual((b["skipped"], b["current"], b["polygon"], b["bbox"]), (True, False, None, [95, 95, 105, 105]))
        self.assertEqual(c["bbox"], [140, 40, 160, 60])
        self.assertEqual(base64.b64decode(out["image"]), PNG)
        self.assertIsNone(out["note"])

    def test_klipper_no_exclude_object(self):
        patch, _link = self.klipper(None, None)
        with patch:
            out = self.objects()
        self.assertEqual(out["objects"], [])
        self.assertEqual(out["note"], "a1 has no [exclude_object] section in its Klipper config")

    def test_klipper_file_without_labels(self):
        patch, _link = self.klipper(None, {"objects": [], "excluded_objects": [], "current_object": None})
        with patch:
            out = self.objects()
        self.assertEqual(out["note"], "This file has no object labels: slice it with Label objects on")

    def test_klipper_unreachable_is_a_note(self):
        patch, link = self.klipper(None, None)
        link.print_objects.side_effect = OSError("down")
        with patch:
            out = self.objects()
        self.assertEqual(out["objects"], [])
        self.assertIn("Could not read the objects from a1", out["note"])


class SkipObjects(unittest.TestCase):
    """prepare/confirm skip_objects: validation, guards, Bambu and Klipper sends."""
    setUp, start_request, objects, klipper = Objects.setUp, Objects.start_request, Objects.objects, Objects.klipper
    key = base.FilamentNewPrint.key

    def three(self):
        self.start_request(make_3mf({1: objects_json((95, "Cube"), (96, "Gear"), (97, "Ring"))}))

    def prepare(self, **args):
        return body(server.tool_prepare_skip_objects({"printer": "a1", **args}))

    def confirm(self, token):
        return server.tool_confirm_skip_objects({"printer": "a1", "token": token, "idempotency_key": self.key()})

    def sent(self):
        return [p for p in self.link.published if p.get("print", {}).get("command") == "skip_objects"]

    def refused(self, **args):
        with self.assertRaises(server.ToolError) as ctx:
            self.prepare(**args)
        return str(ctx.exception)

    def test_refuse_unknown_and_skipped(self):
        self.three()
        self.assertEqual(self.refused(objects=["999"]), "a1 has no object 999 in this print")
        server.SKIPPED[("a1", "job")] = {"96"}
        self.assertEqual(self.refused(objects=["96"]), "Gear is already skipped")

    def test_refuse_all_remaining(self):
        self.three()
        server.SKIPPED[("a1", "job")] = {"95"}
        self.assertEqual(self.refused(objects=["96", "97"]), "It would stop the whole print: use Stop instead")
        self.assertEqual(self.refused(objects=["96", "97", "96"]), "It would stop the whole print: use Stop instead")

    def test_refuse_bad_shapes(self):
        self.three()
        for bad in (None, [], "95", [95], ["95", 96], [""]):
            self.assertEqual(self.refused(objects=bad), "Say which objects to skip")

    def test_confirm_rechecks(self):
        self.three()
        token = self.prepare(objects=["96", "97"])["confirm_token"]
        server.SKIPPED[("a1", "job")] = {"95"}
        with self.assertRaises(server.ToolError) as ctx:
            self.confirm(token)
        self.assertEqual(str(ctx.exception), "It would stop the whole print: use Stop instead")
        self.assertEqual(self.sent(), [])

    def test_confirm_refuses_when_recheck_cannot_read(self):
        self.three()
        token = self.prepare(objects=["95"])["confirm_token"]
        with mock.patch.object(options, "read_objects", return_value=([], None, "busy")):
            with self.assertRaises(server.ToolError) as ctx:
                self.confirm(token)
        self.assertEqual(str(ctx.exception), "Could not re-check the objects on a1, try again")
        self.assertEqual(self.sent(), [])

    def test_confirm_refuses_when_job_changed(self):
        self.three()
        token = self.prepare(objects=["95"])["confirm_token"]
        self.link.feed({"print": {"gcode_state": "RUNNING", "subtask_name": "other"}})
        with self.assertRaises(server.ToolError) as ctx:
            self.confirm(token)
        self.assertEqual(str(ctx.exception), "The print on a1 changed: open Skip objects again")
        self.assertEqual(self.sent(), [])

    def test_sent_ids_as_digit_strings_count_as_skipped(self):
        self.three()
        self.link.feed({"print": {"gcode_state": "RUNNING", "subtask_name": "job", "s_obj": ["95", 96]}})
        self.assertEqual([o["skipped"] for o in self.objects()["objects"]], [True, True, False])

    def test_unicode_digits_refused_on_unknown_list(self):
        self.assertEqual(self.refused(objects=["\u0665"]), "a1 has no object \u0665 in this print")

    def test_bambu_send(self):
        self.three()
        out = self.prepare(objects=["95", "96"])
        self.assertIn("2 di 3", out["summary"])
        self.confirm(out["confirm_token"])
        self.assertEqual(self.sent(), [{"print": {"command": "skip_objects", "obj_list": [95, 96], "sequence_id": "0"}}])
        shown = self.objects()["objects"]
        self.assertEqual([o["skipped"] for o in shown], [True, True, False])

    def test_bambu_unknown_list_allowed_but_noted(self):
        self.enterContext(mock.patch.object(server.ftps, "read_until", side_effect=server.ftps.FtpError("down")))  # fail fast
        self.enterContext(mock.patch.object(files, "FTPS_WAIT", 0.01))
        self.enterContext(mock.patch.object(server.ftps, "list_files", side_effect=server.ftps.FtpError("down")))
        out = self.prepare(objects=["5"])
        self.assertIn("Pygmy could not check these ids", out["summary"])
        self.assertEqual(self.refused(objects=["5; M112"]), "a1 has no object 5; M112 in this print")

    def test_bambu_send_identify_ids(self):
        self.start_request(Objects.skip_cubes(self))
        self.confirm(self.prepare(objects=["119"])["confirm_token"])
        self.assertEqual(self.sent()[0]["print"]["obj_list"], [119])
        self.assertEqual(self.refused(objects=["155"]), "a1 has no object 155 in this print")

    def test_mismatch_refuses_any_id(self):
        self.start_request(make_orca_3mf([(8, "a.stl"), (12, "b.stl")], label_ids=[8, 13]))
        for ids in (["8"], ["72"], ["108"]):
            self.assertEqual(self.refused(objects=ids), server.OBJECTS_MISMATCH)
        self.assertEqual(self.refused(obj_ids=[8]), server.OBJECTS_MISMATCH)
        self.assertEqual(self.sent(), [])

    def test_legacy_obj_ids(self):
        self.three()
        self.confirm(self.prepare(obj_ids=[95])["confirm_token"])
        self.assertEqual(self.sent()[0]["print"]["obj_list"], [95])
        self.assertEqual(self.refused(obj_ids=[96], objects=["97"]), "Give objects or obj_ids, not both")

    def klipper_status(self, *names, excluded=()):
        return {"objects": [{"name": n, "center": [10, 10]} for n in names], "excluded_objects": list(excluded), "current_object": None}

    def klipper_link(self, status):
        patch, link = self.klipper(None, status)
        link.snapshot.return_value = {"state": "RUNNING", "subtask_name": "cube", "connected": True}
        link.gcode.return_value = True
        return patch, link

    def test_klipper_send_exclude(self):
        patch, link = self.klipper_link(self.klipper_status("A", "B", "C"))
        with patch:
            out = self.prepare(objects=["A", "B"])
            self.confirm(out["confirm_token"])
        link.gcode.assert_called_once_with("EXCLUDE_OBJECT NAME=A\nEXCLUDE_OBJECT NAME=B")
        self.assertEqual(server.SKIPPED[("a1", "cube")], {"A", "B"})

    def test_klipper_unsafe_name(self):
        for name in ("A B", "A;M112", "A\nM112", "A\"b"):
            patch, link = self.klipper_link(self.klipper_status(name, "ok"))
            with patch:
                self.assertEqual(self.refused(objects=[name]), f"Can't send the name of {name} safely")

    def test_klipper_obj_ids_refused(self):
        patch, _link = self.klipper_link(self.klipper_status("A", "B"))
        with patch:
            self.assertEqual(self.refused(obj_ids=[1]), "This printer skips objects by name: use objects")

    def test_klipper_list_unknown_refused(self):
        patch, _link = self.klipper_link(None)
        with patch:
            self.assertEqual(self.refused(objects=["A"]), "a1 has no [exclude_object] section in its Klipper config")

    def test_klipper_thumbnail_failure_keeps_list(self):
        patch, link = self.klipper(None, self.klipper_status("A", "B"))
        link.thumbnail.side_effect = RuntimeError("boom")
        with patch:
            out = self.objects()
        self.assertEqual(len(out["objects"]), 2)
        self.assertIsNone(out["image"])
        self.assertIsNone(out["note"])

    def test_reprint_forgets_skipped(self):
        self.three()
        server.SKIPPED[("a1", "job")] = {"95", "96"}
        server.track_plate("a1", "RUNNING", "job")
        server.track_plate("a1", "FINISH", "job")
        self.assertEqual(server.SKIPPED, {})
        self.assertEqual(server.OBJECTS_CACHE, {})
        server.track_plate("a1", "RUNNING", "job")
        server.SKIPPED[("a1", "job")] = {"95"}
        server.track_plate("a1", "PAUSE", "job")  # pause is the same run
        self.assertEqual(server.SKIPPED, {("a1", "job"): {"95"}})

    def test_stale_skipped_never_allows_all_remaining(self):
        self.three()
        server.SKIPPED[("a1", "job")] = {"95", "96"}
        self.link.feed({"print": {"gcode_state": "FINISH"}})
        self.objects()  # no print running: the old run's ids are dropped
        self.link.feed({"print": {"gcode_state": "RUNNING"}})
        self.assertEqual(self.refused(objects=["95", "96", "97"]), "It would stop the whole print: use Stop instead")
        self.assertEqual(len(self.prepare(objects=["95", "96"])["confirm_token"]) > 0, True)


class MoonrakerObjects(unittest.TestCase):
    def link(self, answers):
        link = server.MoonrakerLink("k1", "192.0.2.9", "k")
        link._request = mock.Mock(side_effect=lambda method, path, **q: answers[path])
        return link

    def test_none_without_exclude_object(self):
        link = self.link({"/printer/objects/list": {"result": {"objects": ["extruder"]}}})
        self.assertIsNone(link.print_objects())

    def test_query(self):
        link = self.link({"/printer/objects/list": {"result": {"objects": ["extruder", "exclude_object"]}},
                          "/printer/objects/query?exclude_object": {"result": {"status": {"exclude_object": {
                              "objects": [{"name": "A", "center": [1, 2]}], "excluded_objects": ["A"], "current_object": None}}}}})
        self.assertEqual(link.print_objects(), {"objects": [{"name": "A", "center": [1, 2]}], "excluded_objects": ["A"],
                                                "current_object": None})


# Fixture from a real A1 mini plate (3 copies of one cube, numbers only): bbox_objects of plate_1.json in bed mm,
# origin front-left, Y toward the back; proven against the G-code M624 blocks and top_1.png (see server.plate_place).
CUBES = [[137.6, 102.0, 157.6, 122.0], [137.6, 58.0, 157.6, 78.0], [93.6, 80.0, 113.6, 100.0]]
A1_MINI = [0, 0, 180, 180]


class PlateMap(unittest.TestCase):
    def objs(self, boxes, polygons=None):
        return [{"id": str(i), "label": "model.stl", "n": i + 1, "bbox": b, "polygon": (polygons or {}).get(i),
                 "skipped": False, "current": False} for i, b in enumerate(boxes)]

    def test_real_plate_words(self):
        out, plate = server.plate_map(self.objs(CUBES), A1_MINI)
        self.assertEqual(plate, [0, 0, 180, 180])
        self.assertEqual([o["where"] for o in out], ["back right", "front right", "middle left"])

    def test_front_is_at_the_bottom(self):
        out, _ = server.plate_map(self.objs(CUBES), A1_MINI)
        back, front, left = (o["map"]["rect"] for o in out)
        self.assertEqual(back, [137.6, 58.0, 20.0, 20.0])  # back right: high on the map (small SVG y), right side
        self.assertEqual(front, [137.6, 102.0, 20.0, 20.0])  # front right: low on the map
        self.assertLess(back[1], front[1])
        self.assertLess(left[0], back[0])  # x is not mirrored
        self.assertEqual(left, [93.6, 80.0, 20.0, 20.0])

    def test_corners(self):
        bed = [0, 0, 256, 256]
        rect, _ = server.plate_place([0, 0, 10, 10], bed, bed)  # front-left corner of the bed
        self.assertEqual(rect, [0, 246, 10, 10])  # bottom-left of the map
        rect, words = server.plate_place([246, 246, 256, 256], bed, [5, 5, 251, 251])
        self.assertEqual((rect, words), ([246, 0, 10, 10], "back right"))  # top-right of the map
        self.assertEqual(server.plate_place([0, 246, 10, 256], bed, [5, 5, 251, 251])[1], "back left")
        self.assertEqual(server.plate_place([0, 0, 10, 10], bed, [5, 5, 251, 251])[1], "front left")

    def test_words_one_axis_and_centre(self):
        row = [[0, 50, 10, 60], [100, 50, 110, 60]]  # side by side: depth says nothing
        out, _ = server.plate_map(self.objs(row), [0, 0, 200, 200])
        self.assertEqual([o["where"] for o in out], ["left", "right"])
        out, _ = server.plate_map(self.objs([[0, 0, 10, 10], [45, 45, 55, 55], [90, 90, 100, 100]]), [0, 0, 100, 100])
        self.assertEqual(out[1]["where"], "centre")

    def test_bed_offset_and_unknown_bed(self):
        rect, _ = server.plate_place([30, 20, 40, 30], [-5, 10, 245, 260], [0, 0, 1, 1])
        self.assertEqual(rect, [35, 230, 10, 10])
        out, plate = server.plate_map(self.objs(CUBES), None)  # unknown bed: objects' extent + 10 mm, same orientation
        self.assertEqual(plate, [0, 0, 84.0, 84.0])
        self.assertLess(out[0]["map"]["rect"][1], out[1]["map"]["rect"][1])

    def test_klipper_polygon_same_orientation(self):
        out, _ = server.plate_map(self.objs([[40, 40, 60, 62]], {0: [[40, 40], [60, 40], [60, 62], [40, 62]]}), [0, 0, 300, 300])
        self.assertEqual(out[0]["map"]["points"], [[40, 260], [60, 260], [60, 238], [40, 238]])

    def test_no_bbox(self):
        objs = [{"id": "1", "label": "a", "n": 1, "bbox": None, "polygon": None}]
        out, plate = server.plate_map(objs, A1_MINI)
        self.assertEqual((out, plate), (objs, None))

    def test_bed_from_model(self):
        self.assertEqual(server.onboard.bed_of("N1"), [0, 0, 180, 180])
        self.assertEqual(server.onboard.bed_of("N2S"), [0, 0, 256, 256])
        self.assertIsNone(server.onboard.bed_of("nope"))
        link = mock.Mock(spec=server.MoonrakerLink)
        snap = {"axes": {"min": [-2, -3, 0], "max": [350, 350, 345]}}
        self.assertEqual(server.bed_of_printer("k", link, snap), [0, 0, 350, 350])
        self.assertIsNone(server.bed_of_printer("k", link, {"axes": None}))
        bambu = mock.Mock(serial="0300AB1C2345678")
        with mock.patch.object(server.onboard, "load_store", side_effect=KeyError):
            self.assertEqual(server.bed_of_printer("m", bambu, {}), [0, 0, 180, 180])


if __name__ == "__main__":
    unittest.main()
