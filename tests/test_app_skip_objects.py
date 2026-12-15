"""Skip objects sheet in the app: wired tools, strings, flipped Y map, safe label insertion."""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()
# Real print_objects answer of the A1 mini skip_cubes print (3 cubes), taken from the server's own code path.
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "skip_cubes_print_objects.json"

# A tiny DOM for node, true to the one thing that hid the map: only HTML elements have a .hidden property;
# on an SVG element `el.hidden = false` is a plain JS field and the hidden attribute (display: none) stays.
SHIM = r"""
class El {
  constructor(tag, svg) { this.tagName = tag; this.svg = svg; this.attrs = {}; this.children = []; this.dataset = {};
    this.style = {}; this.text = ""; const cl = new Set(); this.classList = { add: c => cl.add(c), has: c => cl.has(c) };
    if (!svg) Object.defineProperty(this, "hidden", { get() { return "hidden" in this.attrs; },
      set(v) { v ? this.attrs.hidden = "" : delete this.attrs.hidden; } }); }
  setAttribute(k, v) { this.attrs[k] = String(v); } getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  hasAttribute(k) { return k in this.attrs; }
  toggleAttribute(k, on) { on ? this.attrs[k] = "" : delete this.attrs[k]; return on; }
  append(...c) { this.children.push(...c); }
  set textContent(v) { this.children = []; this.text = String(v); } get textContent() { return this.text; }
}
const els = { skipmap: new El("svg", true) };
els.skipmap.attrs.hidden = "";
for (const id of ["skiplist", "skipgo", "skipnote"]) els[id] = new El(id === "skiplist" ? "div" : "button", false);
const $ = id => els[id];
const document = { createElementNS: (ns, t) => new El(t, true), createElement: t => new El(t, false) };
"""


def run_paint(payload, picked=()):
    """paintSkip of app.html run in node on payload; returns the map (hidden?, viewBox, shapes) and the rows."""
    page = PAGE[PAGE.index("var skipObjs = []"):PAGE.index("function toggleSkip")]
    js = SHIM + page + f"""
skipObjs = {json.dumps(payload["objects"])}; skipPlate = {json.dumps(payload["plate"])};
skipPick = new Set({json.dumps(list(picked))});
paintSkip();
const svg = $("skipmap"), walk = e => [e, ...e.children.flatMap(walk)];
console.log(JSON.stringify({{ hidden: svg.hasAttribute("hidden"), viewBox: svg.getAttribute("viewBox"),
  shapes: walk(svg).filter(e => e.tagName === "rect").map(e => ({{ ...e.attrs }})),
  texts: walk(svg).filter(e => e.tagName === "text").map(e => e.textContent),
  rows: $("skiplist").children.map(r => r.textContent), go: $("skipgo").textContent }}));
"""
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(js)
    r = subprocess.run(["node", f.name], capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(r.stderr)
    return json.loads(r.stdout)


class AppSkipObjects(unittest.TestCase):
    def test_skip_tools_wired(self):
        for text in ('rpc("print_objects"', 'rpc("prepare_skip_objects", { objects', 'rpc("confirm_skip_objects"'):
            self.assertIn(text, PAGE)

    def test_skip_strings(self):
        for text in ("Skip objects", "Yes, skip", "cannot be brought back", "use Stop", 'id="skipobj"', 'id="skipsheet"'):
            self.assertIn(text, PAGE)
        # the page already names Bambu Studio elsewhere; the skip feature adds none
        code = PAGE[PAGE.index("// Skip objects:"):PAGE.index('$("cno").onclick')]
        sheet = PAGE[PAGE.index('id="skipsheet"'):PAGE.index('id="speeds"')]
        self.assertNotIn("Bambu", code + sheet)

    def test_no_button_without_a_choice(self):
        body = PAGE[PAGE.index("function paintSkip"):PAGE.index("function toggleSkip")]
        self.assertIn('$("skipgo").hidden = left.length < 2', body)

    def test_top_view_map(self):
        body = PAGE[PAGE.index("function paintSkip"):PAGE.index("function toggleSkip")]
        # the server places every rect (front at the bottom); the page draws it as given, no flip of its own
        self.assertIn("o.map.rect", body)
        self.assertNotIn("skipFlip", PAGE)
        self.assertIn('front.textContent = "Front"', body)
        self.assertIn('class: "skipbed"', body)
        self.assertIn("skipPlate = r.plate", PAGE)
        self.assertNotIn('id="skipimg"', PAGE)  # the map replaces the plate picture

    def test_picked_red_skipped_crossed(self):
        self.assertRegex(PAGE, r"\.skipshape\.sel \{ fill: var\(--bad\)")
        body = PAGE[PAGE.index("function paintSkip"):PAGE.index("function toggleSkip")]
        self.assertIn("skipcross", body)

    def test_copies_named_by_place(self):
        self.assertIn("`${o.n} · ${o.where}`", PAGE)
        self.assertIn("picked.map(skipName)", PAGE)

    def test_map_colours_via_css(self):
        body = PAGE[PAGE.index("function paintSkip"):PAGE.index("function toggleSkip")]
        self.assertNotRegex(body, r'setAttribute\("(fill|stroke)", "var\(')
        for css in (".skipshape.sel", ".skipshape.gone", ".skipshape.current"):
            self.assertIn(css, PAGE)
        self.assertIn('o.current && !o.skipped ? " current"', body)

    def test_labels_inserted_as_text(self):
        body = PAGE[PAGE.index("function paintSkip"):PAGE.index("function toggleSkip")]
        self.assertNotIn("innerHTML", body)

    def test_visible_only_while_printing(self):
        self.assertRegex(PAGE, r'\$\("skipobj"\)\.hidden = !\["RUNNING", "PAUSE"\]\.includes\(s\.state\)')

    def test_real_plate_map_is_shown(self):
        """Regression: the map was drawn but stayed display: none (svg.hidden is not an SVG property)."""
        out = run_paint(json.loads(FIXTURE.read_text()))
        self.assertFalse(out["hidden"], "the map keeps its hidden attribute")
        self.assertTrue(out["viewBox"])
        bed, *pieces = out["shapes"]
        self.assertEqual(bed["class"], "skipbed")
        self.assertEqual((float(bed["width"]), float(bed["height"])), (180.0, 180.0))  # A1 mini bed, square
        self.assertEqual([(float(p["x"]), float(p["y"])) for p in pieces], [(137.6, 58.0), (137.6, 102.0), (93.6, 80.0)])
        self.assertTrue(all(float(p["width"]) > 0 and float(p["height"]) > 0 for p in pieces))
        self.assertEqual(out["texts"], ["Front", "1", "2", "3"])
        self.assertEqual(out["rows"], ["1 · back right", "2 · front right", "3 · middle left"])  # rows stay under the map
        self.assertEqual(out["go"], "Skip 0 pieces")

    def test_picked_piece_red_and_row_marked(self):
        out = run_paint(json.loads(FIXTURE.read_text()), picked=["99"])
        self.assertIn("sel", out["shapes"][1]["class"].split())
        self.assertNotIn("sel", out["shapes"][2]["class"].split())
        self.assertEqual(out["rows"][0], "1 · back right ✓ skip")
        self.assertEqual(out["go"], "Skip 1 piece")

    def test_no_hidden_property_on_svg(self):
        self.assertNotRegex(PAGE, r"svg\.hidden\s*=")

    def test_script_parses(self):
        script = re.findall(r"<script>(.*?)</script>", PAGE, re.S)[-1]
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(script)
        r = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
