import http.client
import json
import re
import shutil
import subprocess
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "pygmy"))
import devices  # noqa: E402
import server  # noqa: E402


def memdb():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE settings (printer TEXT, key TEXT, value TEXT, PRIMARY KEY (printer, key))")
    return db


BUILTIN = ["imac", "mini", "iphone"]


class Devices(unittest.TestCase):
    def setUp(self):
        devices.PENDING.clear()
        devices.FAILS.clear()
        devices.CACHE[0] = None

    def test_add_redeem_check(self):
        db = memdb()
        out = devices.add(db, " iPad ", BUILTIN, "https://pygmy.example.ts.net", now=100)
        self.assertRegex(out["code"], r"^\d{6}$")
        self.assertEqual(out["link"], "https://pygmy.example.ts.net/app#p=" + out["code"])
        self.assertTrue(out["qr"].startswith("data:image/svg+xml"))
        key = devices.redeem(out["code"], now=200)
        self.assertGreaterEqual(len(key), 32)
        self.assertEqual(devices.redeem(out["code"], now=300), key)  # Safari + Home Screen app
        self.assertEqual(devices.check(db, key), "iPad")
        self.assertIsNone(devices.check(db, key + "x"))
        self.assertNotIn(key, str(db.execute("SELECT value FROM settings").fetchall()))

    def test_code_expires(self):
        out = devices.add(memdb(), "iPad", BUILTIN, "https://x", now=100)
        self.assertIsNone(devices.redeem(out["code"], now=100 + devices.CODE_S + 1))

    def test_bruteforce_cancels_codes(self):
        out = devices.add(memdb(), "iPad", BUILTIN, "https://x", now=100)
        wrong = "000000" if out["code"] != "000000" else "111111"
        for _ in range(devices.MAX_FAILS):
            self.assertIsNone(devices.redeem(wrong, now=101))
        self.assertIsNone(devices.redeem(out["code"], now=102))

    def test_names(self):
        db = memdb()
        devices.add(db, "iPad", BUILTIN, "https://x", now=1)
        for bad in ("", "  ", "x" * 33, "ipad", "IPHONE", None):
            with self.assertRaises(ValueError):
                devices.add(db, bad, BUILTIN, "https://x", now=1)
        with self.assertRaises(ValueError):
            devices.add(db, "Pixel", BUILTIN, "javascript:alert(1)", now=1)

    def test_list_and_remove(self):
        db = memdb()
        code = devices.add(db, "iPad", BUILTIN, "https://x", now=1)["code"]
        key = devices.redeem(code, now=2)
        rows = devices.listing(db, BUILTIN, me="iPad")
        self.assertIn({"name": "iPad", "builtin": False, "me": True}, rows)
        self.assertIn({"name": "imac", "builtin": True, "me": False}, rows)
        with self.assertRaises(ValueError):
            devices.remove(db, "imac", BUILTIN)
        devices.remove(db, "iPad", BUILTIN)
        self.assertIsNone(devices.check(db, key))
        self.assertIsNone(devices.redeem(code, now=3))

    def test_parallel_adds_keep_every_device(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "s.db")
        sqlite3.connect(path).execute("CREATE TABLE settings (printer TEXT, key TEXT, value TEXT, PRIMARY KEY (printer, key))")
        barrier = threading.Barrier(12)

        def one(i):
            db = sqlite3.connect(path, timeout=10)
            barrier.wait()
            devices.add(db, f"d{i}", BUILTIN, "https://x")
            db.close()
        threads = [threading.Thread(target=one, args=(i,)) for i in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(devices.listing(sqlite3.connect(path), [])), 12)

    def test_unprintable_name_and_fail_reset(self):
        with self.assertRaises(ValueError):
            devices.add(memdb(), "a\nb", BUILTIN, "https://x", now=1)
        out = devices.add(memdb(), "iPad", BUILTIN, "https://x", now=1)
        for _ in range(devices.MAX_FAILS - 1):
            devices.redeem("bad", now=2)
        self.assertTrue(devices.redeem(out["code"], now=2))
        devices.redeem("bad", now=2)  # a success resets the count: this typo must not cancel the code
        self.assertTrue(devices.redeem(out["code"], now=3))


class OverHttp(unittest.TestCase):
    """The new device redeems its code at /pair, then its key opens the MCP endpoint."""

    def setUp(self):
        devices.PENDING.clear()
        devices.FAILS.clear()
        devices.CACHE[0] = None
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server.DB_PATH = str(Path(tmp.name) / "state.db")
        memdb_file = sqlite3.connect(server.DB_PATH)
        memdb_file.execute("CREATE TABLE settings (printer TEXT, key TEXT, value TEXT, PRIMARY KEY (printer, key))")
        memdb_file.close()
        self.addCleanup(lambda: setattr(server, "DB_PATH", None))
        saved = dict(server.CFG)
        self.addCleanup(lambda: (server.CFG.clear(), server.CFG.update(saved)))
        server.CFG.update(printers={}, tokens={"imac": "i" * 40})
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def post(self, path, body, token=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_address[1], timeout=5)
        conn.request("POST", path, json.dumps(body), {"Authorization": f"Bearer {token}"} if token else {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, json.loads(data) if data else None

    def call(self, name, args, token):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {"printer": "", **args}}}
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_address[1], timeout=5)
        conn.request("POST", "/", json.dumps(msg), {"Authorization": f"Bearer {token}", "X-Pygmy-App": "1"})
        out = json.loads(conn.getresponse().read())
        conn.close()
        return out["result"]

    def test_pair_then_use_then_remove(self):
        res = self.call("device_add", {"name": "iPad", "origin": "https://pygmy.x.ts.net"}, "i" * 40)
        code = json.loads(res["content"][0]["text"])["code"]
        self.assertEqual(self.post("/pair", {"code": "nope"})[0], 400)
        status, body = self.post("/pair", {"code": code})
        self.assertEqual(status, 200)
        key = body["key"]
        listed = json.loads(self.call("device_list", {}, key)["content"][0]["text"])["devices"]
        self.assertIn({"name": "iPad", "builtin": False, "me": True}, listed)
        self.call("device_remove", {"name": "iPad"}, "i" * 40)
        self.assertEqual(self.post("/", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, key)[0], 401)

    def test_name_of_a_server_agent_key_is_refused_with_a_clear_message(self):
        # The live state: 3 linked devices, the caller is one of them, and the server has the "imac" agent key.
        key = None
        for n in ("iPhone", "iPad", "Mac Mini"):
            code = json.loads(self.call("device_add", {"name": n, "origin": "https://pygmy.x.ts.net"}, "i" * 40)["content"][0]["text"])["code"]
            key = self.post("/pair", {"code": code})[1]["key"]
        res = self.call("device_add", {"name": "iMac", "origin": "https://pygmy.x.ts.net"}, key)
        self.assertTrue(res["isError"])
        self.assertEqual(json.loads(res["content"][0]["text"])["errore"],
                         "iMac is already an agent key on the server: choose another name")
        listed = json.loads(self.call("device_list", {}, key)["content"][0]["text"])["devices"]
        self.assertEqual([d["name"] for d in listed], ["imac", "iPhone", "iPad", "Mac Mini"])


class AppPage(unittest.TestCase):
    def test_app_pairs_and_lists_devices(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        for needle in ('fetch("/pair"', 'location.hash.startsWith("#p=")', 'rpc("device_add"', 'rpc("device_remove"', "devOptions()", 'OPT_BOXES.some(b => $(b).contains(document.activeElement))'):
            self.assertIn(needle, page)

    def test_ha_choice_has_three_options(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        for m in ("off", "integration", "mqtt"):
            self.assertIn(f'["{m}", ', page)
        self.assertIn('data-ham="${m}"', page)

    def test_no_old_switches(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        for needle in ("hamqtt-on", "hamqtt-announce", "h.announce", "h.on "):
            self.assertNotIn(needle, page)

    def test_allow_dialog_wired(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        self.assertIn('rpc("pair_answer"', page)
        self.assertIn("wants to connect to Pygmy", page)

    def test_allow_dialog_details_and_repeat(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        self.assertIn("It replaces the device “${r.replaces}”.", page)
        self.assertIn('rpc("pair_requests", {})', page)
        self.assertNotIn("st.pair_requests", page)
        self.assertIn("now - t.closedAt >= 30000", page)
        self.assertIn("t.done = true", page)

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_ask_pairs_behaviour_in_node(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        m = re.search(r"\nconst pairState = .*?\nfunction askPairs\(reqs\) \{.*?\n\}\n", page, re.S)
        self.assertTrue(m)
        js = """
const els = { confirm: { hidden: true }, ctitle: { textContent: "" } };
const $ = id => els[id];
let onYes = null, offNo = null, now = 0, failNext = false, calls = [], toasts = [];
Date.now = () => now;
function ask(title, r, yes, danger, then, no, onNo) { els.ctitle.textContent = title; els.confirm.hidden = false; onYes = then; offNo = onNo; }
async function rpc(n, a) { calls.push(a.allow); if (failNext) throw new Error("boom"); }
async function act(fn) { try { await fn(); } catch (e) { toasts.push(e.message); } }
""" + m.group(0) + """
const R = { id: "a", name: "HA", ip: "192.0.2.5", replaces: null };
(async () => {
  const shown = () => !els.confirm.hidden;
  askPairs([R]); if (!shown()) throw "not shown";
  els.confirm.hidden = true;                       // dismissed
  now = 1000; askPairs([R]); if (shown()) throw "shown again at once";
  now = 10000; askPairs([R]); if (shown()) throw "shown again too early";
  now = 31000; askPairs([R]); if (!shown()) throw "not shown after 30 s";
  failNext = true; await offNo();                  // Deny fails
  if (toasts[0] !== "boom") throw "reason not shown";
  els.confirm.hidden = true;
  now = 40000; askPairs([R]); if (shown()) throw "failed answer asked too early";
  now = 61000; askPairs([R]); if (!shown()) throw "failed answer not asked again";
  askPairs([]); if (shown()) throw "sheet stayed after request vanished";
  now = 200000; askPairs([R]); if (shown()) throw "vanished request came back";
  failNext = false; const B = { ...R, id: "b" };
  askPairs([B]); await offNo(); els.confirm.hidden = true;
  now = 400000; askPairs([B]); if (shown()) throw "answered request came back";
  console.log("ok");
})().catch(e => { console.log("FAIL " + e); process.exit(1); });
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pairs.js"
            path.write_text(js)
            run = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True)
        self.assertEqual(run.stdout.strip(), "ok", run.stdout + run.stderr)

    def test_png_icons(self):
        here = Path(server.__file__).parent
        srcs = [i["src"] for i in json.loads((here / "manifest.json").read_text())["icons"]]
        for n in (192, 512):
            data = (here / f"icon-{n}.png").read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(data[12:16], b"IHDR")
            self.assertEqual((int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")), (n, n))
            self.assertIn(f"/icon-{n}.png", srcs)
            self.assertIn(f"/icon-{n}.png", server.STATIC)


if __name__ == "__main__":
    unittest.main()
