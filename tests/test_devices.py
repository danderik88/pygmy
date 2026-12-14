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

    def test_files_popup_wired(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        for needle in ('id="pfilesbtn"', 'rpc("printer_files"', 'rpc("prepare_reprint"', "Reading the files on", "limit: 20"):
            self.assertIn(needle, page)
        for gone in ('id="pfilelist"', 'id="pfilemore"', "More…", "<h2>Files</h2>", "limit: 5", "limit: 0"):
            self.assertNotIn(gone, page)
        self.assertIn('<button class="tile" id="pfilesbtn"><span class="t">Files</span><span class="val">Last 20</span></button>', page)
        self.assertNotIn('id="pfiles"', page)
        self.assertIn("fileState.busyState = active ? s.state : null", page)
        click = re.search(r'\$\("pfilesbtn"\)\.onclick = .*?\n\};\n', page, re.S).group(0)
        self.assertIn("is paused: stop the print to reprint a file", click)
        self.assertIn("is printing: wait for it to finish", click)
        self.assertLess(click.index("if (f.busyState) return toast("), click.index('$("filesheet").hidden = false'))
        self.assertEqual(len(re.findall(r"function loadFiles\(", page)), 1)  # the library's loader must not be shadowed
        self.assertIn("r.reading === true", page)
        self.assertIn("Can't read the files: the printer is not answering", page)

    def test_files_sheet_opens_on_tap_and_fetches_only_then(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        self.assertIn('id="filesheet"', page)
        self.assertIn('id="filestitle"', page)
        self.assertIn('id="filesdone"', page.split('id="filesheet"')[1].split('id="filesall"')[0])  # Done sits above the list
        self.assertIn('"Files on " + $("pname").textContent', page)
        tick = re.search(r"function filesTick\(.*?\n\}\n", page, re.S).group(0)
        self.assertNotIn("loadPrinterFiles", tick)  # no background fetch from the 2 s poll
        self.assertNotIn("rpc(", tick)
        click = re.search(r'\$\("pfilesbtn"\)\.onclick = .*?\n\};\n', page, re.S).group(0)
        self.assertIn('$("filesheet").hidden = false', click)
        self.assertIn("loadPrinterFiles()", click)
        load = re.search(r"async function loadPrinterFiles\(.*?\n\}\n", page, re.S).group(0)
        self.assertIn("!filesOpen()", load)  # guard: closed sheet, no fetch
        self.assertIn("printer !== PRINTER", load)  # stale-printer guard
        self.assertIn("if (printer === PRINTER && filesOpen()) loadPrinterFiles()", load)  # re-poll only while open
        self.assertIn("r.reading === true", load)  # a stale list served while it refreshes is asked for again
        self.assertIn("f.polls < 8", load)  # up to ~40 s: a P1S read of 144 files takes ~14 s
        self.assertIn('$("filesheet").hidden = true', tick)  # another printer or a started print closes it

    def test_files_row_asks_before_preparing_the_plate(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        conf = re.search(r"function confirmReprint\(.*?\n\}\n", page, re.S).group(0)
        self.assertIn("ask(`Print ${name} on ${pn}?`", conf)
        self.assertIn('"Print"', conf)
        self.assertNotIn("rpc(", conf)  # no server request before the answer
        self.assertLess(conf.index("ask("), conf.index("reprint(name, alias)"))
        self.assertIn('$("filesheet").hidden = true', conf)  # sheet closes once accepted
        rep = re.search(r"async function reprint\(.*?\n\}\n", page, re.S).group(0)
        self.assertIn('rpc("prepare_reprint"', rep)
        self.assertLess(rep.index("prepare_reprint"), rep.index('ask("Start this print?"'))
        self.assertLess(rep.index('ask("Start this print?"'), rep.index("confirmStart("))
        self.assertIn("askPlate({ note: e.message }, () => reprint(name, alias), alias)", rep)
        self.assertIn("toast(e.message, 12000)", rep)
        self.assertIn("b.onclick = () => confirmReprint(b.dataset.name)", page)

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_files_row_format_and_node_check(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        m = re.search(r"\nconst esc = .*?\n", page)
        r = re.search(r"\nfunction fileAgo\(.*?\n\}\nfunction fileRow\(.*?\n\}\n", page, re.S)
        self.assertTrue(m and r)
        js = m.group(0) + r.group(0) + """
const N = 1000000;
const eq = (a, b) => { if (a !== b) throw new Error(a + " != " + b); };
eq(fileAgo(N - 10, N), "just now"); eq(fileAgo(N - 600, N), "10 min ago");
eq(fileAgo(N - 3 * 3600, N), "3 h ago"); eq(fileAgo(N - 2 * 86400, N), "2 d ago");
const row = fileRow({ name: "Box <v2>.gcode.3mf", when: N - 3 * 3600, result: "ok" }, N);
if (!row.includes("3 h ago") || !row.includes("✓")) throw new Error(row);
if (!row.includes('title="Box &#60;v2&#62;.gcode.3mf"') || row.includes("<v2>")) throw new Error(row);
if (!fileRow({ name: "a", when: N, result: "failed" }, N).includes("✗")) throw new Error("fail");
const u = fileRow({ name: "a", when: N, result: null }, N);
if (u.includes("✓") || u.includes("✗")) throw new Error(u);
console.log("ok");
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "files.js"
            path.write_text(js)
            run = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True)
            self.assertEqual(run.stdout.strip(), "ok", run.stdout + run.stderr)
            for i, sc in enumerate(re.findall(r"<script>(.*?)</script>", page, re.S)):
                sp = Path(tmp) / f"s{i}.js"
                sp.write_text(sc)
                chk = subprocess.run([shutil.which("node"), "--check", str(sp)], capture_output=True, text=True)
                self.assertEqual(chk.returncode, 0, chk.stderr)

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_files_thumb_tap_opens_it_large_not_the_reprint(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        self.assertIn('<div id="bigthumb" hidden><button class="btn" id="bigthumbdone">Done</button><img id="bigthumbimg" alt=""></div>', page)
        rows = re.search(r"function paintFileRows\(.*?\n\}\n", page, re.S).group(0)
        self.assertIn('querySelectorAll("button[data-name]")', rows)  # the picture is not a reprint button
        self.assertIn("e.stopPropagation(); showBigThumb(t)", rows)
        parts = [re.search(p, page, re.S).group(0) for p in (r"\nconst esc = .*?\n", r"\nfunction fileAgo\(.*?\n\}\nfunction fileRow\(.*?\n\}\n",
                                                               r"\nfunction showBigThumb\(t\) \{.*?\n\}\n\$\(\"bigthumb\"\)\.onclick = .*?\n")]
        js = """
const els = { bigthumb: { hidden: true }, bigthumbimg: { removeAttribute(a) { delete this[a]; } } };
const $ = id => els[id];
""" + "".join(parts) + """
const row = fileRow({ name: "Box è #2.gcode.3mf", path: "cache/Box è #2.gcode.3mf", when: 0, result: null }, 0);
if (!row.startsWith('<div class="frow"><button class="fthumb" data-k=') || !row.includes('aria-label="Show Box è #2.gcode.3mf larger"')) throw new Error(row);
if (row.split("<button data-name=")[1].includes("fthumb")) throw new Error("thumb inside the reprint button: " + row);
const t = { dataset: {}, getAttribute: () => "Show Box.gcode.3mf larger" };
showBigThumb(t);
if (!els.bigthumb.hidden) throw new Error("empty square opened the viewer");
t.dataset.png = "QUJD"; showBigThumb(t);
if (els.bigthumb.hidden || els.bigthumbimg.src !== "data:image/png;base64,QUJD" || els.bigthumbimg.alt !== "Box.gcode.3mf") throw new Error("not opened");
els.bigthumb.onclick();
if (!els.bigthumb.hidden || els.bigthumbimg.src) throw new Error("not closed");
console.log("ok");
"""
        self._node(js)

    def _node(self, js):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.js"
            path.write_text(js)
            run = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True)
        self.assertEqual(run.stdout.strip(), "ok", run.stdout + run.stderr)

    def test_files_thumbs_wired(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        self.assertIn('rpc("printer_file_thumb"', page)
        rows = re.search(r"function paintFileRows\(.*?\n\}\n", page, re.S).group(0)
        self.assertIn("loadFileThumbs()", rows)
        load = re.search(r"async function loadFileThumbs\(.*?\n\}\n", page, re.S).group(0)
        self.assertIn("while (filesOpen())", load)  # stops once the sheet is closed
        self.assertIn('class="fthumb"', page)
        self.assertIn(".frows .fthumb { flex: none; width: 44px; height: 44px;", page)

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_files_thumbs_one_at_a_time_and_stop_on_close(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        m = re.search(r"\nconst fileThumbs = .*?\nasync function loadFileThumbs\(\) \{.*?\n\}\n", page, re.S)
        self.assertTrue(m)
        js = """
const mk = k => ({ dataset: { k }, style: {} });
const rows = [mk("f:7"), mk("p:/cache/a.gcode.3mf"), mk("p:/cache/b.gcode.3mf")];
const els = { filesheet: { hidden: false }, filesall: { querySelectorAll: () => rows } };
const $ = id => els[id];
const filesOpen = () => !els.filesheet.hidden;
let PRINTER = "A1", calls = [], inFlight = 0, maxFlight = 0;
async function rpc(n, a) {
  calls.push([n, a]); inFlight++; maxFlight = Math.max(maxFlight, inFlight);
  await new Promise(r => setTimeout(r, 5)); inFlight--;
  if (calls.length === 2) els.filesheet.hidden = true;  // closed while the second picture loads
  return { png: calls.length === 1 ? "QUJD" : null, note: calls.length === 1 ? null : "no picture" };
}
""" + m.group(0) + """
(async () => {
  const a = loadFileThumbs(); loadFileThumbs(); await a;
  if (maxFlight !== 1) throw "parallel requests";
  if (calls.length !== 2) throw "requests after close: " + calls.length;
  if (calls[0][1].file_id !== 7 || calls[1][1].path !== "/cache/a.gcode.3mf") throw JSON.stringify(calls);
  if (!rows[0].style.backgroundImage.includes("QUJD")) throw "not painted";
  els.filesheet.hidden = false; thumbsTried = new Set(); calls = [];
  await loadFileThumbs();
  if (calls.some(c => c[1].file_id === 7)) throw "cached picture asked again";
  if (calls.length !== 2) throw "misses not asked again on reopen: " + calls.length;
  console.log("ok");
})().catch(e => { console.log("FAIL " + e); process.exit(1); });
"""
        self._node(js)

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_spools_block_from_feed(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        parts = [re.search(p, page, re.S) for p in (r"\nconst esc = .*?\n", r"\nconst trayText = .*?\n",
                                                     r"\nfunction paintSpools\(r\) \{.*?\n\}\n", r"\nfunction checkSpools\(\) \{.*?\n\}\n",
                                                     r"\nfunction spoolChoice\(\) \{.*?\n\}\n")]
        self.assertTrue(all(parts))
        ask = re.search(r"\nfunction ask\(.*?\n\}\n", page, re.S).group(0)
        self.assertIn("paintSpools(r)", ask)
        self.assertIn("then(r.confirm_token, spoolChoice())", ask)
        self.assertIn('if (r.thumb) { $("cthumb").src = "data:image/png;base64," + r.thumb', ask)
        self.assertIn('<div id="cspools" hidden></div>', page)
        js = """
const MODELCOL = c => c || "var(--panel2)", colourName = c => c === "#FFFFFF" ? "White" : c === "#FF0000" ? "Red" : "";
let sels = [];
const els = { cspools: { hidden: true, innerHTML: "", querySelectorAll: () => sels },
  cspoolnote: { hidden: true, textContent: "" }, cyes: { disabled: false } };
const sel = (value, preset, disabled = false, need = "") => ({ value, selectedIndex: 0, options: [{ disabled }],
  dataset: { preset, need }, parentNode: { classList: { bad: false, toggle(_c, on) { this.bad = on; } } } });
const $ = id => els[id];
""" + "".join(p.group(0) for p in parts) + """
const trays = [{ slot: "A1", label: "AMS 1 slot 1", type: "PLA", color: "#FFFFFF", empty: false },
  { slot: "A3", label: "AMS 1 slot 3", type: null, color: null, empty: true },
  { slot: "A4", label: "AMS 1 slot 4", type: "PLA", color: "#FF0000", empty: false }];
const feed = [{ index: 0, type: "PLA", color: "#FFFFFF", slot: "A1", auto: "A1" }, { index: 1, type: "PLA", color: "#FF0000", slot: "A4", auto: "A4" }];
paintSpools({ feed, trays, fixed: false });
const h = els.cspools.innerHTML;
if (els.cspools.hidden || !h.startsWith("<b>Spools</b>")) throw "no block";
if ((h.match(/<select/g) || []).length !== 2) throw "one select per colour";
if (!h.includes('<option value="A3" disabled>AMS 1 slot 3 · empty</option>')) throw "empty tray: " + h;
if (!h.includes('<option value="A1" selected>PLA · White · AMS 1 slot 1 (best match)</option>')) throw "preset/best: " + h;
if (!h.includes('data-preset="A4"') || !h.includes(" →")) throw "row";
paintSpools({ feed: [{ index: 0, type: "PLA", color: null, slot: "external", auto: "external" }], trays: [], fixed: true });
if (els.cspools.innerHTML.includes("<select") || !els.cspools.innerHTML.includes("External spool")) throw "fixed";
paintSpools({});
if (!els.cspools.hidden || els.cspools.innerHTML) throw "not hidden without feed";
sels = [sel("A1", "A1"), sel("A4", "A4")];
if (spoolChoice() !== null) throw "unchanged sends slots";
sels[1].value = "A1";
if (JSON.stringify(spoolChoice()) !== '["A1","A1"]') throw "changed: " + JSON.stringify(spoolChoice());
// Other material: disabled, labelled with its material. No tray of the material: placeholder, row marked, Start off.
sels = [];
const mixed = [{ slot: "A1", label: "AMS 1 slot 1", type: "PLA", color: "#FFFFFF", empty: false },
  { slot: "A2", label: "AMS 1 slot 2", type: "PETG", color: "#FF0000", empty: false }];
paintSpools({ feed: [{ index: 0, type: "PLA", color: "#FFFFFF", slot: "A1", auto: "A1" },
                     { index: 1, type: "PLA", color: "#FF0000", slot: null, auto: null }], trays: mixed, fixed: false });
const m = els.cspools.innerHTML;
if (!m.includes('<option value="A2" disabled>AMS 1 slot 2 · PETG</option>')) throw "other material: " + m;
if (!m.includes('<option value="" disabled selected>Load PLA in the AMS</option>')) throw "placeholder: " + m;
if (!m.includes('class="cspool bad"') || !m.includes('data-need="Colour 2 needs PLA: load it in the AMS"')) throw "bad row: " + m;
sels = [sel("A1", "A1"), sel("", "", true, "Colour 2 needs PLA: load it in the AMS")];
checkSpools();
if (!els.cyes.disabled || els.cspoolnote.hidden || els.cspoolnote.textContent !== "Colour 2 needs PLA: load it in the AMS") throw "start not blocked";
if (!sels[1].parentNode.classList.bad) throw "row not marked";
sels[1] = sel("A1", "", false);
checkSpools();
if (els.cyes.disabled || !els.cspoolnote.hidden || sels[1].parentNode.classList.bad) throw "start still blocked";
if (JSON.stringify(spoolChoice()) !== '["A1","A1"]') throw "picked null-preset row not sent";
console.log("ok");
"""
        self._node(js)

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_confirm_sends_slots_only_when_changed_and_reopens_on_refusal(self):
        page = (Path(server.__file__).parent / "app.html").read_text()
        self.assertEqual(page.count('rpc("confirm_print_start"'), 1)  # every start goes through confirmStart
        for fn in (r"async function reprint\(", r"async function pnStartPrint\("):
            body = re.search(fn + r".*?\n\}\n", page, re.S).group(0)
            self.assertIn("(t, slots) => act(", body)
            self.assertIn("confirmStart({ token: t, idempotency_key: key(), printer: alias }, slots)", body)
        m = re.search(r"\nasync function confirmStart\(.*?\n\}\n", page, re.S)
        self.assertTrue(m)
        js = """
let calls = [], refuse = null, reopened = 0;
const askAgain = () => reopened++;
async function rpc(n, a) { calls.push(a); if (refuse) throw new Error(refuse); return {}; }
""" + m.group(0) + """
(async () => {
  await confirmStart({ token: "t" }, null);
  if ("slots" in calls[0]) throw "slots sent unchanged";
  await confirmStart({ token: "t" }, ["A4", "A1"]);
  if (JSON.stringify(calls[1].slots) !== '["A4","A1"]') throw "slots not sent";
  refuse = "Can't start on A1: AMS 1 slot 3 is empty";
  try { await confirmStart({ token: "t" }, ["A3"]); throw "no error"; } catch (e) { if (e.message !== refuse) throw e; }
  if (reopened !== 1) throw "sheet not back";
  refuse = "Printer offline";
  try { await confirmStart({ token: "t" }, ["A3"]); } catch (e) {}
  if (reopened !== 1) throw "reopened on another error";
  console.log("ok");
})().catch(e => { console.log("FAIL " + e); process.exit(1); });
"""
        self._node(js)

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
