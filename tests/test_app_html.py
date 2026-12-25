"""Task 5: the Print now tab is four numbered steps, a queue card and a Files screen."""
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()


class AppHtml(unittest.TestCase):
    def test_print_now_steps_present(self):
        for id_ in ("step1", "step2", "step3", "step4", "queue", "filesview"):
            self.assertIn(f'id="{id_}"', PAGE)
        self.assertNotIn("Thingiverse", PAGE)
        # Naming the product that made a file or preset is fine (the user 2026-11-29); Bambu as Pygmy's branding is not.
        self.assertNotIn("Bambu", PAGE.replace("Bambu Studio", ""))

    def test_link_fetches_by_itself(self):
        self.assertNotIn("maker" + "world", PAGE.lower())
        self.assertNotIn('id="mwsend"', PAGE)


if __name__ == "__main__":
    unittest.main()
