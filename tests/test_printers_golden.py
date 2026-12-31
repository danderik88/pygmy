"""printers.json is what an installed Pygmy keeps of its printers: what the add, code, rename and remove tools write to it.

tests/data/printers_store.json is a store written before the tools moved to tools/printers.py: it must keep loading.
After a wanted change, rewrite tests/data/printers_golden.json with: python tests/test_printers_golden.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import installed, make_app, server  # noqa: E402
import go2rtc  # noqa: E402
import moonraker_link  # noqa: E402
import onboard  # noqa: E402
import printer_link  # noqa: E402

DATA = Path(__file__).resolve().parent / "data"
GOLDEN = DATA / "printers_golden.json"
STORE = DATA / "printers_store.json"

HEARD = [{"ip": "192.0.2.20", "serial": "FAKEP1S", "model": "C12", "name": "Shop"},
         {"ip": "192.0.2.21", "serial": "FAKEP2S", "model": "N7", "name": "Video"},
         {"ip": "192.0.2.22", "serial": "FAKEX1", "model": "BL-P001", "name": "Unsupported"}]
SERIALS = {"192.0.2.20": "FAKEP1S", "192.0.2.21": "FAKEP2S", "192.0.2.23": "030FAKEMINI"}
CODE, NEW_CODE, BAD_CODE, API_KEY = "Code1234", "Next5678", "Wrong999", "moonkey-abcdef"
SECRETS = (CODE, NEW_CODE, BAD_CODE, API_KEY)


class NowThread:
    """threading.Thread that runs its target at once, so what a background thread logs is seen too."""

    def __init__(self, target=None, args=(), **_kwargs):
        self.run = lambda: target(*args)

    def start(self):
        self.run()


def probe(host, code, **_kwargs):
    if code == BAD_CODE:
        raise onboard.ProbeError("wrong access code")
    return {"serial": SERIALS[host], "der": b"cert"}


def probe_moonraker(host, port, api_key=""):
    if port == 81:
        raise onboard.ProbeError("moonraker key")
    return {"hostname": "k", "limits": {"nozzle_max_c": 300.0, "bed_max_c": 110.0}, "machine": {"printable_height": "230"}}


def go2rtc_down(method, endpoint, query, *_args, **_kwargs):
    raise OSError(f"{method} {endpoint} {query} refused")  # the worst case: the error quotes the source, code included


@contextlib.contextmanager
def fake_network(state_dir):
    """An App with a state folder and no printers; nothing leaves this process."""
    app = make_app(cfg={"printers": {}, "tokens": {}, "control": True, "stream_token": "tok"})
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("PYGMY_")}, "STATE_DIRECTORY": str(state_dir)}
    with mock.patch.dict("os.environ", env, clear=True), installed(app), contextlib.ExitStack() as stack:
        for link in (printer_link.PrinterLink, moonraker_link.MoonrakerLink):
            stack.enter_context(mock.patch.object(link, "start", lambda self: None))
            stack.enter_context(mock.patch.object(link, "stop", lambda self: None))
        for name, fake in (("probe", probe), ("probe_moonraker", probe_moonraker), ("heard", lambda: list(HEARD)),
                           ("scan_moonraker", lambda prefixes: []),
                           ("moonraker_get", mock.Mock(side_effect=onboard.ProbeError("moonraker unreachable")))):
            stack.enter_context(mock.patch.object(onboard, name, fake))
        stack.enter_context(mock.patch.dict(onboard.KLIPPER_SEEN, at=None, rows=[]))
        stack.enter_context(mock.patch.object(moonraker_link.MoonrakerLink, "snapshot_url", lambda self: ""))
        stack.enter_context(mock.patch.object(go2rtc, "_request", go2rtc_down))
        stack.enter_context(mock.patch.object(go2rtc, "_SENT", {}))
        stack.enter_context(mock.patch("threading.Thread", NowThread))
        server.APP_CALL.on = True
        yield app


def call(tool, **args):
    """The reply the phone app gets, refusals included."""
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {"printer": "", **args}}}
    return server.dispatch(msg)


STEPS = [
    ("add_printer", {"name": "Shop P1S", "access_code": f" {CODE} ", "serial": "FAKEP1S", "enclosure": True}),
    ("add_printer", {"name": "Video", "access_code": CODE, "serial": "FAKEP2S"}),
    ("add_printer", {"name": "By IP", "access_code": CODE, "ip": "192.0.2.23"}),
    ("add_printer", {"name": "Other name", "access_code": CODE, "serial": "FAKEP1S"}),  # refused: already there
    ("add_printer", {"name": "X1", "access_code": CODE, "serial": "FAKEX1"}),           # refused: unsupported
    ("add_printer", {"name": "Wrong", "access_code": BAD_CODE, "ip": "192.0.2.99"}),    # refused by the printer
    ("add_printer", {"name": "Short", "access_code": CODE[:-1], "ip": "192.0.2.99"}),   # refused: not a code
    ("add_printer", {"kind": "klipper", "name": "SV08", "ip": "192.0.2.60", "model": "KLIPPER-SV08", "port": "7125",
                     "api_key": API_KEY}),
    ("add_printer", {"kind": "klipper", "name": "Generic", "ip": "192.0.2.61", "port": 80, "model": "KLIPPER-GENERIC",
                     "label": "Ender 3, modded"}),
    ("add_printer", {"kind": "klipper", "name": "Locked", "ip": "192.0.2.62", "port": 81, "model": "KLIPPER-SV08",
                     "api_key": API_KEY}),                                              # refused: wrong key
    ("identify_printer", {"ip": "192.0.2.20"}),
    ("discover_printers", {}),
    ("set_access_code", {"printer": "shopp1s", "access_code": NEW_CODE}),
    ("set_access_code", {"printer": "video", "access_code": BAD_CODE}),                 # refused by the printer
    ("set_access_code", {"printer": "sv08", "access_code": NEW_CODE}),                  # refused: Klipper
    ("set_access_code", {"printer": "nobody", "access_code": NEW_CODE}),
    ("rename_printer", {"printer": "generic", "name": "Ender", "label": ""}),
    ("rename_printer", {"printer": "video", "name": "Video è"}),
    ("list_printers", {}),
    ("camera_urls", {"printer": "video"}),
    ("remove_printer", {"printer": "byip"}),
    ("remove_printer", {"printer": "byip"}),                                            # refused: gone
    ("remove_printer", {"printer": "sv08"}),
    ("list_printers", {}),
]


def dump():
    """After each step: the reply, printers.json byte for byte, the live links and the pinned certificates."""
    out = []
    with tempfile.TemporaryDirectory() as tmp, fake_network(tmp) as app, mock.patch("sys.stderr"):
        path = Path(tmp) / "printers.json"
        for tool, args in STEPS:
            reply = call(tool, **args)
            out.append({"tool": tool, "args": args, "reply": reply,
                        "printers.json": path.read_text() if path.exists() else None,
                        "mode": oct(path.stat().st_mode & 0o777) if path.exists() else None,
                        "links": {alias: [type(link).__name__, link.host, getattr(link, "access_code", None)]
                                  for alias, link in app.links.items()},
                        "printers": dict(app.cfg["printers"]),
                        "fingerprints": sorted(p.name for p in Path(tmp).glob("fingerprints/*"))})
    return out


def text(data):
    return json.dumps(data, indent=1, ensure_ascii=False) + "\n"  # unsorted: the order is part of what is compared


class Golden(unittest.TestCase):
    maxDiff = 4000

    def test_every_step_writes_the_same_store(self):
        golden, now = json.loads(GOLDEN.read_text(encoding="utf-8")), json.loads(text(dump()))
        self.assertEqual(len(now), len(golden))
        for want, got in zip(golden, now):
            with self.subTest(tool=want["tool"], args=want["args"]):
                self.assertEqual(got, want)
        self.assertEqual(text(now), text(golden))


class InstalledStore(unittest.TestCase):
    """A Pygmy updated over an existing state folder keeps its printers."""

    def test_an_existing_store_loads_and_is_left_as_it_is(self):
        before = STORE.read_bytes()
        with tempfile.TemporaryDirectory() as tmp, fake_network(tmp) as app, mock.patch("sys.stderr"):
            path = Path(tmp) / "printers.json"
            path.write_bytes(before)
            server.start_links()
            self.assertEqual({alias: (type(link).__name__, link.host) for alias, link in app.links.items()}, {
                "shopp1s": ("PrinterLink", "192.0.2.20"), "video": ("PrinterLink", "192.0.2.21"),
                "byip": ("PrinterLink", "192.0.2.23"), "sv08": ("MoonrakerLink", "192.0.2.60"),
                "generic": ("MoonrakerLink", "192.0.2.61")})
            self.assertEqual((app.links["video"].serial, app.links["video"].access_code), ("FAKEP2S", CODE))
            self.assertEqual((app.links["sv08"].port, app.links["generic"].port), (7125, 80))
            self.assertEqual(app.cfg["printers"], {alias: f"app:{alias}" for alias in app.links})
            listed = json.loads(call("list_printers")["result"]["content"][0]["text"])
            self.assertEqual(listed["models"], {"shopp1s": "P1S", "video": "P2S", "byip": "A1 mini", "sv08": "Sovol SV08",
                                                "generic": "Ender 3, modded"})
            self.assertEqual(path.read_bytes(), before)
            self.assertFalse(call("set_access_code", printer="video", access_code=NEW_CODE)["result"]["isError"])
            old, new = json.loads(before), json.loads(path.read_text())
            old["video"]["access_code"] = NEW_CODE
            self.assertEqual(new, old)  # only what was asked for changed


class Secrets(unittest.TestCase):
    """Access codes and API keys go into printers.json and nowhere else."""

    def test_never_in_a_reply_or_a_log_line(self):
        log = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, fake_network(tmp), \
                contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
            for tool, args in STEPS:
                reply = json.dumps(call(tool, **args))
                for secret in SECRETS:
                    self.assertNotIn(secret, reply, tool)
            stored = (Path(tmp) / "printers.json").read_text()
        self.assertIn(NEW_CODE, stored)
        self.assertIn("go2rtc: PUT", log.getvalue())  # the line that would quote the camera address is there
        for secret in SECRETS:
            self.assertNotIn(secret, log.getvalue())


if __name__ == "__main__":
    steps = dump()
    GOLDEN.write_text(text(steps), encoding="utf-8")
    print(f"wrote {GOLDEN}")
