"""Task 3: the attention card shows the printer's own answers as buttons."""
import re
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()


class AppAnswers(unittest.TestCase):
    def test_card_renders_one_button_per_answer(self):
        self.assertIn('data-al="answer"', PAGE)
        self.assertIn("a.answers", PAGE)
        self.assertRegex(PAGE, r"esc\(\w+\.label\)")

    def test_tap_runs_prepare_then_confirm(self):
        self.assertIn('rpc("prepare_answer"', PAGE)
        self.assertIn('rpc("confirm_answer"', PAGE)
        self.assertRegex(PAGE, r'confirm_answer", \{[^}]*token[^}]*idempotency_key: key\(\)')

    def test_safety_prompts_ask_first(self):
        self.assertIn('b.dataset.sec === "1" ? ask(', PAGE)
        self.assertIn('a.handling === "sicurezza"', PAGE)

    def test_dismiss_only_without_answers(self):
        self.assertIn('data-al="clear"', PAGE)
        self.assertRegex(PAGE, r"answers\.length|\.answers \|\|")

    def test_toast_names_the_button_and_refusal_is_english(self):
        self.assertIn("Sent: ", PAGE)
        self.assertIn("The printer is no longer asking this", PAGE)
        self.assertIn("La stampante non lo chiede", PAGE)


import json
import shutil
import subprocess
import tempfile


def _alert_html(status):
    """Run the page's real alertHtml(s) in node and return the HTML it builds."""
    m = re.search(r"\nfunction alertHtml\(s\) \{.*?\n\}\n", PAGE, re.S)
    assert m, "alertHtml missing"
    esc = re.search(r"\nconst esc = .*?;\n", PAGE).group(0)
    code = esc + m.group(0) + f"\nconsole.log(alertHtml({json.dumps(status)}));\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "alert.js"
        path.write_text(code)
        run = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    return run.stdout


@unittest.skipUnless(shutil.which("node"), "node not on PATH")
class AlertCardRendered(unittest.TestCase):
    def test_answers_bind_to_their_own_item_and_plain_items_keep_dismiss(self):
        html = _alert_html({"state": "RUNNING", "attention": [
            {"description": "Look at the nozzle", "code": "0x07FF8007", "handling": "persona",
             "answers": [{"id": 1, "label": "Done"}, {"id": 2, "label": "Retry"}]},
            {"description": "Filament is tangled", "code": "0x07008001", "handling": "sicurezza",
             "answers": [{"id": 3, "label": "Continue"}]},
            {"description": "Odd fault", "code": "0x0500", "answers": []},
            {"description": "Old style fault"},
        ]})
        buttons = re.findall(r'<button class="btn( primary)?" data-al="answer" data-code="([^"]*)" data-id="(\d+)" '
                             r'data-label="([^"]*)" data-sec="(\d)">([^<]*)</button>', html)
        self.assertEqual([(b[1], b[2], b[3], b[4]) for b in buttons], [
            ("0x07FF8007", "1", "Done", "0"), ("0x07FF8007", "2", "Retry", "0"), ("0x07008001", "3", "Continue", "1")])
        self.assertEqual([b[0] for b in buttons], [" primary", "", " primary"])
        self.assertEqual([b[5] for b in buttons], ["Done", "Retry", "Continue"])
        # the two items without answers share one way out, and its text is still shown
        self.assertEqual(html.count('data-al="clear"'), 1)
        self.assertIn("Odd fault · Old style fault", html)

    def test_pause_on_a_warning_gives_ignore_not_dismiss(self):
        html = _alert_html({"state": "PAUSE", "print_error": 1, "attention": [{"description": "Warn", "code": "0x1"}]})
        self.assertIn('data-al="ignore"', html)
        self.assertNotIn('data-al="answer"', html)

    def test_label_is_escaped(self):
        html = _alert_html({"attention": [{"description": "x", "code": "c", "answers": [{"id": 1, "label": '<b>"A"</b>'}]}]})
        self.assertNotIn("<b>", html)

    def test_double_tap_is_ignored_while_busy(self):
        self.assertRegex(PAGE, r'function answerTap\(b, printer\) \{\s*if \(busy\) return;')
