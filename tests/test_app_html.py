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
        self.assertIn("Link · Printables", PAGE)
        self.assertIn("function pnFetch(", PAGE)
        self.assertRegex(PAGE, r'\$\("pnurl"\)\.addEventListener\("keydown",[^\n]*\n?[^\n]*pnFetch')
        self.assertIn("This link isn't supported: paste a Printables link, or download the file and use Upload file.", PAGE)

    def test_orca_cad_survives_a_fetch_and_fetch_is_single_flight(self):
        self.assertIn('($("pnurl").value.trim() || PN.url)', PAGE)
        self.assertIn("pnLink($(\"pnurl\").value) || PN.url", PAGE)
        self.assertIn("if (pnFetching) return;", PAGE)
        for fn in ("function pnNewModel()", "function pnReset()"):
            body = PAGE[PAGE.index(fn):][:600]
            self.assertIn('$("pnlinknote").hidden = true', body)


if __name__ == "__main__":
    unittest.main()
