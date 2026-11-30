import unittest
from pathlib import Path

from pygmy import server


class BedZTest(unittest.TestCase):
    def test_p1_bed_moves_in_z_a1_does_not(self):
        self.assertTrue(server.ENVELOPES["P1"].get("bed_z"))
        self.assertFalse(server.ENVELOPES["A1"].get("bed_z"))

    def test_app_names_the_bed_buttons(self):
        html = (Path(server.__file__).parent / "app.html").read_text()
        self.assertIn('"Bed ↓"', html)
        self.assertIn("Raise the bed to Z", html)


class H2DEnvelopeTest(unittest.TestCase):
    def test_h2d_envelope_from_the_profile(self):
        env = server.ENVELOPES[server.MODEL_ENVELOPE["O1D"]]
        self.assertEqual((env["x"], env["y"], env["z"]), ((25, 325), (0, 320), (0, 320)))  # both nozzles reach it
        self.assertTrue(env["bed_z"])
        self.assertIsNone(env["safe"])  # every Z descent asks
        first = (env["first"]["x"], env["first"]["y"])
        self.assertFalse(server.crosses(first, first, env["keep_out"]))

    def test_h2d_expert_stays_locked(self):
        self.assertNotIn("O1D", server.onboard.TESTED_MODELS)
