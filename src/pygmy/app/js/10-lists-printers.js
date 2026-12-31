// Queue card: the jobs of the printer picked in step 2.
// Sliced requests wait here until they are printed or queued: a print can be put off for days, so nothing expires.
const remainingPlates = r => (r.plates || []).slice(r.plate_index || 0);
async function loadReady() {
  const box = $("pnready");
  let list = [];
  try { list = (await rpc("print_requests", {})).requests.filter(r => r.status === "ready" && r.file_id != null && r.id !== PN.id); } catch (e) {}
  box.hidden = !list.length;
  box.innerHTML = list.length ? `<b>Ready to print</b>` + list.map(r => {
    const n = remainingPlates(r).length, hours = Math.floor((Date.now() / 1000 - r.created) / 3600);
    const age = hours >= 48 ? `${Math.floor(hours / 24)} days ago` : hours >= 1 ? `${hours} h ago` : "just now";
    return `<div class="file"><span style="flex:1;min-width:0"><b>${esc(r.file_name || r.url || "Model")}</b>
      <span class="note">${n} plate${n === 1 ? "" : "s"} · ${age}</span></span>
      <span style="display:flex;gap:6px;flex:none"><button class="btn" data-rm="${r.id}">Remove</button><button class="btn" data-rr="${r.id}">Open</button></span></div>`;
  }).join("") : "";
}
$("pnready").onclick = async e => {
  const rm = e.target.closest("button[data-rm]");
  if (rm) {  // two taps, so a stray touch never throws a slice away
    if (rm.dataset.sure !== "1") {
      rm.dataset.sure = "1"; rm.textContent = "Sure?";
      return void setTimeout(() => { rm.dataset.sure = ""; rm.textContent = "Remove"; }, 3000);
    }
    return act(async () => {  // each "started" moves a request on by one plate; the last one closes it
      const r = (await rpc("print_requests", {})).requests.find(x => x.id === Number(rm.dataset.rm));
      for (const _ of remainingPlates(r || {})) await rpc("print_requests", { id: Number(rm.dataset.rm), status: "started" }).catch(() => {});
      await loadReady();
    }, "Removed");
  }
  const b = e.target.closest("button[data-rr]"); if (!b) return;
  let r = null;
  try { r = (await rpc("print_requests", {})).requests.find(x => x.id === Number(b.dataset.rr)); } catch (err) { return toast(err.message); }
  if (!r || r.status !== "ready") return loadReady();
  pnNewModel();  // a clean job: a running slice or an uploaded sliced file of the old one must not touch this one
  PN.id = r.id; PN.reqPrinter = PN.printer = r.printer; PN.name = r.file_name || "Model";
  PN.facts = { plates: remainingPlates(r).length, colors: [] }; PN.slots = []; PN.sliced = true; PN.fileId = null; PN.stale = false;
  pnEdit = 4; paintPrinterOptions();
  $("pnready").hidden = true;
  await pnReady({ ...r, plates: remainingPlates(r) });
};
async function loadQueue() {
  loadReady();
  const p = PN.printer || PRINTER;
  $("queuename").textContent = nameOf(p); $("pnpname").textContent = nameOf(p);
  try {
    const jobs = (await rpc("queue_list", { printer: p })).jobs;
    $("queuelist").innerHTML = jobs.length ? jobs.map((j, i) => `<div class="file"><img data-qt="${j.file_id}" alt="" hidden style="width:48px;height:48px;border-radius:8px;object-fit:contain;background:#000;flex:none;margin-right:10px"><span style="flex:1;min-width:0"><b>${i + 1}. ${esc(j.name.replace(/\.gcode\.3mf$/, ""))}</b>
      <span class="note">${j.plate ? `${esc(plateLabel(j.plate))} · ` : ""}${Math.round((j.time_s || 0) / 60)} min${j.weight_g != null ? ` · ${Math.round(j.weight_g)} g` : ""}</span></span>
      <span style="display:flex;gap:6px;flex:none"><button class="btn" data-qp="${j.file_id}">Print</button><button class="btn" data-qr="${j.id}">Remove</button></span></div>`).join("")
      : `<p class="note">No jobs queued for this printer.</p>`;
    for (const img of $("queuelist").querySelectorAll("img[data-qt]"))
      rpc("file_preview", { file_id: Number(img.dataset.qt) })
        .then(r => { if (r.png) { img.src = "data:image/png;base64," + r.png; img.hidden = false; } }).catch(() => {});
  } catch (e) { $("queuelist").innerHTML = `<p class="note">${esc(e.message)}</p>`; }
}
$("queuelist").onclick = e => {
  const b = e.target.closest("button"); if (!b) return;
  const p = PN.printer || PRINTER;
  if (b.dataset.qp) return pnStartPrint(Number(b.dataset.qp), null, p);
  if (!b.dataset.qr) return;
  const name = b.closest(".file").querySelector("b").textContent.replace(/^\d+\. /, "");
  if (confirm(`Remove ${name} from the queue?`))
    act(async () => { await rpc("queue_remove", { id: Number(b.dataset.qr) }, false); await loadQueue(); }, "Removed from the queue");
};

// Files: the sliced files in the server folder, newest first.
async function loadFiles() {
  try {
    const files = (await rpc("ready_files", {})).files;
    $("filescard").innerHTML = files.length ? files.map(f => `<div class="file" style="flex-direction:column;align-items:stretch;gap:8px">
      <span><b>${esc(f.name.replace(/\.gcode\.3mf$/, ""))}</b>
      <span class="note">${esc(f.filament)} · ${esc(f.nozzle)} mm · ${Math.round(f.time_s / 60)} min${f.weight_g != null ? ` · ${Math.round(f.weight_g)} g` : ""}${f.plate ? ` · ${esc(plateLabel(f.plate))}` : ""}</span></span>
      <div class="acts"><button class="btn" data-fp="${f.file_id}">Print</button><button class="btn" data-fq="${f.file_id}">Add to queue</button>
      <button class="btn" data-fr="${f.file_id}">Rename</button><button class="btn" data-fd="${f.file_id}">Delete</button></div></div>`).join("")
      : `<p class="note">No sliced files yet.</p>`;
  } catch (e) { toast(e.message); }
}
function showFiles() {
  $("tab-new").hidden = true; $("filesview").hidden = false;
  loadFiles(); scrollTo(0, 0);
}
$("filesbtn").onclick = showFiles;
$("filesback").onclick = () => { $("filesview").hidden = true; $("tab-new").hidden = false; scrollTo(0, 0); };
$("filescard").onclick = e => {
  const b = e.target.closest("button"); if (!b) return;
  const id = Number(b.dataset.fp || b.dataset.fq || b.dataset.fr || b.dataset.fd);
  if (b.dataset.fp) return pnStartPrint(id, null, PN.printer || PRINTER);
  if (b.dataset.fq) return act(async () => {
    await rpc("queue_add", { file_id: id, own: false, printer: PN.printer || PRINTER });
    await loadQueue();
  }, "Added to queue");
  if (b.dataset.fr) {
    const n = prompt("New name", b.closest(".file").querySelector("b").textContent);
    if (n) act(async () => { await rpc("rename_file", { file_id: id, name: n }); await loadFiles(); });
    return;
  }
  if (b.dataset.fd) {
    if (confirm("Delete this file? A queued copy goes too."))
      act(async () => { await rpc("delete_file", { file_id: id }); await loadFiles(); await loadQueue(); }, "Deleted");
  }
};
async function loadNew() {
  if (!PN.id && !PN.fileId && !PN.gcode) PN.printer = await pnDefaultPrinter();  // a fresh job starts on the printer that is free
  else if (!PN.printer) PN.printer = PRINTER;
  await loadStep2();
  await loadQueue();
  if (PN.id) pnPoll();
}
setInterval(() => { if (token && PN.id && !document.hidden && $("tab-new").offsetParent) pnPoll(); }, 3000);
$("save").onclick = async () => {
  let v = $("key").value.trim(); if (!v) return;
  if (/^\d{6}$/.test(v) && !(v = await redeem(v).catch(() => ""))) {
    $("key").value = ""; $("key").placeholder = "Code not valid or expired";
    if (token) { $("login").hidden = true; return firstLoad(); }  // a stale link on a device that already has its key
    return askToken();
  }
  token = v;
  try { localStorage.setItem("pygmy_token", token); } catch (e) {}
  $("login").hidden = true; $("key").value = "";
  ovReload();
  firstLoad();
};
// Printer picker, like Handy: tap the name, pick another printer Pygmy manages.
function selectPrinter(a) {
  if (EMBED && a !== EMBED) return;  // an embedded column never changes printer
  stopWebrtc(); camKind = null; camUrls = null;
  PRINTER = a; rememberPrinter(a);
  editSlot = null; amsSel = 0; spoolHold = null; slotHold = null;  // per-printer state of the old printer
  // The header picker switches camera and status; an open Print now job keeps its printer (changed only in Print now)
  if (!PN.id && !PN.fileId) { PN.printer = a; PN.slots = []; PN.info = null; paintPrinterOptions(); paintSteps(); loadQueue(); }
  $("pname").textContent = nameOf(a); refreshFil();
  if ($("tab-fil").offsetParent) loadFil();
  camAt = 0; $("cammsg").hidden = false; $("cam").removeAttribute("src"); powerStop(); if (info) info.power = "unknown"; paintCamOff();
  prevJob = ""; showPreview(null);
  rpc("status", {}).then(render).catch(() => {});
}
let selecting = false, picked = new Set(), FOUND = [];
// The printer list and the names Pygmy knows; run at start too, so a saved favourite opens at once.
async function syncPrinters() {
  const info = await rpcReal("list_printers").catch(() => null);
  if (!info) return;
  PRINTERS = [...(info.printers || [])];
  PUBLIC_URL = info.public_url || "";
  if (info.names) Object.assign(NAMES, info.names);  // "Alpha", not "ALPHA"
  CUSTOM = new Set(info.custom || []); KLIPPERS = new Set(info.klipper || []); Object.assign(MODELS_OF, info.models || {});
  if (!PRINTERS.includes(PRINTER)) selectPrinter(PRINTERS[0] || "");
  $("pname").textContent = nameOf(PRINTER);
}
async function showPrinters() {
  await syncPrinters();
  const rows = await Promise.all(PRINTERS.map(async a => {
    let line;
    try { line = lineOf(await rpc("status", { printer: a })); } catch (e) { line = "Not responding"; }
    const tick = selecting ? `<input type="checkbox" class="psel" data-a="${esc(a)}"${picked.has(a) ? " checked" : ""}>` : "";
    return `<div class="prow">${tick}<button class="prn" data-a="${esc(a)}"><span><b>${nameOf(a)}</b><span class="online">${line}</span></span>${a === PRINTER && !selecting ? "<i>✓</i>" : ""}</button></div>`;
  }));
  const bar = selecting
    ? `<div class="acts">${picked.size === 1 ? '<button class="btn" data-act="rename">Rename</button>' : ""}${picked.size === 1 && KLIPPERS.has([...picked][0]) ? '<button class="btn" data-act="orca">Orca profiles</button>' : ""}${picked.size === 1 && !CUSTOM.has([...picked][0]) ? '<button class="btn" data-act="code">Change access code</button>' : ""}<button class="btn stop" data-act="remove"${picked.size ? "" : " disabled"}>Remove${picked.size ? ` (${picked.size})` : ""}</button><button class="btn" data-act="done">Done</button></div><div class="acts" id="pcode"></div>`
    : `<div id="pfound"></div><div class="acts"><button class="btn primary" id="apopen">+ Add printer</button><button class="btn" id="pscan">Scan</button></div>`;
  $("plist").innerHTML = `<div style="text-align: right">${selecting ? "" : '<button class="btn" data-act="select">Select</button>'}</div>` + rows.join("") + bar;
  $("printers").hidden = !$("login").hidden;  // an unpaired device asks for its code first: the list would cover it
  // Filled after the list: discovery can take a few seconds when nothing was heard yet.
  if (!selecting) rpc("discover_printers", {}).then(r => {
    apKModels = r.klipper_models || apKModels;
    FOUND = (r.printers || []).filter(p => p.supported && !p.managed);
    if ($("pfound")) $("pfound").innerHTML = FOUND.length ? `<p class="note found-h">New printer found</p>` + FOUND.map((p, i) =>
      `<div class="prow found"><span class="prn"><span><b>${esc(foundTitle(p))}</b><span class="online">${esc(p.brand ? p.brand + " " + p.model_name : p.model_name)} · ${esc(p.ip)}</span></span></span><button class="btn primary" data-act="addfound" data-i="${i}">Add</button></div>`).join("") : "";
  }).catch(() => {});
}
$("pick").onclick = $("pnpick").onclick = showPrinters;
$("printers").onclick = async e => {
  const act = e.target.dataset.act;
  if (e.target.classList.contains("psel")) {
    e.target.checked ? picked.add(e.target.dataset.a) : picked.delete(e.target.dataset.a);
    return showPrinters();
  }
  if (act === "select" || act === "done") { selecting = act === "select"; picked = new Set(); return showPrinters(); }
  if (act === "orca") {
    const a = [...picked][0];
    const b64 = f => new Promise((ok, no) => { const r = new FileReader(); r.onload = () => ok(String(r.result).split(",")[1]); r.onerror = no; r.readAsDataURL(f); });
    const show = s => {
      $("pcode").innerHTML = `<p class="note">${s.machine ? `Slicing with your profile ${esc(s.machine)}` : "Use your own OrcaSlicer profiles: in OrcaSlicer, File → Export → Export Preset Bundle, then pick the file here."}</p>`
        + `<input type="file" id="orcafile" accept=".orca_printer,.zip">`
        + (s.machine ? `<p class="note">Pick the loaded filament in the printer's Filament tab: your Orca filaments are listed first.</p>`
          + '<button class="btn stop" data-act="orcadrop">Stop using them</button>' : "");
      $("orcafile").onchange = async () => {
        const f = $("orcafile").files[0];
        if (!f) return;
        try { show(await rpc("orca_profiles", { printer: a, bundle_b64: await b64(f) }, false)); toast("Profiles loaded"); }
        catch (e) { toast(e.message); }
      };
    };
    rpc("orca_profiles", { printer: a }).then(show).catch(e => toast(e.message));
    return;
  }
  if (act === "orcasave" || act === "orcadrop") {
    const a = [...picked][0], args = act === "orcadrop" ? { printer: a, remove: true } : { printer: a, loaded: $("orcaload").value };
    try { await rpc("orca_profiles", args, false); toast(act === "orcadrop" ? "Back to the built-in profile" : "Saved"); selecting = false; picked = new Set(); showPrinters(); }
    catch (e) { toast(e.message); }
    return;
  }
  if (act === "rename") {
    const a = [...picked][0], field = (id, ph, v) => `<input autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" data-1p-ignore data-lpignore="true" data-form-type="other" id="${id}" placeholder="${ph}" maxlength="60" value="${esc(v)}">`;
    $("pcode").innerHTML = field("rnname", "Name", nameOf(a)) + (CUSTOM.has(a) ? field("rnlabel", "What printer is it?", MODELS_OF[a] || "") : "")
      + '<button class="btn primary" data-act="setname">Save</button>';
    return;
  }
  if (act === "setname") {
    const a = [...picked][0], args = { printer: a, name: $("rnname").value.trim() };
    if ($("rnlabel")) args.label = $("rnlabel").value.trim();
    try { await rpc("rename_printer", args, false); NAMES[a] = args.name; toast("Renamed"); selecting = false; picked = new Set(); showPrinters(); }
    catch (e) { toast(e.message); }
    return;
  }
  if (act === "code") {
    $("pcode").innerHTML = `<input autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" data-1p-ignore data-lpignore="true" data-form-type="other" type="text" class="secret" maxlength="8" placeholder="Access code"><button class="btn primary" data-act="setcode">Set</button>`;
    return;
  }
  if (act === "setcode") {
    const a = [...picked][0], input = $("pcode").querySelector("input");
    try { await rpc("set_access_code", { printer: a, access_code: input.value }, false); toast("Access code changed"); selecting = false; picked = new Set(); showPrinters(); }
    catch (err) { input.value = ""; toast(err.message); }
    return;
  }
  if (act === "remove" && picked.size && confirm(`Remove ${[...picked].map(nameOf).join(", ")}?`)) {
    for (const a of picked) {
      try { await rpc("remove_printer", { printer: a }); PRINTERS = PRINTERS.filter(x => x !== a); }
      catch (err) { toast(`${nameOf(a)}: ${err.message}`); }
    }
    if (!PRINTERS.includes(PRINTER)) selectPrinter(PRINTERS[0] || "");  // first one left, or the empty state
    selecting = false; picked = new Set();
    return showPrinters();
  }
  if (selecting) return;  // rows are not switched while selecting
  if (e.target.id === "apopen") return openAdd();
  if (e.target.id === "pscan") {
    e.target.disabled = true; e.target.textContent = "Scanning…";
    try { await rpc("discover_printers", { scan: true }); } catch (err) { toast(err.message); }
    return showPrinters();
  }
  if (act === "addfound") { const p = FOUND[+e.target.dataset.i]; await openAdd(); apRow = p; apManual = false; return apFill(); }
  const row = e.target.closest(".prn");
  if (row && row.dataset.a !== PRINTER) selectPrinter(row.dataset.a);
  if (row || e.target.id === "printers") { $("printers").hidden = true; selecting = false; picked = new Set(); }
};
// Orca Cloud: one sign-in for the whole Pygmy, opened from Settings. Not tied to a printer.
$("orcasheet").onclick = async e => {
  const act = e.target.dataset.act;
  if (!act) return;
  if (act === "orcaclose") return void ($("orcasheet").hidden = true);
  if (act.startsWith("orcacloudlogin")) {
    $("orcacloud").innerHTML = `<p class="note">Preparing the sign-in, this takes up to a minute…</p>`;
    try {
      await rpc("orca_cloud", { action: "login", provider: act.split(":")[1] }, false);
      const c = await cloudWait(s => s.login_state === "link" || s.login_state === "failed", 150);
      if (!c || c.login_state === "failed") toast((c && c.login_error) || "The sign-in did not start");
    } catch (err) { toast(err.message); }
    return paintCloud();
  }
  if (act === "orcacloudpaste") {
    try {
      await rpc("orca_cloud", { action: "login_paste", url: $("orcacloudurl").value }, false);
      const c = await cloudWait(s => s.logged_in, 60);
      if (!c) toast("Signed in, but Orca has not saved your profiles yet. Open this screen again in a minute.");
    } catch (err) { toast(err.message); }
    return paintCloud();
  }
  if (act === "orcaclouddone") {
    try { await rpc("orca_cloud", { action: "login_done" }, false); } catch (err) { toast(err.message); }
    return paintCloud();
  }
  if (act === "orcacloudemailform") { cloudEmail = true; return paintCloud(); }
  if (act === "orcacloudemailback") { cloudEmail = false; return paintCloud(); }
  if (act === "orcacloudemail") {
    const email = $("orcaemail").value.trim(), password = $("orcapass").value;
    if (!email || !password) { toast("Enter your email and password"); return; }
    $("orcacloud").innerHTML = `<p class="note">Signing in, this takes up to a minute…</p>`;
    try {
      await rpc("orca_cloud", { action: "login", provider: "email", email, password }, false);
      const c = await cloudWait(s => s.logged_in || s.login_state === "failed", 120);
      if (!c || c.login_state === "failed") toast((c && c.login_error) || "The sign-in did not complete");
    } catch (err) { toast(err.message); }
    cloudEmail = false;
    return paintCloud();
  }
  if (act === "orcacloudlogout") {
    if (!confirm("Sign out of Orca Cloud? Your filaments and profiles stop updating.")) return;
    try { await rpc("orca_cloud", { action: "logout" }, false); toast("Signed out of Orca Cloud"); }
    catch (err) { toast(err.message); }
    return paintCloud();
  }
};
// Add a printer: discovery, or the IP by hand. The code goes to Pygmy once and never stays in this page.
// Stock hostnames of Klipper images say nothing about the machine: show the IP instead.
const STOCK_HOST = /^(klipper|mainsail(os)?|fluidd(pi)?|raspberrypi|pi|octopi|localhost)$/i;
const foundTitle = (p, fallback = p.ip) => (p.name && !STOCK_HOST.test(p.name)) ? p.name : fallback;
let CUSTOM = new Set(), KLIPPERS = new Set(), MODELS_OF = {};
let apRows = [], apRow = null, apManual = false, apKlipper = false, apKModels = [];
async function openAdd() {
  apRows = []; apRow = null; apManual = false;
  $("printers").hidden = true; $("addprinter").hidden = false;
  $("apform").hidden = true; $("apipstep").hidden = true; $("apbtns").hidden = false; $("apfind").hidden = false;
  $("apip").value = "";
  $("apfind").innerHTML = "<p>Looking for printers on the network…</p>";
  try {
    const found = await rpc("discover_printers", {});
    apKModels = found.klipper_models || apKModels;
    apRows = found.printers.filter(p => !p.managed);
    $("apfind").innerHTML = apRows.map((p, i) => p.supported
      ? `<button class="prn" data-i="${i}"><span><b>${esc(foundTitle(p))}</b><span class="online">${esc(p.brand ? p.brand + " " + p.model_name : p.model_name)} · ${esc(p.ip)}</span></span></button>`
      : `<button class="prn" data-i="${i}" disabled style="opacity:.4"><span><b>${esc(foundTitle(p))}</b><span class="online">${esc(p.ip)} · Not supported yet</span></span></button>`).join("")
      || "<p>No printer answered. Enter its IP.</p>";
  } catch (e) { $("apfind").innerHTML = `<p>${esc(e.message)}</p>`; }
}
function apFill() {
  $("apform").hidden = false; $("apfind").hidden = true; $("apbtns").hidden = true;
  $("apname").value = apRow ? foundTitle(apRow, "") : "";
  if (apRow) apKlipper = apRow.kind === "klipper";
  $("apform").classList.toggle("klipper", apKlipper);
  $("apmodel").textContent = apRow ? (apRow.model_name ? `${apRow.model_name} · ${apRow.ip}` : apRow.ip) : "";
  $("apkmodel").innerHTML = '<option value="">Model…</option>' + apKModels.map(m => `<option value="${esc(m.code)}">${esc(m.name)}</option>`).join("");
  $("apkmodel").value = (apRow && apRow.model) || ""; $("apkport").value = (apRow && apRow.port) || 7125; $("apkkey").value = "";
  $("apipwrap").hidden = true; $("apcode").value = ""; $("apadd").disabled = true;
  $("apencl").checked = false; $("apenclwrap").hidden = !(apManual || (apRow && apRow.model === "C11"));  // only a P1P can have the kit
  if (apKlipper) { apReady(); $("apname").focus(); } else $("apcode").focus();
}
async function apIdentify() {
  const ip = $("apip0").value.trim();
  if (!ip) return;
  $("apnext").disabled = true;
  try {
    apRow = await rpc("identify_printer", { ip }, false); apManual = true; $("apip").value = ip;
    $("apipstep").hidden = true; apFill();
  } catch (e) { toast(e.message); }
  $("apnext").disabled = false;
}
function apReady() { $("apklabelwrap").hidden = $("apkmodel").value !== "KLIPPER-GENERIC"; if (apKlipper) $("apadd").disabled = !($("apkmodel").value && (!apManual || $("apip").value.trim())); }
$("apkmodel").onchange = apReady; $("apip").oninput = apReady;
$("addprinter").onclick = e => {
  const b = e.target.closest(".prn");
  if (b && !b.disabled) { apRow = apRows[+b.dataset.i]; apManual = false; apFill(); }
  if (e.target.id === "apipbtn") { $("apipstep").hidden = false; $("apfind").hidden = true; $("apbtns").hidden = true; $("apip0").focus(); }
  if (e.target.id === "apback") { $("apipstep").hidden = true; $("apfind").hidden = false; $("apbtns").hidden = false; }
  if (e.target.id === "apnext") apIdentify();
  if (e.target.id === "apcancel") { $("apform").hidden = true; $("apbtns").hidden = false; $("apfind").hidden = false; }
  if (e.target.id === "addprinter") { $("apcode").value = ""; $("addprinter").hidden = true; }
};
$("apcode").oninput = () => { $("apadd").disabled = $("apcode").value.length !== 8; };
$("apadd").onclick = async () => {
  const name = $("apname").value.trim(), access_code = $("apcode").value, enclosure = $("apencl").checked;
  try {
    const args = apKlipper ? { kind: "klipper", name, ip: apManual ? $("apip").value.trim() : apRow.ip, model: $("apkmodel").value,
                               port: +$("apkport").value || 7125, api_key: $("apkkey").value, label: $("apklabel").value.trim() }
               : apManual ? { name, access_code, ip: $("apip").value.trim(), enclosure }
                          : { name, access_code, serial: apRow.serial, enclosure };
    const res = await rpc("add_printer", args, false);
    $("apcode").value = ""; $("apkkey").value = "";
    $("addprinter").hidden = true;
    await showPrinters();
    selectPrinter(res.printer);
    $("printers").hidden = true;
    toast(`Added ${name || nameOf(res.printer)}`);
  } catch (e) { toast(e.message); }
};
// Bottom tabs, like Handy.
document.querySelectorAll(".tabs button").forEach(b => b.onclick = () => {
  const order = ["tab-new", "main", "tab-fil", "tab-ov"], from = order.indexOf(document.querySelector(".tabs button.on").dataset.t), to = order.indexOf(b.dataset.t);
  if (to !== from) document.querySelector(b.dataset.t === "main" ? "main" : "#" + b.dataset.t).animate(
    [{ transform: `translateX(${to > from ? 100 : -100}%)` }, { transform: "none" }], { duration: 250, easing: "ease-out" });
  document.querySelectorAll(".tabs button").forEach(x => x.classList.toggle("on", x === b));
  for (const id of ["tab-new", "tab-fil", "tab-ov"]) $(id).hidden = b.dataset.t !== id;
  $("filesview").hidden = true; $("hdr").hidden = b.dataset.t === "tab-new" || b.dataset.t === "tab-ov";  // Print now has its own printer step
  document.querySelector("main").hidden = b.dataset.t !== "main";
  $("embedback").hidden = !EMBED || b.dataset.t === "main";  // no tab bar in a column: the way back
  if (b.dataset.t === "tab-fil") loadFil();
  if (b.dataset.t === "tab-new") { loadNew(); loadReady(); }
  if (b.dataset.t === "tab-ov") { stopWebrtc(); ovTick(); }
  else ovClear();  // a hidden iframe would keep polling and streaming
  scrollTo(0, 0);
});
$("pname").textContent = nameOf(PRINTER);
if (!token) askToken();
