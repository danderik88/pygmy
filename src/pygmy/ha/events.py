"""The few things worth a phone notification, and their wording."""

EVENT_TYPES = ("finished", "failed", "error", "spaghetti")
RUNNING = ("RUNNING", "PAUSE")
# English in the repo; PYGMY_HA_LANG=it on the user's CT. House style (2026-11-12): emoji first, the facts, what to do.
TEXT = {
    "en": {"print": "Print", "finished": "✅ {file} finished{dur}{facts}. Clear the plate.",
           "failed": "❌ {file} failed at {progress} %{layer}.", "layer": " (layer {n} of {t})",
           "error_paused": "⚠️ {alarm}. Print paused: it needs a hand.", "error": "⚠️ {alarm}. It needs a hand.",
           "spaghetti": "🍝 Possible spaghetti on {file}{at}: check the camera.",
           "spaghetti_paused": "🍝 Possible spaghetti on {file}{at}: the print is paused. Check the camera.",
           "at": " at layer {n}", "in": " in {d}", "layers": "{t} layers",
           "low_spool": "🧵 {slot} at {remain} %{name}. Have the next spool ready.",
           "offline": "📴 Offline for 2 min.", "online": "✅ Back online."},
    "it": {"print": "La stampa", "finished": "✅ {file} finita{dur}{facts}. Libera il piatto.",
           "failed": "❌ {file} fallita al {progress} %{layer}.", "layer": " (layer {n} di {t})",
           "error_paused": "⚠️ {alarm}. Stampa in pausa: serve una mano.", "error": "⚠️ {alarm}. Serve una mano.",
           "spaghetti": "🍝 Possibili spaghetti su {file}{at}: guarda la camera.",
           "spaghetti_paused": "🍝 Possibili spaghetti su {file}{at}: la stampa è in pausa. Guarda la camera.",
           "at": " al layer {n}", "in": " in {d}", "layers": "{t} layer",
           "low_spool": "🧵 {slot} al {remain} %{name}. Prepara la prossima bobina.",
           "offline": "📴 Offline da 2 min.", "online": "✅ Di nuovo online."},
}


def duration(minutes):
    h, m = divmod(int(minutes), 60)
    return f"{h} h {m} min" if h else f"{m} min"


def events(prev, cur, lang="en", minutes=None):
    """(event_type, message) for the few things worth a phone notification. Start, progress,
    pause and a stop by the user stay silent (the user: "niente notifiche inutili").
    minutes: how long the print ran, when the bridge saw it start."""
    if not prev:
        return []  # After a restart or reconnect nothing is invented.
    t = TEXT.get(lang, TEXT["en"])
    out = []
    was, now = str(prev.get("state") or "").upper(), str(cur.get("state") or "").upper()
    file = cur.get("subtask_name") or prev.get("subtask_name") or t["print"]
    n, total = cur.get("layer_num") or prev.get("layer_num"), cur.get("total_layers") or prev.get("total_layers")
    if was in RUNNING and now == "FINISH":
        facts = " · ".join(x for x in (cur.get("spool_material"), t["layers"].format(t=total) if total else None) if x)
        out.append(("finished", t["finished"].format(file=file, dur=t["in"].format(d=duration(minutes)) if minutes else "",
                                                     facts=f" · {facts}" if facts else "")))
    if was in RUNNING and now == "FAILED" and cur.get("end_reason") == "failed":
        layer = t["layer"].format(n=n, t=total) if n and total else ""
        why = f": {cur['alarm']}" if cur.get("alarm") else ""
        out.append(("failed", t["failed"].format(file=file, progress=round(prev.get("progress") or 0), layer=layer) + why))
    # One reason per failure: when it is already in the failed line, do not send it twice.
    if not any(kind == "failed" for kind, _ in out) and cur.get("alarm") and cur.get("alarm") != prev.get("alarm"):
        out.append(("error", t["error_paused" if now == "PAUSE" else "error"].format(alarm=cur["alarm"])))
    bad = ("warning", "failure")
    # A new alarm, or one that has just paused the print (warning, then failure + pause: tell again).
    if (cur.get("spaghetti") in bad and prev.get("spaghetti") not in bad) or (cur.get("spaghetti_paused") and not prev.get("spaghetti_paused")):
        key = "spaghetti_paused" if cur.get("spaghetti_paused") else "spaghetti"
        out.append(("spaghetti", t[key].format(file=file, at=t["at"].format(n=n) if n else "")))
    return out
