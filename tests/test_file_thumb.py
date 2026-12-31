"""printer_file_thumb: plate picture of a file in the Files popup, cached on disk by mtime. Run: python3 -m unittest tests.test_file_thumb"""
import base64
import io
import re
import json
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from pygmy import server  # noqa: E402
ftps = server.ftps
import test_filament_newprint as base  # noqa: E402
from tools import files  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\nfake-plate"


def with_png(png=PNG):
    src = zipfile.ZipFile(io.BytesIO(base.make_3mf()))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n in src.namelist():
            z.writestr(n, src.read(n))
        if png is not None:
            z.writestr("Metadata/plate_1.png", png)
    return buf.getvalue()


def body(reply):
    return json.loads(reply[-1]["text"])


class FileThumb(unittest.TestCase):
    def setUp(self):
        base.FilamentNewPrint.setUp(self)
        server.PRINTER_FILES.clear()
        self.link.host, self.link.access_code, self.link.fingerprint_dir = "192.0.2.5", "12345678", self.tmp.name
        self.mtime = 1000.0
        self.set_listing()
        patcher = mock.patch.object(server.ftps, "read_until", return_value=(with_png(), False))
        self.download = patcher.start()
        self.addCleanup(patcher.stop)

    def set_listing(self):
        server.PRINTER_FILES["a1"] = {"files": [{"name": "cube.gcode.3mf", "path": "cache/cube.gcode.3mf", "when": self.mtime,
                                                  "result": None, "on_printer": True}],
                                      "error": None, "at": 9e18, "gen": 0, "running": False}

    def thumb(self, **args):
        return body(server.tool_printer_file_thumb({"printer": "a1", "path": "cache/cube.gcode.3mf", **args}))

    def test_thumb_bambu_from_ftps(self):
        out = self.thumb()
        self.assertEqual(base64.b64decode(out["png"]), PNG)
        self.assertIsNone(out["note"])
        self.assertEqual(self.download.call_args[0][2], "cache/cube.gcode.3mf")

    def test_thumb_klipper(self):
        link = mock.Mock(spec=server.MoonrakerLink)
        link.thumbnail.return_value = PNG
        with mock.patch.dict(server.LINKS, {"a1": link}):
            out = self.thumb(path="dir/a.gcode")
        self.assertEqual(base64.b64decode(out["png"]), PNG)
        link.thumbnail.assert_called_once_with("dir/a.gcode")
        self.download.assert_not_called()

    def test_thumb_library_copy(self):
        server.library.save(7, with_png(b"\x89PNG\r\n\x1a\nlib"))
        out = body(server.tool_printer_file_thumb({"printer": "a1", "file_id": 7}))
        self.assertEqual(base64.b64decode(out["png"]), b"\x89PNG\r\n\x1a\nlib")
        self.download.assert_not_called()

    def test_thumb_cached_by_mtime(self):
        self.thumb()
        self.thumb()
        self.assertEqual(self.download.call_count, 1)
        self.mtime = 2000.0  # the file changed on the printer
        self.set_listing()
        self.thumb()
        self.assertEqual(self.download.call_count, 2)

    def test_thumb_missing_and_offline(self):
        self.download.return_value = (with_png(None), False)
        out = self.thumb()
        self.assertIsNone(out["png"])
        self.assertIn("no picture", out["note"])
        self.download.side_effect = ftps.FtpError("timed out")
        out = self.thumb(path="cache/other.gcode.3mf")
        self.assertIsNone(out["png"])
        self.assertIn("timed out", out["note"])
        self.download.side_effect = ftps.NotFoundError("550")
        out = self.thumb(path="cache/gone.gcode.3mf")
        self.assertIsNone(out["png"])
        self.assertIn("no longer", out["note"])
        link = mock.Mock(spec=server.MoonrakerLink)
        link.thumbnail.return_value = None
        with mock.patch.dict(server.LINKS, {"a1": link}):
            self.assertIsNone(self.thumb(path="x.gcode")["png"])

    def _real_ftp(self, name, blob, **attrs):
        """The real streamed read against a fake printer holding `blob` at cache/<name>."""
        import functools
        import test_ftps
        made = []

        def factory(**kw):
            made.append(test_ftps._set(test_ftps.FakeFTP(**kw), {"/cache": {name: (blob, "20261110120000")}}, **attrs))
            return made[-1]

        self.download.side_effect = functools.partial(self.real_read, ftp_class=factory)
        server.PRINTER_FILES["a1"]["files"][0]["path"] = f"cache/{name}"
        return made

    real_read = staticmethod(server.ftps.read_until)

    def bambu_3mf(self, pngs=((1, PNG),), json_plate=1, model=b"", gcode_plate=1):
        """Laid out like Bambu Studio: pictures, plate_N.json, the 3D model, the G-code (big, incompressible)."""
        import os
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            for n, png in pngs:
                z.writestr(f"Metadata/plate_{n}.png", png, zipfile.ZIP_STORED)
                z.writestr(f"Metadata/plate_{n}_small.png", png[:10], zipfile.ZIP_STORED)
            for j in (json_plate if isinstance(json_plate, tuple) else (json_plate,) if json_plate else ()):
                z.writestr(f"Metadata/plate_{j}.json", "{}")
            z.writestr("3D/3dmodel.model", model or os.urandom(1_000_000))
            z.writestr(f"Metadata/plate_{gcode_plate}.gcode", os.urandom(2_000_000))
            z.writestr("Metadata/slice_info.config", "<config/>")
        return buf.getvalue()

    def test_thumb_reads_only_the_png(self):
        for name in ("cube.gcode.3mf", "Cubo è #2 copia.gcode.3mf"):
            with self.subTest(name=name):
                blob = self.bambu_3mf()
                made = self._real_ftp(name, blob)
                with mock.patch("sys.stderr") as err:
                    out = self.thumb(path=f"cache/{name}")
                self.assertEqual(base64.b64decode(out["png"]), PNG)
                sent = sum(f.sent for f in made)
                self.assertLess(sent, 100_000, f"{sent} of {len(blob)} bytes")
                self.assertTrue(made[0].hung_up)
                logged = "".join(c.args[0] for c in err.write.call_args_list)
                self.assertRegex(logged, rf"thumb a1 {re.escape(name)}: range \d+ B in \d+\.\d s")
                print(f"\n  thumb read {sent} of {len(blob)} bytes", file=sys.stderr)

    def test_thumb_picks_the_sliced_plate_from_its_gcode(self):
        pngs = [(n, PNG + bytes([n])) for n in (1, 2, 3, 4)]
        made = self._real_ftp("multi.gcode.3mf", self.bambu_3mf(pngs, json_plate=3, gcode_plate=3))
        out = self.thumb(path="cache/multi.gcode.3mf")
        self.assertEqual(base64.b64decode(out["png"]), PNG + b"\x03")
        self.assertLess(sum(f.sent for f in made), 1_300_000)  # past the model, not into the G-code

    def test_thumb_ignores_the_json_of_other_plates(self):
        # Real Bambu files: plate_1.json is always there, the sliced plate is the one with the G-code.
        pngs = [(n, PNG + bytes([n])) for n in (1, 2, 3, 4)]
        made = self._real_ftp("legs.gcode.3mf", self.bambu_3mf(pngs, json_plate=(1, 3, 4), gcode_plate=3))
        out = self.thumb(path="cache/legs.gcode.3mf")
        self.assertEqual(base64.b64decode(out["png"]), PNG + b"\x03")
        self.assertLess(sum(f.sent for f in made), 1_300_000)  # past the model, not into the G-code

    def test_thumb_cache_key_is_versioned(self):
        self.thumb()
        names = [f.name for f in server.thumbs_dir().glob("*.b64")]
        import hashlib
        old = hashlib.sha1("a1\0cache/cube.gcode.3mf\0" .encode() + str(self.mtime).encode()).hexdigest() + ".b64"
        self.assertEqual(len(names), 1)
        self.assertNotEqual(names[0], old)  # pictures cached before the plate fix are not reused

    def test_job_thumb_is_the_sliced_plate(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for n in (1, 2, 3):
                z.writestr(f"Metadata/plate_{n}.png", PNG + bytes([n]))
            z.writestr("Metadata/plate_2.gcode", "G28")
        server.library.save(9, buf.getvalue())
        server.DB.execute("INSERT INTO uploads (file_id, name) VALUES (9, 'job.gcode.3mf')")
        server.DB.execute("INSERT INTO print_requests (printer, url, created, status, file_id, file_name) "
                          "VALUES ('a1', '', 0, 'started', 9, 'job.gcode.3mf')")
        self.assertEqual(base64.b64decode(server.bambu_preview("a1", "job.gcode.3mf")), PNG + b"\x02")

    def test_thumb_without_json_stops_at_the_model_or_gcode(self):
        made = self._real_ftp("one.gcode.3mf", self.bambu_3mf(json_plate=None))
        self.assertEqual(base64.b64decode(self.thumb(path="cache/one.gcode.3mf")["png"]), PNG)
        self.assertLess(sum(f.sent for f in made), 100_000)  # a single picture: no need to wait for the model
        pngs = [(1, PNG + b"1"), (2, PNG + b"2")]
        made = self._real_ftp("two.gcode.3mf", self.bambu_3mf(pngs, json_plate=None, gcode_plate=2))
        self.assertEqual(base64.b64decode(self.thumb(path="cache/two.gcode.3mf")["png"]), PNG + b"2")
        self.assertLess(sum(f.sent for f in made), 1_300_000)  # past the 1 MB model, not into the G-code

    def test_thumb_reads_whole_file_when_no_picture_and_says_why(self):
        blob = self.bambu_3mf(pngs=())
        made = self._real_ftp("bare.gcode.3mf", blob)
        with mock.patch.object(server.preview, "plate_images", return_value={1: PNG}) as drawn, mock.patch("sys.stderr") as err:
            out = self.thumb(path="cache/bare.gcode.3mf")
        self.assertEqual(base64.b64decode(out["png"]), PNG)
        drawn.assert_called_once()
        self.assertEqual(sum(f.sent for f in made), len(blob))
        logged = "".join(c.args[0] for c in err.write.call_args_list)
        self.assertIn("thumb a1 bare.gcode.3mf: full (no plate picture before the G-code)", logged)

    def test_thumb_silent_printer_after_hang_up(self):
        made = self._real_ftp("cube.gcode.3mf", self.bambu_3mf(), after_stop="silent")
        self.assertEqual(base64.b64decode(self.thumb()["png"]), PNG)
        self.assertTrue(made[0].closed)
        self.assertFalse(made[0].quit_sent)  # no QUIT on a line that never answered

    def test_thumb_picks_the_sliced_plate(self):
        self.assertEqual(files._thumb_pick(["Metadata/plate_1.png", "Metadata/plate_3.png", "Metadata/plate_3.gcode"]),
                         "Metadata/plate_3.png")
        self.assertEqual(files._thumb_pick(["Metadata/plate_2.png", "Metadata/plate_5.gcode"]), "Metadata/plate_2.png")
        self.assertIsNone(files._thumb_pick(["Metadata/plate_1.gcode", "3D/3dmodel.model"]))

    def test_cache_capped_oldest_first(self):
        folder = server.thumbs_dir()
        folder.mkdir(parents=True, exist_ok=True)
        for i in range(3):
            f = folder / f"old{i}.b64"
            f.write_text("x" * 10)
            import os
            os.utime(f, (100 + i, 100 + i))
        with mock.patch.object(files, "THUMB_CAP", 25):
            server.prune_thumbs()
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["old1.b64", "old2.b64"])


if __name__ == "__main__":
    unittest.main()
