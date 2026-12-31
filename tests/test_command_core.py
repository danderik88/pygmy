"""The rules every printer command obeys: confirm tokens, idempotency keys, the lock after an unknown outcome,
the temperature limits of the profile and what a direct command refuses. Each test pins one rule and its words."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import installed, make_app, server  # noqa: E402
from ftps import UploadError  # noqa: E402
from moonraker_link import MoonrakerLink  # noqa: E402
from tools import files  # noqa: E402

NOW = 1_800_000_000.0
KEY = "key-00000001"
LIMITS = {f"{heater}_{name}": {"value": value, "source": "test"} for heater, name, value in (
    ("nozzle", "max_c", 300), ("nozzle", "confirm_above_c", 250), ("bed", "max_c", 100), ("bed", "confirm_above_c", 80))}
PROFILE = {"model": "A1", "command_timeout_s": 0.02, "limits": LIMITS,
           "supports": {name: True for name in ("start", "stop", "pause", "resume")}}
JOB = {"reprint": {"name": "cube.3mf", "path": "/cube.3mf", "filaments": [], "plate": 1}}
UNKNOWN = "esito non osservato: usa recheck, nessun reinvio automatico"
LOCKED = "The last command on a1 has an unknown outcome: run recheck before sending another"
BAD_TOKEN = "Token di conferma non valido, scaduto o per un altro comando"


class Link:
    """`state` is what the printer reports; `obeys` maps an action to the changes it makes; `sent` is what reached it."""
    drops = 0
    start_reply = None

    def __init__(self, **state):
        self.state = {"connected": True, "state": "RUNNING", "hms_errors": [], "temperatures": {}, **state}
        self.obeys, self.sent, self.can_send, self.on_send = {}, [], True, lambda: None

    def snapshot(self):
        return dict(self.state)

    def _take(self, action, *what):
        self.on_send()
        if self.can_send:
            self.sent.append((action, *what))
            self.state.update(self.obeys.get(action, {}))
        return self.can_send

    def command(self, action, **params):
        return self._take(action, *([params] if params else []))

    def start_print(self, name, *feed_and_plate):
        return self._take("start", name)


class Klipper(Link, MoonrakerLink):
    pass


class CoreCase(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for alias in ("a1", "b2"):
            (tmp / f"{alias}.json").write_text(json.dumps(PROFILE))
        self.profiles, self.link, self.now = tmp, Link(), NOW
        self.app = make_app(cfg={"printers": {"a1": 1, "b2": 2}, "tokens": {}, "control": True, "profiles": str(tmp)},
                            links={"a1": self.link, "b2": Link()})
        self.enterContext(installed(self.app))
        self.enterContext(mock.patch("time.time", lambda: self.now))
        self.enterContext(mock.patch.object(files, "PF_SPAWN", lambda fn: None))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def use(self, link):
        self.link = self.app.links["a1"] = link

    def refuses(self, text, fn, *args, **kwargs):
        with self.assertRaises(server.ToolError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(str(caught.exception), text)

    def rows(self, table):
        return self.app.db.execute(f"SELECT * FROM {table}").fetchall()

    def token(self, action="stop", params=None, alias="a1"):
        reply = json.loads(server.issue_token(alias, action, {} if params is None else params, "text")[0]["text"])
        return reply["confirm_token"]

    def leave_unknown(self, action="resume", key="key-unknown", **kwargs):
        """The printer takes the command and shows no effect."""
        reply = server.execute("a1", action, {}, key, **kwargs)
        self.assertEqual(reply, {"printer": "a1", "action": action, "outcome": "unknown", "detail": UNKNOWN})
        self.link.sent.clear()


class Tokens(CoreCase):
    def test_the_reply(self):
        text = server.issue_token("a1", "stop", {}, "Stop?", photo_url="u")[0]["text"]
        self.assertEqual({**json.loads(text), "confirm_token": 0},
                         {"printer": "a1", "summary": "Stop?", "confirm_token": 0, "expires_in_s": 120, "photo_url": "u"})

    def test_used_once(self):
        token = self.token(params={"b": 1, "a": 2})
        self.assertEqual(server.consume_token(token, "a1", "stop"), {"a": 2, "b": 1})
        self.refuses(BAD_TOKEN, server.consume_token, token, "a1", "stop")

    def test_expires(self):
        token = self.token()
        self.now = NOW + 120
        self.refuses(BAD_TOKEN, server.consume_token, token, "a1", "stop")
        self.assertIsNone(server.peek_token(token, "a1", "stop"))
        self.now = NOW + 119.9
        self.assertEqual(server.peek_token(token, "a1", "stop"), {})
        self.assertEqual(server.consume_token(token, "a1", "stop"), {})

    def test_only_for_its_printer_and_action(self):
        token = self.token()
        for alias, action in (("b2", "stop"), ("a1", "start")):
            self.refuses(BAD_TOKEN, server.consume_token, token, alias, action)
            self.assertIsNone(server.peek_token(token, alias, action))
        self.assertEqual(server.consume_token(token, "a1", "stop"), {})  # a wrong try does not burn it

    def test_missing(self):
        for token in (None, 7):
            self.refuses("Token di conferma mancante", server.consume_token, token, "a1", "stop")
            self.assertIsNone(server.peek_token(token, "a1", "stop"))

    def test_peek_does_not_use_it(self):
        token = self.token(params={"x": 1})
        self.assertEqual([server.peek_token(token, "a1", "stop") for _ in range(2)], [{"x": 1}] * 2)
        self.assertEqual(server.consume_token(token, "a1", "stop"), {"x": 1})

    def test_the_database_holds_only_a_hash_and_drops_the_expired(self):
        old = self.token()
        self.assertNotIn(old, json.dumps(self.rows("tokens")))
        self.now = NOW + 120
        self.token("start")
        self.assertEqual([row[2] for row in self.rows("tokens")], ["start"])


class Idempotency(CoreCase):
    def test_the_same_key_is_not_sent_again(self):
        self.link.obeys["pause"] = {"state": "PAUSE"}
        done = {"printer": "a1", "action": "pause", "outcome": "confirmed", "detail": "osservato stato PAUSE"}
        self.assertEqual(server.execute("a1", "pause", {}, KEY), done)
        self.assertEqual(server.execute("a1", "pause", {}, KEY), {**done, "replayed": True})
        self.assertEqual(self.link.sent, [("pause",)])

    def test_an_unknown_outcome_is_replayed_too_not_resent(self):
        self.link.state["state"] = "PAUSE"
        self.leave_unknown(key=KEY)
        self.assertEqual(server.execute("a1", "resume", {}, KEY)["replayed"], True)
        self.assertEqual(self.link.sent, [])

    def test_a_confirm_is_replayed_without_its_token(self):
        self.link.obeys["stop"] = {"state": "FAILED"}
        server.execute("a1", "stop", None, KEY, token=self.token())
        self.assertEqual(server.execute("a1", "stop", None, KEY, token="used")["outcome"], "confirmed")
        self.assertEqual(len(self.link.sent), 1)

    def test_a_key_belongs_to_one_command(self):
        self.link.obeys["temperature"] = {"temperatures": {"bed_target": 50}}
        params = {"heater": "bed", "target": 50}
        server.execute("a1", "temperature", params, KEY)
        for alias, action, other in (("a1", "temperature", {**params, "target": 51}), ("a1", "pause", {}), ("b2", "temperature", params)):
            self.refuses("idempotency_key gia' usata per un comando diverso", server.execute, alias, action, other, KEY)
        self.assertEqual(len(self.link.sent), 1)

    def test_the_length_of_a_key(self):
        self.link.obeys["pause"] = {"state": "PAUSE"}
        for key in (None, 12345678, "x" * 7, "x" * 129):
            self.refuses("idempotency_key mancante: stringa di 8-128 caratteri", server.execute, "a1", "pause", {}, key)
            self.refuses("idempotency_key mancante: stringa di 8-128 caratteri", server.run_direct, "x",
                         {"printer": "a1", "idempotency_key": key}, "x", {}, None, lambda params: (True, ""))
        for key in ("x" * 8, "x" * 128):
            self.link.state["state"] = "RUNNING"
            self.assertEqual(server.execute("a1", "pause", {}, key)["outcome"], "confirmed")


class Lock(CoreCase):
    def setUp(self):
        super().setUp()
        self.link.state["state"] = "PAUSE"  # resume is possible, and changes nothing unless told to

    def test_an_unknown_outcome_locks_the_printer(self):
        self.leave_unknown()
        self.assertEqual(self.rows("locks"), [("a1", "key-unknown")])
        self.refuses(LOCKED, server.execute, "a1", "resume", {}, KEY)
        self.refuses(LOCKED, server.assert_unlocked, "a1")
        self.refuses(LOCKED, server.assert_unlocked, "a1", "start")
        self.assertEqual(self.link.sent, [])
        server.assert_unlocked("b2")  # only that printer

    def test_pause_and_stop_are_never_refused_by_the_lock(self):
        self.leave_unknown()
        self.link.state["state"] = "RUNNING"
        self.link.obeys.update(pause={"state": "PAUSE"}, stop={"state": "FAILED"})
        self.assertEqual(server.execute("a1", "pause", {}, "key-pause")["outcome"], "confirmed")
        self.app.db.execute("INSERT OR REPLACE INTO locks VALUES ('a1', 'key-unknown')")
        self.assertEqual(server.execute("a1", "stop", None, "key-stop", token=self.token())["outcome"], "confirmed")

    def test_a_confirmed_outcome_leaves_no_lock(self):
        self.link.obeys["resume"] = {"state": "RUNNING"}
        self.assertEqual(server.execute("a1", "resume", {}, KEY)["outcome"], "confirmed")
        self.assertEqual(self.rows("locks"), [])

    def test_an_effect_seen_while_disconnected_is_not_an_outcome(self):
        self.link.obeys["resume"] = {"state": "RUNNING", "connected": False}
        self.leave_unknown()

    def test_the_lock_is_written_before_sending(self):
        seen = []

        def crash():
            seen.append((self.rows("locks"), [row[4] for row in self.rows("commands")], self.app.command_lock.locked()))
            raise RuntimeError("power cut")
        self.link.on_send = crash
        self.assertRaises(RuntimeError, server.execute, "a1", "resume", {}, KEY)
        self.assertEqual(seen, [([("a1", KEY)], ["unknown"], True)])
        self.assertEqual(self.rows("locks"), [("a1", KEY)])
        self.assertFalse(self.app.command_lock.locked())

    def test_a_command_that_did_not_leave_locks_too(self):
        self.link.can_send = False
        self.leave_unknown()
        self.assertEqual(len(self.rows("locks")), 1)

    def test_recheck_releases_it_with_what_the_printer_says_now(self):
        for state, outcome in (("RUNNING", "confirmed"), ("PAUSE", "not_applied")):
            with self.subTest(state):
                self.link.state["state"] = "PAUSE"
                self.leave_unknown(key=f"key-{state}")
                self.link.state["state"] = state
                reply = json.loads(server.tool_recheck({"printer": "a1"})[0]["text"])
                self.assertEqual((reply["outcome"], reply["detail"]), (outcome, f"stato riletto: {state}"))
                self.assertEqual((self.rows("locks"), self.link.sent), ([], []))

    def test_recheck_keeps_it_while_the_printer_is_away(self):
        self.leave_unknown()
        self.link.state.update(connected=False, state="RUNNING")
        self.refuses("a1 ancora disconnessa: blocco mantenuto", server.tool_recheck, {"printer": "a1"})
        self.assertEqual(len(self.rows("locks")), 1)

    def test_klipper_settles_a_late_answer_by_itself_and_bambu_does_not(self):
        for link, released in ((Klipper(state="PAUSE"), True), (Link(state="PAUSE"), False)):
            with self.subTest(type(link).__name__):
                self.app.db.execute("DELETE FROM locks")
                self.use(link)
                self.leave_unknown(key=f"key-{released}-0")
                link.state["state"] = "RUNNING"
                if released:
                    server.assert_unlocked("a1", "start")
                else:
                    self.refuses(LOCKED, server.assert_unlocked, "a1", "start")
                self.assertEqual(self.rows("locks") == [], released)

    def test_a_start_that_never_ran_is_released_only_when_a_bambu_is_idle(self):
        for link, state, released in ((Link(), "IDLE", True), (Link(), "FAILED", True), (Link(), "PREPARE", False), (Link(), "PAUSE", False),
                                      (Klipper(), "IDLE", False)):
            with self.subTest(f"{type(link).__name__} {state}"):
                self.use(link)
                self.app.db.execute("INSERT OR REPLACE INTO commands VALUES ('key-start', 'a1', 'start', '{}', 'unknown', '')")
                self.app.db.execute("INSERT OR REPLACE INTO locks VALUES ('a1', 'key-start')")
                link.state["state"] = state
                if released:
                    server.assert_unlocked("a1", "start")
                else:
                    self.refuses(LOCKED, server.assert_unlocked, "a1", "start")

    def test_a_lock_without_its_command_still_holds(self):
        self.app.db.execute("INSERT INTO locks VALUES ('a1', 'gone')")
        self.refuses(LOCKED, server.assert_unlocked, "a1")


class Execute(CoreCase):
    def rejected(self, detail, action, params, key=KEY, **kwargs):
        reply = server.execute("a1", action, params, key, **kwargs)
        self.assertEqual(reply, {"printer": "a1", "action": action, "outcome": "rejected", "detail": detail})
        self.assertEqual((self.rows("locks"), self.link.sent), ([], []))
        self.assertEqual([row[4] for row in self.rows("commands") if row[0] == key], ["rejected"])

    def test_states_each_command_needs(self):
        for i, (action, state) in enumerate((("pause", "PAUSE"), ("resume", "RUNNING"), ("stop", "IDLE"), ("start", "RUNNING"), ("start", "PAUSE"), ("start", "PREPARE"))):
            self.link.state["state"] = state
            self.rejected(f"Not possible while the printer is {state}", action, {}, f"key-{i:05d}")

    def test_nothing_is_sent_to_a_printer_that_is_away(self):
        self.link.state["connected"] = False
        self.rejected("The printer is not connected", "pause", {})

    def test_a_fault_blocks_a_start_and_a_notice_does_not(self):
        self.link.state.update(state="IDLE", hms_errors=[{"severity": 2, "code": "0x1", "description": "Door open"}, {"severity": 3, "code": "0x2"}])
        self.rejected("The printer reports HMS errors: Door open", "start", JOB)
        self.link.state["hms_errors"] = [{"severity": 3, "code": "0x2"}, {"severity": 4, "code": "0x3"}]
        self.link.obeys["start"] = {"state": "RUNNING"}
        self.assertEqual(server.execute("a1", "start", JOB, "key-start")["outcome"], "confirmed")
        self.assertEqual(self.link.sent, [("start", "/cube.3mf")])

    def test_a_failed_upload_started_nothing(self):
        self.link.state["state"] = "IDLE"
        self.rejected("file non più presente in Pygmy: ricaricalo", "start", {"file_id": 99})
        with mock.patch.object(self.link, "start_print", side_effect=UploadError("down")):
            self.rejected("down", "start", JOB, "key-upload")

    def test_a_start_not_seen_says_what_the_printer_did(self):
        self.link.state["state"] = "IDLE"
        reply = server.execute("a1", "start", JOB, KEY)
        self.assertEqual((reply["outcome"], reply["detail"]), ("unknown", f"the printer is still IDLE: it did not start the job; {UNKNOWN}"))
        self.assertEqual(len(self.rows("locks")), 1)

    def test_commands_that_need_a_token(self):
        for action in ("start", "stop", "temperature"):
            self.refuses("token mancante o scaduto: rifai prepare_...", server.execute, "a1", action, None, KEY)
        self.refuses(BAD_TOKEN, server.execute, "a1", "stop", None, KEY, token="made up")
        self.assertEqual((self.rows("commands"), self.link.sent), ([], []))

    def test_a_lock_does_not_burn_the_token(self):
        self.app.db.execute("INSERT INTO locks VALUES ('a1', 'gone')")
        token = self.token("temperature", {"heater": "bed", "target": 90})
        self.refuses(LOCKED, server.execute, "a1", "temperature", None, KEY, token=token)
        self.assertIsNotNone(server.peek_token(token, "a1", "temperature"))

    def test_a_rejected_confirm_burns_the_token(self):
        self.link.state["state"] = "IDLE"
        token = self.token()
        self.rejected("Not possible while the printer is IDLE", "stop", None, token=token)
        self.assertIsNone(server.peek_token(token, "a1", "stop"))

    def test_the_token_carries_the_params_and_extra_is_added(self):
        self.link.obeys["temperature"] = {"temperatures": {"bed_target": 90}}
        token = self.token("temperature", {"heater": "bed", "target": 90})
        server.execute("a1", "temperature", None, KEY, token=token, extra={"note": "x"})
        self.assertEqual(self.link.sent, [("temperature", {"heater": "bed", "target": 90, "note": "x"})])

    def test_a_target_is_confirmed_within_one_degree(self):
        for shown, outcome in ((51, "confirmed"), (51.1, "unknown"), (None, "unknown"), (True, "unknown")):
            with self.subTest(shown):
                self.app.db.execute("DELETE FROM locks")
                self.link.obeys["temperature"] = {"temperatures": {"bed_target": shown}}
                params = {"heater": "bed", "target": 50 if shown is not True else 1}
                self.assertEqual(server.execute("a1", "temperature", params, f"key-shown-{shown}")["outcome"], outcome)

    def test_a_pause_that_expired_cannot_be_resumed(self):
        self.link.state.update(state="PAUSE", resume_blocked=True)
        self.refuses("Pause expired: Klipper turned off the motors and heaters, this print can't be resumed. Cancel it.",
                     server.execute, "a1", "resume", {}, KEY)

    def test_ignore_only_on_a_bambu_paused_on_an_error(self):
        text = "Nothing to ignore: the printer is not paused on an error"
        for link in (Link(state="PAUSE", print_error=0), Link(state="RUNNING", print_error=5), Klipper(state="PAUSE", print_error=5)):
            self.use(link)
            self.refuses(text, server.execute, "a1", "ignore", {}, KEY)
            self.assertEqual(link.sent, [])
        self.use(Link(state="PAUSE", print_error=5))
        self.link.obeys["ignore"] = {"state": "RUNNING"}
        self.assertEqual(server.execute("a1", "ignore", {}, KEY)["outcome"], "confirmed")

    def test_the_profile_must_say_yes(self):
        self.link.obeys["pause"] = {"state": "PAUSE"}
        for value in (False, "true", 1, None):
            (self.profiles / "a1.json").write_text(json.dumps({**PROFILE, "supports": {"pause": value}}))
            self.refuses("This printer's profile does not allow pause", server.TOOLS["pause"][0], {"printer": "a1", "idempotency_key": KEY})
        (self.profiles / "a1.json").write_text("not json")
        self.refuses("Profilo di a1 mancante o non valido: comando rifiutato", server.TOOLS["pause"][0], {"printer": "a1", "idempotency_key": KEY})
        self.assertEqual(self.link.sent, [])

    def test_an_outcome_not_confirmed_is_an_error_for_the_tool(self):
        self.link.state["state"] = "IDLE"
        self.refuses("pause su a1: rejected, Not possible while the printer is IDLE", server.TOOLS["pause"][0], {"printer": "a1", "idempotency_key": KEY})


class Temperatures(CoreCase):
    def profile(self, **limits):
        (self.profiles / "a1.json").write_text(json.dumps({**PROFILE, "limits": {**LIMITS, **limits}}))

    def test_the_limits_of_the_profile(self):
        for heater, ceiling, top in (("nozzle", 250, 300), ("bed", 80, 100)):
            for target in (0, top):
                self.assertEqual(server.check_temperature("a1", heater, target), ceiling)
            for target in (-1, top + 1):
                self.refuses(f"Temperatura fuori limite: massimo {top} gradi per {heater}", server.check_temperature, "a1", heater, target)
        self.profile(bed_max_c={"value": 60, "source": "other"})
        self.refuses("Temperatura fuori limite: massimo 60 gradi per bed", server.check_temperature, "a1", "bed", 61)

    def test_what_is_not_a_target(self):
        for target in (50.0, True, "50", None):
            self.refuses("target deve essere un intero in gradi Celsius", server.check_temperature, "a1", "bed", target)
        self.refuses("heater deve essere nozzle o bed", server.check_temperature, "a1", "hotend", 50)

    def test_a_limit_needs_a_value_and_a_source(self):
        for bad in (None, 100, {"value": 100}, {"value": 100, "source": " "}, {"value": "100", "source": "x"}, {"value": True, "source": "x"}):
            for name in ("bed_max_c", "bed_confirm_above_c"):
                self.profile(**{name: bad})
                self.refuses(f"Limite {name} senza valore o fonte nel profilo: comando rifiutato", server.check_temperature, "a1", "bed", 50)

    def test_no_profile_no_heat(self):
        (self.profiles / "a1.json").unlink()
        self.refuses("Profilo di a1 mancante o non valido: comando rifiutato", server.check_temperature, "a1", "bed", 50)

    def test_above_the_threshold_only_with_a_confirm(self):
        self.link.obeys["temperature"] = {"temperatures": {"bed_target": 80}}
        args = {"printer": "a1", "heater": "bed", "idempotency_key": KEY}
        self.refuses("Sopra la soglia del profilo: usa prepare_temperature e chiedi conferma all'utente", server.TOOLS["set_temperature"][0], {**args, "target": 81})
        self.assertEqual(self.link.sent, [])
        server.TOOLS["set_temperature"][0]({**args, "target": 80})
        self.assertEqual(self.link.sent, [("temperature", {"heater": "bed", "target": 80})])
        self.refuses("Temperatura fuori limite: massimo 100 gradi per bed", server.TOOLS["prepare_temperature"][0], {"printer": "a1", "heater": "bed", "target": 101})

    def test_the_chamber_range_comes_from_the_printer(self):
        self.refuses("This printer reports no chamber heater Pygmy can drive", server.check_temperature, "a1", "chamber", 40)
        self.link.state["chamber_heater"] = {"min": 20, "max": None}
        self.refuses("The chamber heater's range is not in the printer's config: no target is sent", server.check_temperature, "a1", "chamber", 40)
        self.link.state["chamber_heater"] = {"min": 20, "max": 65}
        for target in (0, 20, 65):
            self.assertEqual(server.check_temperature("a1", "chamber", target), 0)  # above 0 it always asks
        for target in (19, 66, -1):
            self.refuses("Chamber target out of range: the printer's config allows 20 to 65 °C (0 turns it off)", server.check_temperature, "a1", "chamber", target)
        self.refuses("The chamber target must be a whole number of °C", server.check_temperature, "a1", "chamber", 40.0)


class Direct(CoreCase):
    def direct(self, key=KEY, params=None, allowed=None, sent=True, after=None, **args):
        def send(params):
            self.assertTrue(self.app.command_lock.locked())
            self.link.sent.append(params)
            return sent, "detail"
        return json.loads(server.run_direct("tool", {"printer": "a1", "idempotency_key": key, **args}, "act", params, allowed, send, after)[0]["text"])

    def nothing_sent(self, text, **kwargs):
        self.refuses(text, self.direct, **kwargs)
        self.assertEqual((self.link.sent, self.rows("commands")), ([], []))

    def test_sent_once_per_key(self):
        done = {"printer": "a1", "action": "act", "outcome": "sent", "detail": "detail"}
        after = []
        self.assertEqual(self.direct(params={"x": 1}, after=after.append), done)
        self.assertEqual(self.direct(params={"x": 1}, after=after.append), {**done, "replayed": True})
        self.assertEqual((self.link.sent, after), ([{"x": 1}], ["a1"]))
        self.refuses("idempotency_key gia' usata per un comando diverso", self.direct, params={"x": 2})

    def test_refusals(self):
        self.nothing_sent("a1 nello stato RUNNING", params={}, allowed=("IDLE", "FINISH"))
        self.nothing_sent("a1 nello stato RUNNING", params={}, allowed=lambda state: state != "RUNNING")
        self.refuses("Unknown printer. Valid names: a1, b2", self.direct, params={}, printer="zz")
        self.link.state["connected"] = False
        self.nothing_sent("a1 non connessa: movimento rifiutato", params={})

    def test_a_locked_printer(self):
        self.app.db.execute("INSERT INTO locks VALUES ('a1', 'gone')")
        self.nothing_sent(LOCKED, params={})

    def test_the_token(self):
        self.nothing_sent("Token di conferma mancante")
        self.nothing_sent(BAD_TOKEN, token=self.token("other"))
        token = self.token("act", {"x": 1})
        self.nothing_sent("a1 nello stato RUNNING", token=token, allowed=("IDLE",))  # a refusal does not burn it
        self.direct(token=token)
        self.assertEqual(self.link.sent, [{"x": 1}])
        self.refuses(BAD_TOKEN, self.direct, key="key-second", token=token)

    def test_not_sent_is_said_and_never_retried(self):
        after = []
        self.refuses("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova", self.direct, params={}, sent=False, after=after.append)
        self.refuses("act su a1: not_sent, detail", self.direct, params={})
        self.assertEqual((len(self.link.sent), after, self.rows("locks")), (1, [], []))


if __name__ == "__main__":
    unittest.main()
