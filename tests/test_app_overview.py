"""Task 1: the Overview tab shows one card per printer on wide windows."""
import json
import shutil
import subprocess
import tempfile
import re
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()


def _node(expr, pre=""):
    fns = "".join(re.search(rf"\nfunction {n}\(.*?\n\}}\n", PAGE, re.S).group(0) for n in ("alertHtml", "chamberText", "ovChosen", "ovCardHtml"))
    sp = re.search(r"\nconst SPEED = .*?;\n", PAGE).group(0) + re.search(r"\nconst slotCol = .*?;\n", PAGE).group(0)
    st = re.search(r"\nconst STATE = .*?;\n", PAGE).group(0)
    esc = re.search(r"\nconst esc = .*?;\n", PAGE).group(0)
    code = st + sp + esc + "\nlet PRINTERS = ['a1','p1s'];\n" + pre + fns + f"\nconsole.log(JSON.stringify({expr}));\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "ov.js"
        path.write_text(code)
        run = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


class OverviewPage(unittest.TestCase):
    def test_tab_and_layout_strings(self):
        for s in ('data-t="tab-ov"', "pygmy.overview", "min-width: 900px", "auto-fill", "minmax(320px, 1fr)", 'id="tab-ov"'):
            self.assertIn(s, PAGE)

    def test_tab_wired_in_switch_lists(self):
        self.assertGreaterEqual(PAGE.count('"tab-ov"'), 4)
        self.assertIn("setInterval(ovTick, 5000)", PAGE)

    def test_camera_url_revoked(self):
        self.assertIn("URL.revokeObjectURL(old)", PAGE[PAGE.index("async function ovCam"):])


@unittest.skipUnless(shutil.which("node"), "node not on PATH")
class OverviewRender(unittest.TestCase):
    def test_card_shows_state_progress_temps(self):
        s = {"state": "RUNNING", "progress": 42, "temperatures": {"nozzle": 220, "bed": 60}}
        h = _node(f'ovCardHtml("a1","A1",{json.dumps(s)})')
        for x in ('data-p="a1"', "42%", "220", "60", "printing", 'class="ovcam"', 'class="ovcard"'):
            self.assertIn(x, h)

    def test_card_has_alert(self):
        s = {"state": "PAUSE", "attention": [{"code": "c", "description": "Check nozzle", "answers": [{"id": 1, "label": "Done"}]}]}
        h = _node(f'ovCardHtml("a1","A1",{json.dumps(s)})')
        self.assertIn("Check nozzle", h)
        self.assertIn('data-al="answer"', h)

    def test_running_card_job_filament_data(self):
        s = {"state": "RUNNING", "progress": 10, "subtask_name": "benchy<b>", "layer_num": 5, "total_layers": 50, "remaining_time": 42,
             "chamber_temp": 38.4, "speed_level": 3, "fans": {"part": 70}, "spaghetti": {"verdict": "warning"},
             "ams_units": [{"unit": "0", "slots": [{"slot": "A1", "material": "PLA", "color": "ff0000", "active": True},
                                                    {"slot": "A2", "empty": True}]}]}
        h = _node(f'ovCardHtml("a1","A1",{json.dumps(s)})')
        for x in ("benchy&#60;b&#62;", "Layer 5/50", "−42 min", 'class="ovchip on"', "PLA", "Chamber 38 °C", "Sport", "Fan 70 %", "spaghetti"):
            self.assertIn(x, h)
        self.assertNotIn("benchy<b>", h)

    def test_idle_card_has_no_job_row_or_junk(self):
        h = _node('ovCardHtml("a1","A1",{"state":"IDLE","connected":true})')
        for x in ("undefined", "NaN", "null", "Layer", "ovchip", "ovrow"):
            self.assertNotIn(x, h)

    def test_klipper_card_has_no_chips(self):
        s = {"state": "RUNNING", "subtask_name": "x.gcode", "chamber_temp": None, "fans": {"part": 50, "aux": None}}
        h = _node(f'ovCardHtml("k","K",{json.dumps(s)})')
        self.assertNotIn("ovchip", h)
        self.assertNotIn("undefined", h)
        self.assertNotIn("NaN", h)

    def test_command_buttons_by_state(self):
        def h(st, extra=None):
            return _node(f'ovCardHtml("a1","A1",{json.dumps({"state": st, **(extra or {})})})')
        r, p, i = h("RUNNING"), h("PAUSE"), h("IDLE")
        self.assertIn('data-ov="pause"', r); self.assertIn('data-ov="stop"', r); self.assertNotIn('data-ov="resume"', r)
        self.assertIn('data-ov="resume"', p); self.assertIn('data-ov="stop"', p); self.assertNotIn('data-ov="pause"', p)
        self.assertNotIn("data-ov=", i)
        self.assertNotIn('data-ov="light"', r)
        self.assertIn('data-ov="light"', h("IDLE", {"chamber_light": True}))
        self.assertIn('data-ov="light"', h("IDLE", {"lights": [{"name": "chamber", "on": False}]}))

    def test_external_spool_chip_and_guards(self):
        h = _node('ovCardHtml("a1","A1",{"state":"IDLE","spool":{"material":"PETG","color":"00ff00"}})')
        self.assertIn("PETG", h); self.assertIn("background:#00ff00", h)
        h = _node('ovCardHtml("a1","A1",{"state":"IDLE","spool":{"material":"PLA","color":"red;x\\"><b>"}})')
        self.assertIn("background:#8e9196", h); self.assertNotIn("<b>", h)
        h = _node('ovCardHtml("a1","A1",{"state":"RUNNING","remaining_time":"<i>","chamber_temp":0})')
        self.assertNotIn("<i>", h); self.assertNotIn("Chamber", h); self.assertNotIn("NaN", h)

    def test_ams_slot_color_is_hex_checked(self):
        s = {"state": "IDLE", "ams_units": [{"unit": "0", "slots": [{"slot": "A1", "material": "PLA", "color": "\"><b>x"}]}]}
        h = _node(f'ovCardHtml("a1","A1",{json.dumps(s)})')
        self.assertNotIn('"><b>x', h)
        self.assertIn("background:#8e9196", h)

    def test_null_status_not_responding(self):
        self.assertIn("Not responding", _node('ovCardHtml("a1","A1",null)'))

    def test_chosen_filters_removed_and_defaults_to_all(self):
        ls = "const localStorage = { getItem: () => %s };\n"
        self.assertEqual(_node("ovChosen()", ls % json.dumps('["x","a1"]')), ["a1"])
        self.assertEqual(_node("ovChosen()", ls % "null"), ["a1", "p1s"])


class OverviewTaps(unittest.TestCase):
    def test_answer_tap_extracted(self):
        self.assertIn("function answerTap(b, printer)", PAGE)
        self.assertIn("return answerTap(b);", PAGE)
        body = PAGE[PAGE.index("function answerTap"):PAGE.index('$("tab-ov").addEventListener')]
        self.assertIn('rpc("prepare_answer", { code, action, ...pr })', body)
        self.assertIn("idempotency_key: key(), ...pr", body)
        self.assertIn("if (busy) return;", body)
        self.assertIn('b.dataset.sec === "1" ? ask(', body)

    def test_card_click_handler(self):
        h = PAGE[PAGE.index('$("tab-ov").addEventListener'):]
        self.assertIn("answerTap(b, alias)", h)
        self.assertIn("selectPrinter(alias)", h)
        self.assertIn("""'.tabs [data-t="main"]'""", h)

    def test_tick_guard(self):
        self.assertNotIn("ovBusy", PAGE)
        self.assertIn("const ovInflight = new Set()", PAGE)
        self.assertIn("if (ovInflight.has(a)) { ovAgain.add(a); return; }", PAGE)
        self.assertIn("ovInflight.delete(a);\n    if (ovAgain.delete(a))", PAGE)

    def test_ten_second_timeouts(self):
        self.assertIn("signal: AbortSignal.timeout(10000)", PAGE)
        self.assertIn('Promise.race([rpc("status", { printer: a })', PAGE)
        self.assertIn("setTimeout(no, 10000)", PAGE)
        self.assertIn("encodeURIComponent(alias)", PAGE)

    def test_card_answer_disables_buttons(self):
        self.assertIn('card.querySelectorAll("[data-al]").forEach(x => { x.disabled = true; })', PAGE)
        self.assertIn("answerTap(b, alias)", PAGE)
        self.assertIn("ovFetch(alias)", PAGE)

    def test_card_commands_go_to_card_printer(self):
        body = re.search(r"async function ovCmd\(.*?\n\}\n", PAGE, re.S).group(0)
        for rpc in ('rpc("pause"', 'rpc("resume"', 'rpc("set_light"', 'rpc("prepare_stop"', 'rpc("confirm_stop"'):
            self.assertRegex(body, re.escape(rpc) + r"[^\n]*\.\.\.pr|" + re.escape(rpc) + r"[^\n]*\bpr\b")
        self.assertIn("nameOf(alias)", body)
        self.assertIn("ask(", body)
        self.assertIn("OVSEND.has(alias)", body)
        self.assertIn("ovFetch(alias)", body)
        self.assertIn("x.disabled = true", body)

    def test_round3_fixes(self):
        self.assertIn('id="ovset"', PAGE)
        self.assertIn('button:disabled")) return;', PAGE)
        self.assertIn("return setTimeout(done, 1500);", PAGE)


if __name__ == "__main__":
    unittest.main()
