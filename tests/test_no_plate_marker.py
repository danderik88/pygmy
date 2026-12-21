"""A1 mini, A1, P1P, P1S: no build plate marker detection in the xcam snapshot."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src", "pygmy"))

import printer_link  # noqa: E402

RAW = {"xcam": {"buildplate_marker_detector": True, "spaghetti_detector": True}}


class NoPlateMarker(unittest.TestCase):
    def test_marker_dropped_without_marker_models(self):
        for model in ("N1", "N2S", "C11", "C12"):
            snap = printer_link.to_snapshot(RAW, model=model)
            self.assertNotIn("buildplate_marker_detector", snap["xcam"])
            self.assertTrue(snap["xcam"]["spaghetti_detector"])
            self.assertIsNone(snap["plate_detection"])

    def test_marker_kept_for_x1_and_h2d(self):
        for model in ("BL-P001", "O1D"):
            xcam = printer_link.to_snapshot(RAW, model=model)["xcam"]
            self.assertTrue(xcam["buildplate_marker_detector"])
            self.assertTrue(xcam["spaghetti_detector"])


if __name__ == "__main__":
    unittest.main()
