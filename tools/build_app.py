#!/usr/bin/env python3
"""Build src/pygmy/app.html by concatenating the readable parts in src/pygmy/app/.

    python3 tools/build_app.py          write src/pygmy/app.html
    python3 tools/build_app.py --check  exit 1 if app.html is stale
"""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
PARTS_DIR = ROOT / "src/pygmy/app"
OUT = ROOT / "src/pygmy/app.html"
PARTS = [
    "head.html", "style.css", "body.html", "crash-guard.html", "main-open.html",
    "js/01-core.js", "js/02-rpc-en.js", "js/03-status-overview.js", "js/04-poll-camera.js",
    "js/05-controls-spools.js", "js/06-skip-objects.js", "js/07-files-sheet.js",
    "js/08-filament-editor.js", "js/09-print-now.js", "js/10-lists-printers.js",
    "js/11-motion.js", "js/12-options-fans.js", "js/13-accessories.js", "js/14-settings.js",
    "js/15-expert-ams-boot.js", "tail.html",
]


def build() -> str:
    return "".join((PARTS_DIR / p).read_bytes().decode("utf-8") for p in PARTS)


def main(argv):
    text = build().encode("utf-8")
    if "--check" in argv:
        if not OUT.exists() or OUT.read_bytes() != text:
            print("app.html is stale: run python3 tools/build_app.py")
            return 1
        return 0
    OUT.write_bytes(text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
