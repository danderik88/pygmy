"""Refresh src/pygmy/data/bambu_errors.json from Bambu's public error catalogue (the file Bambu Studio reads).

Run by hand when new printers or firmware add codes: python3 tools/update_errors.py

Bambu Studio asks with `&d=<first three characters of the serial>`: each model has codes the general list lacks
(issue #8, H2D) and its own wording for shared ones. Only what differs from the general list is stored per model.
"""
import json
import urllib.error
import urllib.request
from pathlib import Path

URL = "https://e.bambulab.com/query.php?lang=en"
ACTIONS_URL = "https://e.bambulab.com/hms/GetActionImage.php?d="
# Serial prefixes that answered on 2026-12-03 (00M X1C, 00W X1, 03W X1E, 01S P1P, 01P P1S, 030 A1 mini, 039 A1, 094 H2D).
MODELS = ["00M", "00W", "03W", "01S", "01P", "030", "039", "094", "093", "239", "22E", "31B"]
OUT = Path(__file__).parent.parent / "src" / "pygmy" / "data" / "bambu_errors.json"


def fetch(suffix=""):
    req = urllib.request.Request(URL + suffix, headers={"User-Agent": "pygmy-update-errors"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)["data"]
    keep = lambda rows: {e["ecode"].upper(): e["intro"].strip() for e in rows if e.get("intro", "").strip()}  # noqa: E731
    return data["device_hms"]["ver"], keep(data["device_hms"]["en"]), keep(data["device_error"]["en"])


def fetch_actions(prefix):
    """{device: {ECODE: [action ids]}} for one model; empty lists dropped, images not kept."""
    req = urllib.request.Request(ACTIONS_URL + prefix, headers={"User-Agent": "pygmy-update-errors"})
    with urllib.request.urlopen(req, timeout=60) as r:
        rows = json.load(r)["data"]
    found = {}
    for row in rows:
        if row.get("actions"):
            found.setdefault(row.get("device") or prefix, {})[row["ecode"].upper()] = [int(a) for a in row["actions"]]
    return found


version, hms, error = fetch()
out = {"version": version, "hms": hms, "error": error, "models": {}, "actions": {}}
for prefix in MODELS:
    try:
        _, m_hms, m_error = fetch("&d=" + prefix)
    except (OSError, ValueError, KeyError, urllib.error.URLError) as err:
        print(f"{prefix}: skipped ({err})")
        continue
    diff = {"hms": {k: v for k, v in m_hms.items() if hms.get(k) != v},
            "error": {k: v for k, v in m_error.items() if error.get(k) != v}}
    if diff["hms"] or diff["error"]:
        out["models"][prefix] = diff
for prefix in MODELS:
    try:
        for device, codes in fetch_actions(prefix).items():
            out["actions"].setdefault(device, {}).update(codes)
    except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError) as err:
        print(f"{prefix}: actions skipped ({err})")
OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
extra = sum(len(m["hms"]) + len(m["error"]) for m in out["models"].values())
print(f"{len(hms)} HMS + {len(error)} print errors, {extra} per-model entries ({len(out['models'])} models), "
      f"{sum(map(len, out['actions'].values()))} action lists, version {version} -> {OUT}")
