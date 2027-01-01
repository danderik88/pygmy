"""Publish printer state to Home Assistant through MQTT Discovery and take HA's few commands."""
import collections
import functools
import json
import secrets
import sys
import threading
import time
import traceback
import uuid

from .const import AVAILABILITY, DISCOVERY, DRY_DEFAULT, DRY_MODELS, light_config_topic, light_slug
from .state import flat_state
from .events import RUNNING, events
from .discovery import bmcu_dropped_topics, discovery, dry_control_topics, serial_unit_discovery
from .commands import parse_ams_command, parse_command

PUBLISH_S = 5
_TRANSPORT = threading.RLock()  # one MQTT client at a time: concurrent saves must not leave two "pygmy-ha" clients


class HaBridge:
    def __init__(self, host, port, user, password, aliases, read_status, run_action, names=None, lang="en",
                 snapshot=None, profile=None, ams_drying=None, shared=None, ams_store=None, accessories=None, maker=None):
        self.names = names or {}
        self.host, self.port, self.user, self.password = host, port, user, password
        self.aliases = tuple(aliases)
        self.read_status = read_status  # alias -> status dict (the status tool's output)
        self.run_action = run_action  # (alias, action, value, key) -> None, raises on refusal
        self.snapshot = snapshot  # alias -> JPEG bytes or None
        self.profile = profile  # alias -> what the printer has, or None for the full set
        self.shared = shared  # alias -> Home Assistant may see it; None shares every printer
        self.can_dry = ams_drying  # alias -> the model can start AMS drying; None keeps the full set
        self.maker = maker  # alias -> manufacturer name; None = "Bambu Lab"
        self.accessories = accessories  # alias -> [{"id", "name"}] of the printer's accessories; None = none
        self.client = None
        self.reason = None  # why the last MQTT connect failed
        self._up = threading.Event()
        self.last = {}  # alias -> state JSON last sent over MQTT (cleared on reconnect to send them all again)
        self.stored = {}  # alias -> state JSON last put in the store (events are decided on this, broker or not)
        self.store = {}  # topic -> latest payload (None = removed); events are not kept here
        self.retained = set()  # topics of the store sent with retain=True
        self.seq = 0
        self.epoch = secrets.token_hex(8)  # new at every start: tells a client that seq began again
        self.changed = {}  # topic -> seq of its last change
        self.events = collections.deque(maxlen=50)  # (seq, alias, event dict)
        self._lock = threading.Lock()
        self._share_lock = threading.RLock()  # serializes a printer's publish step against its share switch
        self.layout = {}  # alias -> (slots, units, fans, options) deciding its discovery
        self.lights = {}  # alias -> tuple of (name, label) the printer reports
        self.lang = lang
        self.started = {}  # alias -> monotonic time the bridge saw the print start
        self.ams_location = {}  # serial lower -> {"alias", "letter", "model"} where the unit is now
        self.ams_store = ams_store  # (load() -> dict, save(dict)) keeping serial -> location across restarts, or None
        self.ams_known = dict(ams_store[0]()) if ams_store else {}  # serial lower -> {"alias", "letter", "model"}, persisted
        self.ams_disc = {}  # serial lower -> (alias, letter, model) last discovered
        self.ams_last_state = {}  # serial lower -> last JSON published on its state topic
        self.dry_setting = {}  # serial lower -> {"temp", "hours"} chosen in HA, sent on start

    def put(self, topic, payload, retain=False, send=True):
        """Record a topic in the store (events go to the ring), then publish it if MQTT is up. True when sent or not needed."""
        event = topic.startswith("pygmy/") and topic.endswith("/event")
        with self._lock:  # held across the publish so a concurrent put cannot slip between store and send
            self.seq += 1
            if event:
                try:
                    self.events.append((self.seq, topic.split("/")[1], json.loads(payload)))
                except (TypeError, ValueError):
                    pass
            else:
                self.store[topic] = payload if payload not in ("", b"") else None
                self.changed[topic] = self.seq
                (self.retained.add if retain else self.retained.discard)(topic)
            client = self.client
            if not send or client is None:
                return True  # nothing to send
            if not getattr(client, "is_connected", lambda: True)():
                return False
            return client.publish(topic, payload, retain=retain).rc == 0

    def connected(self):
        client = self.client
        return client is not None and getattr(client, "is_connected", lambda: True)()

    def start(self):
        for alias in self.aliases:  # the store (HTTP side) has discovery whether or not a broker ever answers
            self.refresh_discovery(alias)
        if self.host is not None:
            self.connect_mqtt(self.host, self.port, self.user, self.password, wait=0)
        threading.Thread(target=self._publish_loop, daemon=True).start()

    def connect_mqtt(self, host, port, user, password, wait=5.0):
        """(Re)start the MQTT transport on this bridge; the store is kept. Returns None, or why it did not connect."""
        with _TRANSPORT:
            # A different broker gets its retained discovery cleared; the same one keeps it (no entity churn).
            self.disconnect_mqtt(clear=(host, port) != (self.host, self.port))
            import paho.mqtt.client as mqtt
            self.host, self.port, self.user, self.password = host, port, user, password
            self.reason = None
            self._up = threading.Event()
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="pygmy-ha")
            if user or password:  # both empty: an anonymous broker
                client.username_pw_set(user, password)
            client.will_set(AVAILABILITY, "offline", retain=True)
            client.reconnect_delay_set(1, 30)
            client.on_connect = self._on_connect
            client.on_message = self._on_message
            self.client = client
            client.connect_async(host, port, keepalive=30)
            client.loop_start()
        if not wait:
            return None
        if self._up.wait(wait) and self.reason is None:
            return None
        return self.reason or f"broker {host}:{port} did not answer"

    def disconnect_mqtt(self, clear=True):
        """Stop the MQTT transport (HA sees the bridge go offline); the store stays.
        clear: empty the retained discovery first, so HA drops the MQTT entities instead of keeping them unavailable."""
        with _TRANSPORT:
            client, self.client = self.client, None
            self.host = None
            if client is None:
                return
            self._stop(client, clear)

    def _stop(self, client, clear):
        try:
            if client.is_connected():
                if clear:
                    with self._lock:
                        topics = [t for t in self.store if t.endswith("/config")]
                    for topic in topics:
                        client.publish(topic, "", retain=True)
                client.publish(AVAILABILITY, "offline", retain=True).wait_for_publish(2)
            client.on_connect = client.on_message = None
            client.disconnect()
            client.loop_stop()
        except Exception as err:  # a dead socket must not block switching it off
            print(f"ha: disconnect: {err}", file=sys.stderr)

    def _on_connect(self, client, _userdata, _flags, reason, _props):
        if reason.is_failure:
            print(f"ha: connessione rifiutata ({reason})", file=sys.stderr)
            if client is self.client:
                self.reason = f"broker {self.host}:{self.port} refused the login" if "uthoriz" in str(reason) or "assword" in str(reason) \
                    else f"broker {self.host}:{self.port} refused the connection ({reason})"
                self._up.set()
            return
        for alias in self.aliases:
            if not self._shared(alias):
                self._clear_configs(alias)  # a retained copy from before must not stay at the broker
            elif alias not in self.layout:
                self.refresh_discovery(alias, send=False)
        with self._lock:  # held across the replay so a concurrent put cannot be overwritten by a stale value
            for topic, payload in self.store.items():
                if topic in self.retained and topic != AVAILABILITY:
                    gone = payload is None
                    client.publish(topic, "" if gone else payload, retain=True)
        self.put(AVAILABILITY, "online", retain=True)
        client.subscribe("pygmy/+/cmd/+")
        self.last = {}  # Republish every state after a reconnect.
        print("ha: connessa", file=sys.stderr)
        self.reason = None
        self._up.set()

    def _profile(self, alias):
        return self.profile(alias) if self.profile else None

    def _ams_drying(self, alias):
        return self.can_dry(alias) if self.can_dry else True

    def _shared(self, alias):
        return self.shared(alias) if self.shared else True

    def _accessories(self, alias):
        return list(self.accessories(alias)) if self.accessories else []

    def drop_accessory(self, alias, acc_id):
        """An accessory was removed: Home Assistant drops its sensor."""
        self.put(f"{DISCOVERY}/sensor/pygmy_{alias}/acc_{acc_id}/config", "", retain=True)

    def _printer_name(self, alias):
        return self.names.get(alias) or alias.upper()

    def _old_ams_topics(self, alias, letter):
        """The old-scheme (pygmy_<alias>_ams_<letter>) config topics of one AMS unit letter."""
        low = letter.lower()
        topics = [f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{low}_humidity/config",
                  f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{low}_temp/config",
                  f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{low}_humidity_pct/config",
                  f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{low}_dry_time/config",
                  f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{low}_info/config"]
        for n in "1234":
            sl = f"{low}{n}"
            topics += [f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{sl}/config",
                       f"{DISCOVERY}/button/pygmy_{alias}/read_{sl}/config",
                       f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{sl}_remain/config",
                       f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{sl}_state/config"]
        return topics

    def _clear_old_scheme(self, alias, letter):
        """Empty retained configs drop the old per-letter AMS device (e.g. "Alpha AMS A")."""
        for topic in self._old_ams_topics(alias, letter):
            self.put(topic, "", retain=True)

    def refresh_discovery(self, alias, send=True):
        if not self._shared(alias):
            return
        slots, units, _, _ = self.layout.setdefault(alias, ((), (), (), ()))
        lights = self.lights.get(alias, ())
        put = functools.partial(self.put, send=send)
        light_dicts = [{"name": n, "label": lb} for n, lb in lights]
        for topic, config in discovery(alias, self.names.get(alias), slots, units, profile=self._profile(alias),
                                       lights=light_dicts, accessories=self._accessories(alias),
                                       maker=self.maker(alias) if self.maker else "Bambu Lab"):
            put(topic, json.dumps(config), retain=True)
        if len(lights) > 1:  # per-light entities replace the single Light one
            put(light_config_topic(alias), "", retain=True)
        for unit in units:  # a BMCU has no humidity/RFID entities: retire any retained from before.
            for topic in bmcu_dropped_topics(alias, unit):
                put(topic, "", retain=True)
        dry = self._ams_drying(alias)
        for serial, loc in self.ams_location.items():
            if loc["alias"] == alias:
                for topic, config in serial_unit_discovery(serial, loc["model"], alias, loc["letter"],
                                                           self._printer_name(alias), dry):
                    put(topic, json.dumps(config), retain=True)
                if not dry:
                    for topic in dry_control_topics(serial):
                        put(topic, "", retain=True)

    def add_alias(self, alias, name=None):
        """A printer added from the app: its entities appear without a restart."""
        self.names[alias] = name or self.names.get(alias)
        if alias not in self.aliases:
            self.aliases = self.aliases + (alias,)
        self.refresh_discovery(alias)

    def _know_ams(self, found=None, drop=()):
        """Keep the serial -> printer map (persisted) so a restart still knows which AMS configs a printer owns."""
        known = {**self.ams_known, **(found or {})}
        for s in drop:
            known.pop(s, None)
        if known != self.ams_known:
            self.ams_known = known
            if self.ams_store:
                self.ams_store[1](known)

    def _clear_configs(self, alias, forget=False):
        """Empty retained configs for everything the printer owns: its entities, lights, photo and AMS units."""
        self.last.pop(alias, None)
        self.stored.pop(alias, None)
        slots, units, _, _ = self.layout.pop(alias, ((), (), (), ()))
        lights = self.lights.pop(alias, ())
        for topic, _ in discovery(alias, self.names.get(alias), slots, units, profile=self._profile(alias),
                                       accessories=self._accessories(alias)):
            self.put(topic, "", retain=True)
        self.put(light_config_topic(alias), "", retain=True)
        for l in lights:
            self.put(light_config_topic(alias, light_slug(l[0])), "", retain=True)
        self.put(f"pygmy/{alias}/state", "", retain=True)
        self.put(f"pygmy/{alias}/photo", "", retain=True)
        owned = {**self.ams_known, **self.ams_location}
        for serial, loc in owned.items():
            if loc["alias"] != alias:
                continue
            for topic, _ in serial_unit_discovery(serial, loc["model"], alias, loc["letter"], self._printer_name(alias)):
                self.put(topic, "", retain=True)
            for topic in dry_control_topics(serial):
                self.put(topic, "", retain=True)
            self.put(f"pygmy/ams/{serial}/state", "", retain=True)
            self.ams_location.pop(serial, None)
            self.ams_disc.pop(serial, None)
            self.ams_last_state.pop(serial, None)
        if forget:  # a switched-off printer keeps its map: a restart must still clear them, a command still gets its reason
            self._know_ams(drop=[s for s, loc in owned.items() if loc["alias"] == alias])

    def remove_alias(self, alias):
        """Empty retained configs make HA drop the entities."""
        self.aliases = tuple(a for a in self.aliases if a != alias)
        self._clear_configs(alias, forget=True)
        self.names.pop(alias, None)

    def apply_share(self, alias):
        """The printer's share switch changed: off clears everything it owns, on publishes it again."""
        with self._share_lock:
            if self._shared(alias):
                self.refresh_discovery(alias)  # states and AMS units follow on the next pass
            else:
                self._clear_configs(alias)

    def _on_message(self, _client, _userdata, msg):
        # Settings are stored here, in order; only the printer action leaves the MQTT thread (it waits for the printer).
        why, command = self._prepare(msg.topic, msg.payload)
        if command is not None:
            threading.Thread(target=self._run, args=command, daemon=True).start()

    def handle(self, topic, payload):
        """Run one HA command (MQTT message or /ha/command), waiting for the printer. None when done, else why not."""
        why, command = self._prepare(topic, payload)
        return why if command is None else self._run(*command)

    def _prepare(self, topic, payload):
        """(reason, None) when refused or only a setting was stored, else (None, (alias, action, value)) to run."""
        command = parse_command(topic, payload, self.aliases)
        if command is None and topic.startswith("pygmy/ams/"):
            parts = topic.split("/")
            if len(parts) == 5 and parts[3] == "cmd":
                owner = (self.ams_location.get(parts[2]) or self.ams_known.get(parts[2]) or {}).get("alias")
                if owner and not self._shared(owner):
                    return f"{self._printer_name(owner)} is not shared with Home Assistant (Pygmy, printer Options)", None
                if parts[2] in self.ams_location:
                    command = parse_ams_command(topic, payload, self.ams_location)
                else:
                    reason = "no printer holds this AMS unit"
                    print(f"ha: comando AMS ignorato: {reason}", file=sys.stderr)
                    return reason, None
        if command is None:
            return f"unknown command topic or payload: {topic}", None
        if command[1] in ("dry_temp", "dry_hours"):
            serial, _letter, value = command[2]
            self.dry_settings(serial)["temp" if command[1] == "dry_temp" else "hours"] = value
            return None, None
        if command[1] in ("dry_start", "dry_stop"):
            alias, action, (serial, letter) = command
            setting = self.dry_settings(serial)
            command = (alias, action, {"letter": letter, **(setting if action == "dry_start" else {})})
        return None, command

    def dry_settings(self, serial):
        """The drying temperature and hours this unit last had in HA: kept here until Start."""
        return self.dry_setting.setdefault(serial, dict(DRY_DEFAULT))

    def _run(self, alias, action, value):
        try:
            self.run_action(alias, action, value, "ha-" + uuid.uuid4().hex)
            print(f"ha: {alias} {action} eseguito", file=sys.stderr)
        except Exception as err:  # Logged, never retried: a command is sent at most once.
            if type(err).__name__ == "ToolError":  # a refusal with its reason, already English (server.ha_action)
                print(f"ha: {alias} {action} refused: {err}", file=sys.stderr)
                return str(err) or type(err).__name__
            traceback.print_exc()  # anything else is a bug: HA only gets the class, the traceback stays in the log
            return f"Pygmy could not run {action}: internal error ({type(err).__name__})"
        return None

    def _serial_state(self, unit, alias, printer_name):
        """The JSON for one serial-keyed AMS unit's state topic."""
        out = {}
        h = unit.get("humidity")
        out["humidity"] = "EDCBA"[h - 1] if isinstance(h, int) and 1 <= h <= 5 else None
        # First-gen AMS sends impossible values: temp 6503.6, humidity_raw 0 (no % sensor). Drop them.
        raw_temp = unit.get("temp")
        out["temp"] = raw_temp if isinstance(raw_temp, (int, float)) and -20 <= raw_temp <= 120 else None
        raw_hum = unit.get("humidity_raw")
        out["humidity_pct"] = raw_hum if isinstance(raw_hum, (int, float)) and 1 <= raw_hum <= 100 else None
        out["dry_time"] = unit.get("dry_time")
        if unit.get("model") in DRY_MODELS:
            out["drying"] = bool(unit.get("drying"))
            out["dry_target"] = unit.get("dry_target")
            setting = self.dry_settings((unit.get("serial") or "").lower())
            out["dry_temp"], out["dry_hours"] = setting["temp"], setting["hours"]
        out["info"] = unit.get("info")
        out["printer"] = printer_name
        out["position"] = unit.get("unit")
        for slot in unit.get("slots") or []:
            pos = slot.get("slot")
            if not pos:
                continue
            key = f"slot_{pos[1]}"
            color = str(slot.get("color") or "")[:6]
            entry = {"material": slot.get("material"), "name": slot.get("name"),
                     "color": f"#{color}" if color else None, "remain": slot.get("remain"),
                     "active": bool(slot.get("active")), "empty": bool(slot.get("empty")),
                     "profile_id": slot.get("profile_id"), "position": pos}
            for k in ("nozzle_temp_min", "nozzle_temp_max", "drying_temp", "drying_hours", "state"):
                if k in slot:
                    entry[k] = slot[k]
            out[key] = entry
        return out

    def _publish_ams(self, alias, status, seen):
        """Discovery and state for the serial-keyed AMS units a printer reports right now."""
        printer_name = self._printer_name(alias)
        for unit in status.get("ams_units") or []:
            serial = (unit.get("serial") or "").strip()
            if not serial:
                continue
            s = serial.lower()
            letter, model = unit.get("unit"), unit.get("model") or "AMS"
            seen[s] = {"alias": alias, "letter": letter, "model": model}
            self._know_ams({s: seen[s]})
            if self.ams_disc.get(s) != (alias, letter, model):
                dry = self._ams_drying(alias)
                for topic, config in serial_unit_discovery(serial, model, alias, letter, printer_name, dry):
                    self.put(topic, json.dumps(config), retain=True)
                if not dry:
                    for topic in dry_control_topics(serial):
                        self.put(topic, "", retain=True)
                self._clear_old_scheme(alias, letter)
                self.ams_disc[s] = (alias, letter, model)
            state = json.dumps(self._serial_state(unit, alias, printer_name))
            if state != self.ams_last_state.get(s):
                self.put(f"pygmy/ams/{s}/state", state, retain=True)
                self.ams_last_state[s] = state

    def _forget_gone_ams(self, seen, read_ok):
        """A serial on no successfully-read printer keeps its discovery; its state says printer none, slots unchanged."""
        for s, loc in list(self.ams_location.items()):
            if s in seen:
                continue
            if loc["alias"] not in read_ok:
                continue  # that printer failed to report: not a confirmed unplug
            prev = json.loads(self.ams_last_state.get(s, "{}"))
            prev.update({"printer": "none", "position": "none"})
            state = json.dumps(prev)
            self.put(f"pygmy/ams/{s}/state", state, retain=True)
            self.ams_last_state[s] = state
        self.ams_location = {s: loc for s, loc in seen.items() if self._shared(loc["alias"])}

    def publish_states(self):
        seen = {}
        read_ok = set()
        for alias in self.aliases:
            if not self._shared(alias):
                continue
            try:
                status = self.read_status(alias)
                payload = json.dumps(flat_state(status))
            except Exception as err:
                print(f"ha: stato {alias} non letto: {err}", file=sys.stderr)
                continue
            with self._share_lock:  # a share switch that landed during the read wins: drop this printer's pass
                if not self._shared(alias):
                    continue
                read_ok.add(alias)
                self._publish_one(alias, status, payload, seen)
        with self._share_lock:
            self._forget_gone_ams(seen, read_ok)

    def _publish_one(self, alias, status, payload, seen):
        self._remember_layout(alias, status)
        self._publish_ams(alias, status, seen)
        topic = f"pygmy/{alias}/state"
        if payload == self.stored.get(alias):
            # Unchanged: only an MQTT copy that did not go out (reconnect, failed send) is sent again.
            if payload != self.last.get(alias) and self.connected() and self.put(topic, payload):
                self.last[alias] = payload
            return
        # The store always moves on, broker or not; MQTT only marks what it really sent.
        prev = json.loads(self.stored[alias]) if self.stored.get(alias) else None
        self.stored[alias] = payload
        if self.put(topic, payload):
            self.last[alias] = payload
        cur = json.loads(payload)
        minutes = self.track(alias, prev, cur)
        # ponytail: an event lost during an MQTT outage is not queued for MQTT; the HTTP ring has it.
        for kind, message in events(prev, cur, self.lang, minutes):
            if kind in ("finished", "failed"):
                self._publish_photo(alias)
            self.put(f"pygmy/{alias}/event", json.dumps(
                {"event_type": kind, "title": self.names.get(alias) or alias.upper(), "message": message}))

    def _remember_layout(self, alias, status):
        """AMS slots, units and the printer's profile decide the entities: when they change, discovery goes out again."""
        units = status.get("ams_units") or []
        plain = [u for u in units if not (u.get("serial") or "").strip()]
        learned = self._profile(alias) or {}
        layout = (tuple(slot["slot"] for unit in plain for slot in unit.get("slots") or () if slot.get("slot")),
                  tuple(unit["unit"] for unit in plain if unit.get("unit")),
                  tuple(learned.get("fans") or ()), tuple(learned.get("options") or ()))
        lights = tuple((l.get("name"), l.get("label")) for l in status.get("lights") or () if l.get("name"))
        if self.layout.get(alias) == layout and self.lights.get(alias) == lights:
            return
        # _on_connect/_add_alias publish with the layout they know (empty at first), so an alias already
        # in self.layout has entities out there that now need the AMS ones too.
        announced = alias in self.layout
        prev_units = set(self.layout.get(alias, ((), (), (), ()))[1])
        prev_lights = self.lights.get(alias, ())
        self.layout[alias] = layout
        self.lights[alias] = lights
        if announced:
            self.refresh_discovery(alias)
            for gone in prev_units - set(layout[1]):
                self._clear_old_scheme(alias, gone)  # a no-serial unit left: drop its old-scheme device
            for gone in prev_lights:
                if gone not in lights:  # a light went away: drop its retained entity
                    self.put(light_config_topic(alias, light_slug(gone[0])), "", retain=True)

    def _publish_photo(self, alias):
        """The print's last frame with the finished/failed notification; a missing photo never stops it."""
        if self.snapshot is None:
            return
        try:
            photo = self.snapshot(alias)
        except Exception as err:
            print(f"ha: foto {alias} non letta: {err}", file=sys.stderr)
            return
        if photo:
            self.put(f"pygmy/{alias}/photo", photo, retain=True)

    def track(self, alias, prev, cur, clock=time.monotonic):
        """Minutes since the bridge saw this print start, or None (e.g. it started before a restart)."""
        was, now = str((prev or {}).get("state") or "").upper(), str(cur.get("state") or "").upper()
        if now in RUNNING and was not in RUNNING and prev is not None:
            self.started[alias] = clock()
        start = self.started.get(alias)
        if now not in RUNNING:
            self.started.pop(alias, None)
        return round((clock() - start) / 60) if start is not None else None

    def tick(self):
        """One pass: the store is fed every time, whatever the broker is doing."""
        self.publish_states()

    def _publish_loop(self):
        while True:
            try:
                self.tick()
            except Exception as err:  # one bad pass must not kill the publisher thread
                print(f"ha: publish: {err}", file=sys.stderr)
            time.sleep(PUBLISH_S)
