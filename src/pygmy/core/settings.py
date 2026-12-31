"""What the `settings` table says: Pygmy as a whole (rows with printer='*') and the per-printer switches."""
import os
import sqlite3

HA_MODES = ("off", "integration", "mqtt")


def ha_rows(db):
    """The Home Assistant settings (printer='*'). First run (or an older install): ha_mode is derived from the old
    MQTT switch / PYGMY_HA_MQTT_* env, the old switch rows are dropped."""
    env = os.environ
    seed = {"ha_mode": "mqtt" if env.get("PYGMY_HA_MQTT_HOST") else "integration", "ha_mqtt_host": env.get("PYGMY_HA_MQTT_HOST", ""),
            "ha_mqtt_port": env.get("PYGMY_HA_MQTT_PORT", "1883"), "ha_mqtt_user": env.get("PYGMY_HA_MQTT_USER", ""),
            "ha_mqtt_password": env.get("PYGMY_HA_MQTT_PASSWORD", "")}
    if db is None:  # no database (control mode off): the env is the only source
        return seed
    rows = dict(db.execute("SELECT key, value FROM settings WHERE printer='*' AND (key LIKE 'ha_mqtt_%' OR key='ha_mode')").fetchall())
    if "ha_mode" not in rows:
        if rows.get("ha_mqtt_on") == "1":
            seed["ha_mode"] = "mqtt"
        elif "ha_mqtt_on" in rows:
            seed["ha_mode"] = "integration"
        for key, value in {**seed, **rows}.items():
            if key not in ("ha_mqtt_on", "ha_mqtt_announce"):
                db.execute("INSERT OR REPLACE INTO settings VALUES ('*', ?, ?)", (key, value))
        db.execute("DELETE FROM settings WHERE printer='*' AND key IN ('ha_mqtt_on', 'ha_mqtt_announce')")
        db.commit()
        rows = {**rows, "ha_mode": seed["ha_mode"]}
    return {**seed, **{k: v for k, v in rows.items() if k in seed}}


def ha_mode(db):
    mode = ha_rows(db)["ha_mode"]
    return mode if mode in HA_MODES else "integration"


def ha_shared(db, alias):
    """Home Assistant may see this printer; on unless the user switched it off in the printer's Options."""
    return switch_on(db, alias, "ha_share")


def switch_on(db, alias, key):
    """A per-printer Pygmy switch; on unless the user switched it off in the app."""
    try:
        row = db.execute("SELECT value FROM settings WHERE printer=? AND key=?", (alias, key)).fetchone()
    except (AttributeError, sqlite3.Error):  # no database (status read in tests): the switch stays on
        return True
    return not row or row[0] != "off"


def parse_pairs(text):
    """"a=1,b=2" of an environment variable as a dict; empty is an error."""
    pairs = dict(item.split("=", 1) for item in text.split(",") if item)
    if not pairs:
        raise ValueError("empty list")
    return pairs


def env_public_url(env=None):
    """The secure https address tailscale.sh publishes, or empty: the app offers a one-tap switch to it."""
    env = os.environ if env is None else env
    return (env.get("PYGMY_PUBLIC_URL") or "").strip().rstrip("/")
