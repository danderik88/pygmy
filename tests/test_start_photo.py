import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).parent))
from pygmy import server  # noqa: E402
import test_pygmy_print_start as base  # noqa: E402


class StartPhoto(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        (tmp / "a1.json").write_text(json.dumps(base.PROFILE))
        server.CFG.update(printers={"a1": 1}, tokens={"imac": base.AUTH}, control=True,
                          profiles=str(tmp), public_url="http://pygmy.test:8765")
        server.open_db(str(tmp / "state.db"))
        server.library.setup(str(tmp / "files"))
        server.PHOTOS.clear()
        self.state = {
            "connected": True, "state": "FAILED", "hms_errors": [], "ams": [],
            "vt_tray": [{"id": 254, "tray_type": "PLA"}], "nozzles": [{"nozzle_diameter": "0.4"}],
        }
        self.link = mock.Mock(host="h", access_code="c", fingerprint_dir=self.tmp.name)
        self.link.snapshot.side_effect = lambda: json.loads(json.dumps(self.state))
        link_patch = mock.patch.object(server, "link_of", return_value=self.link)
        link_patch.start()
        self.addCleanup(link_patch.stop)
        server.FEEDS["a1"] = base.FakeFeed()
        self.addCleanup(server.FEEDS.clear)

    def tearDown(self):
        server.DB.close()
        self.tmp.cleanup()

    def test_switch_controls_the_start_photo(self):
        file_id = server.upload_file("cubo.gcode.3mf", base.make_3mf())["file_id"]
        self.assertIs(server.start_photo_on("a1"), True)
        content = server.tool_prepare_print_start({"printer": "a1", "file_id": file_id})
        self.assertIn("photo_url", base.payload(content))
        self.assertTrue(any(c["type"] == "image" for c in content))

        got = server.tool_set_print_option({"printer": "a1", "option": "pygmy_start_photo", "enabled": False})
        self.assertEqual(base.payload(got)["outcome"], "saved")
        self.assertIs(server.start_photo_on("a1"), False)
        content = server.tool_prepare_print_start({"printer": "a1", "file_id": file_id})
        self.assertNotIn("photo_url", base.payload(content))
        self.assertFalse(any(c["type"] == "image" for c in content))

        server.tool_set_print_option({"printer": "a1", "option": "pygmy_start_photo", "enabled": True})
        content = server.tool_prepare_print_start({"printer": "a1", "file_id": file_id})
        self.assertIn("photo_url", base.payload(content))
        self.assertTrue(any(c["type"] == "image" for c in content))


if __name__ == "__main__":
    unittest.main()
