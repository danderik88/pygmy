"""Print now model library: uploads are kept, four app-only tools, Models screen."""
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from testkit import installed, make_app, server  # noqa: E402
from test_filament_newprint import body  # noqa: E402
from test_pygmy_direct import FakeLink  # noqa: E402

PAGE = (ROOT / "src" / "pygmy" / "app.html").read_text()
TOKEN = "t" * 40


class ModelLibrary(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tmp = Path(self.tmp.name)
        (tmp / "a1.json").write_text(json.dumps({"model": "A1"}))
        self.enterContext(installed(make_app(db=None, cfg={"printers": {"a1": 1}, "tokens": {}, "control": True,
                                                           "profiles": str(tmp), "public_url": "http://pygmy"})))
        server.open_db(str(tmp / "state.db"))
        self.addCleanup(server.DB.close)
        server.library.setup(str(tmp / "files"))
        server.LINKS["a1"] = FakeLink(state="IDLE")

    def rows(self):
        return server.DB.execute("SELECT id, name, size, added, data FROM model_library ORDER BY id").fetchall()

    def test_upload_saves_model_and_skips_same_name_and_bytes(self):
        server.upload_model("a1", "cube.stl", b"solid x", draft=True)
        server.upload_model("a1", "cube.stl", b"solid x", engine="orca")
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][1], rows[0][2], rows[0][4]), ("cube.stl", 7, b"solid x"))
        server.upload_model("a1", "cube.stl", b"solid y", draft=True)
        server.upload_model("a1", "other.stl", b"solid x", draft=True)
        self.assertEqual(len(self.rows()), 3)
        self.assertGreater(rows[0][3], 0)

    def test_put_model_draft_is_saved(self):
        server.CFG.update(tokens={"iphone": TOKEN})
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}/model/a1/cube.stl?draft=1"
        req = urllib.request.Request(url, data=b"solid x", method="PUT")
        req.add_header("Authorization", "Bearer " + TOKEN)
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual([r[1] for r in self.rows()], ["cube.stl"])

    def test_list_returns_metadata_newest_first(self):
        server.upload_model("a1", "one.stl", b"solid x", draft=True)
        server.upload_model("a1", "two.stl", b"solid y", draft=True)
        out = body(server.tool_model_list({"printer": "a1"}))
        self.assertEqual([m["name"] for m in out["models"]], ["two.stl", "one.stl"])
        self.assertEqual(out["models"][0]["size"], 7)
        self.assertNotIn("data", out["models"][0])

    def test_use_makes_the_same_draft_as_an_upload(self):
        server.upload_model("a1", "Box v2.STL", b"solid x", draft=True)
        mid = self.rows()[0][0]
        out = body(server.tool_model_use({"printer": "a1", "id": mid}))
        want = server.upload_model("a1", "Box v2.STL", b"solid x", draft=True)
        self.assertEqual(set(out), {"id", "facts"})
        self.assertEqual(out["facts"], want["facts"])
        row = server.DB.execute("SELECT status, source, file_name, file_size, printer FROM print_requests WHERE id=?",
                                (out["id"],)).fetchone()
        self.assertEqual(row, ("draft", "upload", "Box v2.STL", 7, "a1"))
        self.assertEqual(server.DB.execute("SELECT data FROM models WHERE request_id=?", (out["id"],)).fetchone()[0],
                         b"solid x")
        self.assertEqual(len(self.rows()), 1)  # using it does not save a second copy

    def test_use_refuses_unknown_model_and_printer(self):
        with self.assertRaises(server.ToolError):
            server.tool_model_use({"printer": "a1", "id": 99})
        server.upload_model("a1", "a.stl", b"x", draft=True)
        with self.assertRaises(server.ToolError):
            server.tool_model_use({"printer": "zz", "id": 1})
        with self.assertRaises(server.ToolError):
            server.tool_model_use({"printer": "a1", "id": "1"})

    def test_rename_and_delete(self):
        server.upload_model("a1", "old.stl", b"solid x", draft=True)
        mid = self.rows()[0][0]
        out = body(server.tool_model_rename({"printer": "a1", "id": mid, "name": "new name"}))
        self.assertEqual(out["name"], "new name.stl")
        self.assertEqual(self.rows()[0][1], "new name.stl")
        out = body(server.tool_model_rename({"printer": "a1", "id": mid, "name": "better.3mf"}))
        self.assertEqual(out["name"], "better.3mf")
        for bad in ("", "a/b.stl", "../x.stl", "a\\b.stl", "x" * 200 + ".stl"):
            with self.assertRaises(server.ToolError):
                server.tool_model_rename({"printer": "a1", "id": mid, "name": bad})
        self.assertEqual(self.rows()[0][1], "better.3mf")
        with self.assertRaises(server.ToolError):
            server.tool_model_rename({"printer": "a1", "id": 99, "name": "x.stl"})
        body(server.tool_model_delete({"printer": "a1", "id": mid}))
        self.assertEqual(self.rows(), [])
        with self.assertRaises(server.ToolError):
            server.tool_model_delete({"printer": "a1", "id": mid})

    def test_model_tools_are_app_only(self):
        for name in ("model_list", "model_use", "model_rename", "model_delete"):
            self.assertTrue(server.APP_TOOLS[name][3])
            self.assertNotIn(name, server.TOOLS)


class ModelLibraryApp(unittest.TestCase):
    def test_models_button_and_screen(self):
        self.assertIn('<button class="btn" id="filesbtn">Models</button>', PAGE)
        self.assertIn("No models yet.", PAGE)
        for needle in ('rpc("model_list"', 'rpc("model_use"', 'rpc("model_rename"', 'rpc("model_delete"'):
            self.assertIn(needle, PAGE)
        self.assertNotIn("function loadFiles(", PAGE)
        self.assertNotIn("showFiles", PAGE)
        self.assertNotIn("No sliced files yet.", PAGE)

    def test_print_from_models_reuses_the_upload_path(self):
        self.assertIn("pnModelStart(", PAGE)
        self.assertEqual(PAGE.count("pnModelStart("), 3)  # definition, file upload, stored model


if __name__ == "__main__":
    unittest.main()
