"""Issue #8: Bambu's catalogue has per-model codes (first three characters of the serial); the general one misses them."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "pygmy"))
from printer_link import decode_faults  # noqa: E402

H2D_PAUSE = {"print_error": 0x0300801E, "hms": [{"attr": 0x03000900, "code": 0x00020001}]}


class PerModel(unittest.TestCase):
    def test_h2d_codes_from_its_own_catalogue(self):
        texts = [f["description"] for f in decode_faults(H2D_PAUSE, "094")]
        self.assertTrue(any(t.startswith("The extrusion motor is overloaded. The extruder may be clogged") for t in texts), texts)
        self.assertFalse(any("Unknown printer" in t for t in texts), texts)

    def test_no_model_falls_back_to_general(self):
        texts = [f["description"] for f in decode_faults(H2D_PAUSE)]
        self.assertTrue(texts and all("HMS 0300-0900-0002-0001" in t or "0x0300801E" in t for t in texts), texts)


if __name__ == "__main__":
    unittest.main()
