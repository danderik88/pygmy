"""Run with: python3 -m unittest discover -s tests"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from printer_link import PrinterLink, build_command  # noqa: E402


class FakeLink(PrinterLink):
    """A real link whose publish only records."""

    def __init__(self, **status):
        super().__init__("a1", "host", "s", "code", "/nonexistent")
        self.published = []
        self.feed({"print": status})

    def publish(self, payload):
        self.published.append(payload)
        return True


class ResumePopup(unittest.TestCase):
    def test_resume_answers_the_print_error(self):
        link = FakeLink(print_error=83918946, job_id="1234")
        link.command("resume")
        self.assertEqual(link.published[-1], {"print": {
            "command": "resume", "err": "05008062", "param": "reserve",
            "job_id": "1234", "sequence_id": "0"}})

    def test_resume_without_error_is_plain(self):
        link = FakeLink(print_error=0, job_id="1234")
        link.command("resume")
        self.assertEqual(link.published[-1], {"print": {"command": "resume", "sequence_id": "0"}})

    def test_pause_is_unchanged(self):
        link = FakeLink(print_error=83918946, job_id="1234")
        link.command("pause")
        self.assertEqual(link.published[-1], {"print": {"command": "pause", "sequence_id": "0"}})

    def test_build_command_without_error_is_plain(self):
        self.assertEqual(build_command("resume"), {"print": {"command": "resume", "sequence_id": "0"}})


if __name__ == "__main__":
    unittest.main()
