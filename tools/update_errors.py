"""Refresh src/pygmy/data/bambu_errors.json from Bambu's public error catalogue (the file Bambu Studio reads).

Run by hand when new printers or firmware add codes: python3 tools/update_errors.py
"""
import json
import urllib.request
from pathlib import Path

URL = "https://e.bambulab.com/query.php?lang=en"
OUT = Path(__file__).parent.parent / "src" / "pygmy" / "data" / "bambu_errors.json"

with urllib.request.urlopen(urllib.request.Request(URL, headers={"User-Agent": "pygmy-update-errors"}), timeout=60) as r:
    data = json.load(r)["data"]
keep = lambda rows: {e["ecode"].upper(): e["intro"].strip() for e in rows if e.get("intro", "").strip()}  # noqa: E731
out = {"version": data["device_hms"]["ver"], "hms": keep(data["device_hms"]["en"]), "error": keep(data["device_error"]["en"])}
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
print(f"{len(out['hms'])} HMS + {len(out['error'])} print errors, version {out['version']} -> {OUT}")
