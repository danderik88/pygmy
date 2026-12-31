"""The Overview tab shows one full Printer column (an embed iframe) per printer on wide windows."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()


def _fn(name):
    return re.search(rf"\nfunction {name}\(.*?\n\}}\n", PAGE, re.S).group(0)


class OverviewColumns(unittest.TestCase):
    def test_tab_and_grid(self):
        for s in ('data-t="tab-ov"', 'id="tab-ov"', 'id="ovset"', "min-width: 900px",
                  "repeat(auto-fill, minmax(max(360px, calc((100% - 4 * 14px) / 5)), 1fr))", "max-width: 2256px",
                  ".ovpick { position: absolute;",
                  "No printer selected. Choose which ones to show."):
            self.assertIn(s, PAGE)
        self.assertIn("setInterval(ovTick, 5000)", PAGE)

    def test_old_cards_are_gone(self):
        for s in ("ovCardHtml", "ovCam", "ovFetch", "ovCmd", "ovcard"):
            self.assertNotIn(s, PAGE)

    def test_column_is_a_lazy_embed_iframe(self):
        body = _fn("ovFrame")
        self.assertIn('document.createElement("iframe")', body)
        self.assertIn('"/app?embed=" + encodeURIComponent(a)', body)
        self.assertIn('loading = "lazy"', body)
        self.assertIn("new IntersectionObserver", PAGE)
        self.assertIn('rootMargin: "200px 0px"', PAGE)
        self.assertIn("col.replaceChildren()", PAGE)

    def test_render_reorders_with_css_and_keeps_iframes(self):
        body = _fn("ovRender")
        self.assertIn("style.order", body)
        self.assertIn("ovDrop(c)", body)
        for s in ("innerHTML", "replaceWith", "insertBefore", ".src"):
            self.assertNotIn(s, body.replace("ovPick()", ""))

    def test_column_follows_its_content_so_only_the_page_scrolls(self):
        self.assertIn('f.setAttribute("scrolling", "no")', _fn("ovFrame"))
        self.assertIn("new f.contentWindow.ResizeObserver", _fn("ovFit"))
        self.assertIn('addEventListener("scroll", ovSlices', PAGE)
        self.assertRegex(PAGE, r"\.ovgrid \{[^}]*align-items: start")
        self.assertRegex(PAGE, r"html\.embed body \{[^}]*min-height: 0")
        self.assertIn("html.embed .sheet, html.embed #bigthumb, html.embed .cam.full { top: var(--vtop, 0px)", PAGE)
        for s in ("html.embed .sheet > div { max-height: var(--vh", "html.embed .toast { top: calc(var(--vtop"):
            self.assertIn(s, PAGE)
        self.assertIn("if (EMBED) return;  // in a column a drag", PAGE)

    def test_column_controls_are_compact_only_in_embed(self):
        for s in ("html.embed .grid { grid-template-columns: repeat(3, minmax(0, 1fr))",
                  "html.embed .tile.tall { grid-row: auto", "grid-auto-rows: 76px", "html.embed .job { height: 128px", "html.embed .dots { position: absolute",
                  '$("skipobj").textContent = "Skip"'):
            self.assertIn(s, PAGE)
        self.assertIn(".grid { display: grid; grid-template-columns: 1fr 1fr;", PAGE)

    def test_room_devices_once_in_the_header_not_in_every_column(self):
        self.assertIn('id="ovroom"', PAGE)
        self.assertRegex(PAGE, r"html\.embed #roomrow \{ display: none !important")
        self.assertIn('paintRoom($("ovroom")', PAGE)
        self.assertIn('paintRoom($("roomrow"), room);', PAGE)
        self.assertIn("ovRoom();", _fn("ovTick"))

    def test_leaving_the_tab_drops_the_iframes(self):
        self.assertIn("else ovClear();", PAGE)

    def test_columns_do_not_repeat_app_wide_dialogs(self):
        for name in ("pairPoll", "watchRequests"):
            body = re.search(rf"\nasync function {name}\(.*?\n\}}\n", PAGE, re.S).group(0)
            self.assertIn("!EMBED", body)


    def test_new_key_and_expert_reload_the_columns(self):
        self.assertIn('$("key").value = "";\n  ovReload();', PAGE)
        self.assertIn("if (!EMBED && expert !== was) ovReload();", PAGE)
        self.assertIn("syncPrinters().then(", _fn("ovTick"))


@unittest.skipUnless(shutil.which("node"), "node not on PATH")
class ParentLoops(unittest.TestCase):
    """Runs the parent's poll loops with stubs."""

    def run_loop(self, name, embed="", token="k", hidden=False, overview=False, fail=False):
        body = re.search(rf"\nasync function {name}\(.*?\n\}}\n", PAGE, re.S).group(0)
        code = (f"const EMBED = {json.dumps(embed)}, token = {json.dumps(token)}, calls = [];\n"
                f"const document = {{ hidden: {json.dumps(hidden)} }};\n"
                f"const $ = id => ({{ hidden: {json.dumps(not overview)} }});\n"
                "let again = 0;\nconst setTimeout = () => { again++; };\n"
                f"const rpc = async n => {{ calls.push(n); if ({json.dumps(fail)}) throw new Error('x'); return []; }};\n"
                "const askPairs = () => {}, render = () => {};\n" + body +
                f"{name}().then(() => console.log(JSON.stringify([calls, again])));\n")
        run = subprocess.run([shutil.which("node"), "-e", code], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_pair_poll_asks_and_always_reschedules(self):
        self.assertEqual(self.run_loop("pairPoll"), [["pair_requests"], 1])
        self.assertEqual(self.run_loop("pairPoll", overview=True), [["pair_requests"], 1])
        self.assertEqual(self.run_loop("pairPoll", fail=True), [["pair_requests"], 1])
        for kw in ({"embed": "a1"}, {"token": None}, {"hidden": True}):
            self.assertEqual(self.run_loop("pairPoll", **kw), [[], 1], kw)

    def test_status_poll_pauses_on_the_overview(self):
        self.assertEqual(self.run_loop("poll"), [["status"], 1])
        self.assertEqual(self.run_loop("poll", overview=True), [[], 1])


@unittest.skipUnless(shutil.which("node"), "node not on PATH")
class OverviewLayout(unittest.TestCase):
    def layout(self, stored):
        code = ("let PRINTERS = ['a', 'b', 'c'];\n"
                f"const localStorage = {{ getItem: () => {json.dumps(stored)} }};\n" + _fn("ovLayout")
                + "console.log(JSON.stringify(ovLayout().map(x => [x.a, x.on])));\n")
        run = subprocess.run([shutil.which("node"), "-e", code], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_no_value_shows_all_in_server_order(self):
        for stored in (None, "not json", "7", "null"):
            self.assertEqual(self.layout(stored), [["a", True], ["b", True], ["c", True]])

    def test_legacy_list_keeps_order_and_appends_the_rest_shown(self):
        self.assertEqual(self.layout('["b","a"]'), [["b", True], ["a", True], ["c", True]])

    def test_hidden_printer_is_off(self):
        stored = json.dumps({"order": ["c", "a", "b"], "hidden": ["a"]})
        self.assertEqual(self.layout(stored), [["c", True], ["a", False], ["b", True]])

    def test_unknown_alias_is_dropped(self):
        stored = json.dumps({"order": ["x", "b", "b"], "hidden": ["y"]})
        self.assertEqual(self.layout(stored), [["b", True], ["a", True], ["c", True]])


class EmbedModeTest(unittest.TestCase):
    """app?embed=<alias>: one locked printer in an iframe column."""

    def test_embed_const_locks_printer(self):
        self.assertIn('const EMBED = new URLSearchParams(location.search).get("embed") || "";', PAGE)
        self.assertIn('PRINTER = EMBED; document.documentElement.classList.add("embed")', PAGE)
        self.assertIn('!EMBED && new URLSearchParams(location.search).get("printer")', PAGE)
        self.assertIn("if (EMBED && a !== EMBED) return;", PAGE)

    def test_saved_printer_written_only_through_helper(self):
        helper = re.search(r"\nfunction rememberPrinter\(.*?\n\}\n", PAGE, re.S).group(0)
        self.assertIn("if (EMBED) return;", helper)
        for key in ("pygmy.printer", "pygmy_last_printer"):
            self.assertNotIn(f'setItem("{key}"', PAGE)
        self.assertEqual(PAGE.count("rememberPrinter("), 4)  # the helper and its three writers

    def test_embed_css_hides_chrome(self):
        rules = " ".join(re.findall(r"([^{}]*)\{[^{}]*display: none !important[^{}]*\}", PAGE))
        for sel in ("html.embed #hdr", "html.embed .tabs", "html.embed #pick", "html.embed #login"):
            self.assertIn(sel, rules)
        self.assertRegex(PAGE, r"html\.embed main[^{]*\{[^}]*max-width: none")

    def test_short_viewport_rule_skips_embed(self):
        block = PAGE[PAGE.index("@media (orientation: landscape) and (max-height: 500px) {"):]
        block = block[:block.index("\n}\n")]
        for line in block.splitlines()[1:]:
            self.assertTrue(line.strip().startswith("html:not(.embed) "), line)
        self.assertIn('(!EMBED && matchMedia("(orientation: landscape) and (max-height: 500px)").matches)', PAGE)

    def test_back_button_leaves_other_tabs(self):
        self.assertIn('id="embedback"', PAGE)
        self.assertIn('$("embedback").hidden = !EMBED || b.dataset.t === "main";', PAGE)


@unittest.skipUnless(shutil.which("node"), "node not on PATH")
class EmbedStorage(unittest.TestCase):
    def test_helper_writes_nothing_in_embed(self):
        helper = re.search(r"\nfunction rememberPrinter\(.*?\n\}\n", PAGE, re.S).group(0)
        for embed, want in (("", [["pygmy.printer", "a1"], ["pygmy_last_printer", "a1"]]), ("a1", [])):
            code = (f"const EMBED = {json.dumps(embed)}, seen = [];\n"
                    "const localStorage = { setItem: (k, v) => seen.push([k, v]) };\n" + helper +
                    'rememberPrinter("a1"); rememberPrinter("a1", "pygmy_last_printer");\nconsole.log(JSON.stringify(seen));\n')
            run = subprocess.run([shutil.which("node"), "-e", code], capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(json.loads(run.stdout), want)


if __name__ == "__main__":
    unittest.main()
