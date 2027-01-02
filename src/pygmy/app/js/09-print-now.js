// Print now: four numbered steps, a per-printer queue and the Models screen.
// The app only handles the server slicer; without it a link still goes to Orca-Cad.
let ninfo = null;
const serverSlicer = () => !!(ninfo && ninfo.slicer);
// Current job: the draft request from step 1, then the slice request in step 4.
let PN = { id: null, reqPrinter: null, facts: null, name: "", status: "", sliced: false, fileId: null, meta: null, slots: [], printer: "" };
let pnEdit = 0;  // the row whose controls are open (1 model, 2 printer and settings), 0 = none, 4 = a ready file
const STEP = n => "step" + n;
const MODELCOL = c => { const h = String(c || "").replace(/^#/, "").slice(0, 6); return /^[0-9a-f]{6}$/i.test(h) ? "#" + h : "var(--panel2)"; };
const colourSquares = cols => (cols || []).map(c => `<i class="colsq" style="background:${MODELCOL(c)}"></i>`).join("");
const spoolName = f => {
  const mat = f.subtype || f.material || "?";
  return f.material && !String(mat).toUpperCase().includes(String(f.material).toUpperCase()) ? `${f.material} ${mat}` : mat;
};
// Nearest plain name, for the spool menu (a native menu shows text only). the user 2026-11-15: names, not dots.
const COLOURS = [["Black", 0, 0, 0], ["White", 255, 255, 255], ["Grey", 128, 128, 128], ["Silver", 192, 192, 192],
  ["Red", 200, 30, 30], ["Orange", 255, 140, 0], ["Yellow", 250, 220, 0], ["Green", 40, 160, 60], ["Cyan", 0, 190, 200],
  ["Blue", 30, 80, 200], ["Purple", 130, 50, 170], ["Pink", 240, 130, 180], ["Brown", 120, 70, 30], ["Beige", 225, 200, 160]];
const colourName = c => {
  const h = MODELCOL(c); if (h[0] !== "#") return "";
  const [r, g, b] = [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
  return COLOURS.reduce((best, [n, R, G, B]) => { const d = (r - R) ** 2 + (g - G) ** 2 + (b - B) ** 2; return d < best[1] ? [n, d] : best; }, ["", Infinity])[0];
};
const spoolLabel = f => `${spoolName(f)}${colourName(f.color) ? " · " + colourName(f.color) : ""} · ${f.slot === "external" ? "External spool" : "AMS slot " + f.slot}`
  + (f.remain_pct != null ? ` · ${Math.round(f.remain_pct)}%` : "");
// A short name of the spool in a slot: "PLA Basic · Black (slot 2)".
function spoolShort(slot) {
  const f = ((PN.info && PN.info.filaments) || []).find(x => x.slot === slot);
  if (!f) return "";
  return spoolName(f) + (colourName(f.color) ? " " + colourName(f.color).toLowerCase() : "")
    + (f.slot === "external" ? "" : ` (slot ${f.slot})`);
}
function paintSteps() {
  const fromReady = pnEdit === 4;  // opened from a ready file: only the result is shown
  const hasPrinter = !!(PN.info && (PN.gcode || PN.slots.length));
  const open = { 1: pnEdit === 1, 2: pnEdit === 2 || (!!PN.facts && !hasPrinter), 3: pnEdit === 2 };  // missing data opens its own panel
  for (const n of [1, 2, 3]) {
    $(STEP(n)).hidden = fromReady || !PN.facts || (n === 3 && (!open[3] || PN.gcode));
    $(STEP(n)).querySelector(".stepbody").hidden = !open[n];
  }
  $("pnin").hidden = fromReady;
  $("s2sum").hidden = !hasPrinter;
  for (const n of [1, 2]) { const ed = document.querySelector(`[data-edit="${n}"]`); ed.textContent = pnEdit === n ? "✓" : "✎"; }
  document.querySelector('[data-edit="1"]').hidden = !!PN.gcode;  // a sliced file has no copies or colours to edit
  $("pnspools").hidden = !!PN.gcode;
  const copies = copiesNow();
  $("s1sumtext").innerHTML = PN.gcode ? esc(PN.name.replace(/\.gcode\.3mf$/i, ""))
    : PN.facts ? esc(PN.name) + " " + colourSquares(usedColors())
    + ` <span class="note">· ${copies} ${copies === 1 ? "copy" : "copies"}`
    + (PN.facts.profile ? ` · ${esc(PN.facts.profile)}` : "") + "</span>" : "";
  paintMode();
  if (hasPrinter) $("s2sumtext").textContent = [nameOf(PN.printer),
    PN.gcode ? "" : [...new Set(PN.slots.slice(0, Math.max(1, usedColors().length)))].map(spoolShort).filter(Boolean).join(" + "),
    PN.gcode ? "" : { original: "Original", standard: "Standard", custom: "Customize" }[pnMode()]].filter(Boolean).join(" · ");
  $("pnqueue").className = $("pnprint").hidden ? "btn primary" : "lnk";  // a busy printer: the queue is the action
  $("pnclear").hidden = !PN.id && !PN.fileId && !PN.name;  // a stuck project must always have a way out (the user)
  // Auto-slice does the work; the button is the way out whenever the job is complete but has no result and nothing is running
  $("pnslice").hidden = !(PN.id && PN.facts && PN.info && PN.slots.length && !PN.slots.some(s => !s))
    || !!PN.fileId || PN.running || PN.requesting;
  $("pnslice").textContent = PN.sliceFailed ? "Slice again" : "Slice";
  $("pnslice").disabled = false;
}
for (const a of document.querySelectorAll("[data-edit]"))
  a.onclick = e => {
    e.preventDefault();
    const n = Number(a.dataset.edit), closing = pnEdit === n;
    pnEdit = closing ? 0 : n; paintSteps();
    if (closing) pnAutoSlice();  // a panel just closed: slice if what the slice depends on changed
  };

// Step 2: every printer Pygmy manages; the chosen one tells us its spools, plate and nozzle.
function paintPrinterOptions() {
  const list = PN.gcode && PN.fits ? PRINTERS.filter(a => PN.fits[a] === null) : PRINTERS;  // a sliced file: only printers it fits
  $("pnprinter").innerHTML = list.map(a => `<option value="${esc(a)}"${a === PN.printer ? " selected" : ""}>${esc(nameOf(a))}</option>`).join("")
    || `<option value="${esc(PN.printer || PRINTER)}">${esc(nameOf(PN.printer || PRINTER))}</option>`;
}
async function loadPnInfo() {
  try {
    PN.info = await rpc("printer_info", { printer: PN.printer || PRINTER });
    ninfo = PN.info;
    const chosen = [...$("pnprinter").options].find(o => o.value === PN.printer);
    if (chosen && PN.info.free === false) chosen.textContent = nameOf(PN.printer) + (PN.info.power === "off" ? " — Off" : " — Busy");
  } catch (e) { PN.info = null; }
  paintP2();
  pnGcodeGate();
  pnAutoSlice();
}
// The printer to start on: the last one used if it is free, else the first free one, else the last used, else the shown one.
// printer_info is asked only for the candidates needed, last used first, so a free first pick costs one call.
async function pnDefaultPrinter(among = PRINTERS) {
  if (among.includes(PRINTER)) return PRINTER;  // one shared current printer: Print now follows the selector, a busy one just queues
  let last = ""; try { last = localStorage.getItem("pygmy_last_printer") || ""; } catch (e) {}
  if (!among.includes(last)) last = "";
  for (const a of last ? [last, ...among.filter(x => x !== last)] : among) {
    try { if ((await rpc("printer_info", { printer: a })).free === true) return a; } catch (e) {}
  }
  return last || (among.includes(PRINTER) ? PRINTER : among[0] || PRINTER);
}
const pnRememberPrinter = a => rememberPrinter(a, "pygmy_last_printer");
function paintP2() {
  const i = PN.info;
  $("pnnoams").hidden = !i || !!i.ams_present;
  $("pnplate").textContent = i ? `Plate: ${plateLabel(i.plate_type) || "not set"} · Nozzle: ${(i.nozzle || {}).diameter ?? "?"} mm` : "";
  const types = ((i || {}).choices || {}).plate_types || [];
  if (!$("pplate").options.length) $("pplate").innerHTML = types.map(t => `<option value="${esc(t)}">${esc(plateLabel(t))}</option>`).join("");
  if ($("pplate").options.length && !$("pplate").value) $("pplate").value = (i || {}).plate_type || "";
  // The user's own Orca Cloud process profiles; only a signed-in Klipper printer has any.
  const procs = ((i || {}).choices || {}).user_processes || [], curProc = $("pprocess").value;
  $("pprocessrow").hidden = !procs.length;
  $("pprocess").innerHTML = `<option value="">Standard (by quality)</option>` + procs.map(n => `<option>${esc(n)}</option>`).join("");
  $("pprocess").value = procs.includes(curProc) ? curProc : "";
  paintSpools();
  paintSteps();
}
// Only the colours the objects use get a spool (a Printables file listed 8 for a 2-colour model, the user);
// the unused ones ride on the first used spool so Orca still gets one filament per entry.
const usedIdx = () => { const u = (PN.facts || {}).used; return u && u.length ? u.map(n => n - 1) : null; };
const usedColors = () => { const c = (PN.facts || {}).colors || [], u = usedIdx(); return u ? u.map(i => c[i]).filter(Boolean) : c; };
function fillUnused() {
  const u = usedIdx(); if (!u) return;
  for (let i = 0; i < PN.slots.length; i++) if (!u.includes(i)) PN.slots[i] = PN.slots[u[0]] || PN.slots[i];
}
function paintSpools() {
  const fl = (PN.info && PN.info.filaments) || [];
  const colors = (PN.facts && PN.facts.colors) || [];
  const one = !PN.info || !PN.info.ams_present;  // no AMS: every colour on the one loaded spool
  const n = one ? 1 : Math.max(1, colors.length);
  const pool = fl.filter(f => f.profile_id);
  const pick = i => {
    const c = colors[i] ? String(colors[i]).replace(/^#/, "").slice(0, 6).toUpperCase() : "";
    return (pool.find(f => c && String(f.color || "").slice(0, 6).toUpperCase() === c) || pool[0] || {}).slot || "";
  };
  PN.slots = Array.from({ length: n }, (_, i) => {
    if (one && i > 0) return PN.slots[0] || "";
    return (fl.some(f => f.slot === PN.slots[i] && f.profile_id) ? PN.slots[i] : pick(i)) || "";
  });
  if (!one) fillUnused();
  $("pnspools").innerHTML = Array.from({ length: n }, (_, i) => {
    if (!one && usedIdx() && !usedIdx().includes(i)) return "";
    const sel = PN.slots[i] || "";
    const options = fl.map(f => `<option value="${esc(f.slot)}"${f.profile_id ? "" : " disabled"}${f.slot === sel ? " selected" : ""}>`
      + `${esc(spoolLabel(f))}${f.profile_id ? "" : " (not set)"}</option>`).join("");
    const sc = (fl.find(f => f.slot === sel) || {}).color;
    return `<div class="colrow">${colors[i] ? `<i class="colsq" style="background:${MODELCOL(colors[i])}" title="Model colour"></i>` : ""}
      <select data-slot="${i}" ${i ? `id="pnspool${i}"` : `id="pspool"`}>${options}</select>
      <i class="colsq" data-scol="${i}" style="background:${sc ? MODELCOL(sc) : "var(--panel2)"}" title="Spool colour"></i></div>`;
  }).join("");
}
$("pnspools").onchange = e => {
  const s = e.target.closest("select[data-slot]"); if (!s) return;
  const i = Number(s.dataset.slot);
  PN.slots[i] = s.value;
  fillUnused();
  const f = ((PN.info || {}).filaments || []).find(x => x.slot === s.value) || {};
  const sq = $("pnspools").querySelector(`[data-scol="${i}"]`);
  if (sq) sq.style.background = f.color ? MODELCOL(f.color) : "var(--panel2)";
  paintSteps();
};
$("pnprinter").onchange = () => {
  const v = $("pnprinter").value; selectPrinter(v);  // shared current printer: the other tabs follow
  PN.printer = v; PN.info = null; PN.slots = [];  // the panel stays open: the slice waits for it to close
  paintPrinterOptions(); paintSteps(); loadPnInfo(); loadQueue();
};
async function loadStep2() {
  try {
    const lp = await rpc("list_printers", {});
    if (lp.names) Object.assign(NAMES, lp.names);
    PRINTERS = [...(lp.printers || PRINTERS)];
    if (!PN.printer || !PRINTERS.includes(PN.printer)) {
      PN.printer = await pnDefaultPrinter();
      if (!PRINTERS.includes(PN.printer)) PN.printer = PRINTERS.includes(PRINTER) ? PRINTER : (PRINTERS[0] || "");
    }
  } catch (e) {}
  paintPrinterOptions();
  await loadPnInfo();
}

const MODE_NOTE = {
  original: "The designer's settings from the 3MF, as published",
  standard: "Pygmy's tested settings for this printer, the same as for an STL",
  custom: "Change only what you need, the rest stays as it is",
};
// Original (3MF only) keeps the designer's settings, Standard uses Pygmy's profile, Customize sends only touched fields.
function pnMode() {
  if ($("pcustom").checked) return "custom";
  return /\.3mf$/i.test(PN.name || "") && $("psettings").dataset.mode !== "standard" ? "original" : "standard";
}
function paintMode() {
  const m = pnMode();
  $("pcustomrows").hidden = m !== "custom";
  for (const [id, k] of [["pnorig", "original"], ["pnstd", "standard"], ["pncustom", "custom"]]) $(id).classList.toggle("on", m === k);
  $("pnorig").hidden = !/\.3mf$/i.test(PN.name || "");
  $("pnmodenote").textContent = MODE_NOTE[m];
}
function paintCustom() { pnStale(); paintSteps(); }
$("pnorig").onclick = () => { $("pcustom").checked = false; $("psettings").dataset.mode = "original"; paintCustom(); };
$("pnstd").onclick = () => { $("pcustom").checked = false; $("psettings").dataset.mode = "standard"; paintCustom(); };
$("pncustom").onclick = () => { $("pcustom").checked = true; paintCustom(); };
$("pplate").onchange = () => $("pplate").dataset.pick = $("pplate").value;
$("pcustomrows").addEventListener("change", e => { if (e.target.id !== "pcustom") e.target.dataset.touched = "1"; });
function printChoices(isThreeMf) {
  if (pnMode() === "original") return {};
  if (pnMode() === "standard") return isThreeMf ? { fresh: true } : { supports: "auto" };
  const t = id => $(id).dataset.touched === "1", c = {};
  if (t("psup")) c.supports = $("psup").value;
  if (t("pqual")) c.quality = $("pqual").value;
  if (t("pinfill")) c.infill = Math.min(100, Math.max(0, Math.round(Number($("pinfill").value) || 0)));
  if (t("ppat")) c.pattern = $("ppat").value;
  if (t("pwalls")) c.walls = Math.min(6, Math.max(1, Math.round(Number($("pwalls").value) || 1)));
  if (t("pplate")) c.plate = $("pplate").value;
  if (t("pprocess") && $("pprocess").value) c.process = $("pprocess").value;
  if ($("preorient").checked) c.reorient = true;
  return c;
}
const copiesNow = () => Math.min(20, Math.max(1, Math.round(Number($("pncopies").value) || 1)));

// Step 1: upload or link, then a draft request carrying the model's plates and colours.
function pnNewModel() {
  PN.id = null; PN.reqPrinter = null; PN.facts = null; PN.name = ""; PN.status = "";
  PN.sliced = false; PN.fileId = null; PN.meta = null; PN.slots = []; PN.files = null; PN.stale = false;
  PN.gcode = false; PN.fits = null;  // gcode: an uploaded .gcode.3mf, already sliced; fits: {alias: reason|null} for it
  PN.dropped = new Set(); PN.slicedKey = null; PN.running = PN.requesting = false; PN.again = false; PN.sliceFailed = false; PN.pickerFor = null;
  $("pncopies").value = 1;
  pnEdit = 1;
  $("s1file").hidden = true; $("s1status").hidden = true; $("s1cols").innerHTML = "";
  $("s1files").hidden = true; $("s1files").textContent = "";
  $("pnresult").hidden = true; $("pnsliceprog").hidden = true; $("pnwarn").hidden = true; $("pnmeta").textContent = "";
  pnPreview(null, $("pnthumb")); pnPreview(null, $("cthumb"));
  paintSteps();
}
function pnProgress(text, bad = false) {
  const el = PN.running || PN.sliced ? $("pnsliceprog") : $("s1status");
  el.hidden = !text; el.textContent = text; el.classList.toggle("bad", bad && !!text);  // a failure stands out from the progress notes
}
function pnFilePicker() {
  // Several meshes from one link: one checkbox per file, all checked (names come from the web: text only).
  const box = $("s1files"), names = (PN.facts && PN.facts.files) || null;
  box.textContent = ""; box.hidden = !names;
  PN.files = names ? names.map((_, i) => i) : null;
  for (const [i, name] of (names || []).entries()) {
    const label = document.createElement("label");
    label.className = "note";
    const tick = document.createElement("input");
    tick.type = "checkbox"; tick.checked = true; tick.dataset.i = String(i);
    label.append(tick, " ", name);
    box.append(label);
  }
}
// The plate image Orca wrote into the .gcode.3mf, shown before printing. A newer call wins over a late reply.
let pnThumb = 0;
function pnPreview(fileId, img) {
  const seq = ++pnThumb;
  img.hidden = true; img.removeAttribute("src");
  if (fileId == null) return;
  rpc("file_preview", { file_id: fileId })
    .then(r => { if (seq === pnThumb && r.png) { img.src = "data:image/png;base64," + r.png; img.hidden = false; } })
    .catch(() => {});
}
// Another file set or copy count makes the last slice stale: hide its result and let Slice run again.
function pnStale() {
  if (PN.gcode) return;  // a sliced file has no settings to go stale: changing the printer keeps the result
  pnPreview(null, $("pnthumb")); pnPreview(null, $("cthumb"));
  if (PN.fileId != null) (PN.dropped ||= new Set()).add(PN.fileId);  // the server record stays "ready": never show it again
  PN.slicedKey = null;  // no result matches the settings any more: the next panel close slices, even if they are changed back
  if (!PN.id || !PN.sliced) return;
  PN.sliced = false; PN.fileId = null; PN.meta = null; PN.stale = true;  // the poll must not re-arm it
  $("pnresult").hidden = true; $("pnsliceprog").hidden = true; $("pnwarn").hidden = true; $("pnmeta").textContent = "";
  if (PN.running) pnProgress("Slicing again with your changes…");  // its result is dropped when it ends
  paintSteps();  // re-enables Slice; #pnprint starts PN.fileId, so it cannot send the old slice
}
$("s1files").onchange = () => {
  PN.files = [...$("s1files").querySelectorAll("input:checked")].map(t => Number(t.dataset.i));
  pnStale();
};
$("pncopies").addEventListener("input", () => { pnStale(); paintSteps(); });
// Any slicing setting changed after a slice makes its result stale too: one delegated listener per step.
for (const id of ["step2", "step3"]) for (const ev of ["change", "input"]) $(id).addEventListener(ev, pnStale);
function pnModelReady() {
  PN.sliced = false; PN.stale = false;
  $("s1status").hidden = true;
  $("s1name").textContent = PN.name.replace(/\.gcode\.3mf$/, "");
  $("s1cols").innerHTML = colourSquares(usedColors());
  $("s1file").hidden = false;
  pnFilePicker();
  // Several meshes from one link: stay on step 1 so the file checkboxes are on screen.
  pnEdit = PN.facts && PN.facts.files && PN.facts.files.length > 1 ? 1 : 0;
  paintSteps();
  loadPnInfo();
  pnAutoSlice();
}
// Everything a slice depends on: a slice is worth starting only when this differs from the last one started.
function pnSliceKey() {
  return JSON.stringify({ id: PN.id, printer: PN.printer, slots: PN.slots, copies: copiesNow(), mode: pnMode(),
    choices: printChoices(/\.3mf$/i.test(PN.name || "")), files: PN.files || null, plate: pnPlate() });
}
// The one automatic slice (server load: OrcaSlicer is heavy). Only when no panel is open, the job is complete and
// the slice key changed; one slice at a time, a change meanwhile is picked up by pnPoll when the running one ends.
function pnAutoSlice() {
  if (PN.gcode && !PN.id || pnEdit !== 0) return;  // a sliced file has nothing to slice
  if (!(PN.id && PN.facts && PN.info && PN.slots.length && !PN.slots.some(s => !s))) return;
  if (PN.facts.files && !(PN.files || []).length) return;
  if ((PN.facts.plates || 1) > 1 && !pnPlate()) {  // the plate picker slices once a plate is tapped
    if (!$("tab-new").offsetParent) return;  // never pop it up over another tab: it opens when Print now is shown
    if (PN.pickerFor !== PN.id) { PN.pickerFor = PN.id; openPlatePicker(); }
    return;
  }
  if (pnSliceKey() === PN.slicedKey) return;
  if (PN.running) { PN.again = true; return; }
  if (PN.sliced) return;  // an old result (Ready to print) is not ours to redo
  $("pnslice").onclick();
}
// The app's two uploads share the key and the refusals: /model/ goes to the slicer, /upload/ stores a sliced file.
async function putFile(path, f) {
  const resp = await fetch(path, { method: "PUT", headers: { "Authorization": "Bearer " + token }, body: f });
  if (resp.status === 401) { askToken(); throw new Error("invalid key"); }
  if (resp.status === 413) throw new Error("File too big: 100 MB max");
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(en(body.errore || ""));
  return body;
}
// Bambu Studio presets: the names of the user's own filament presets, read from the files they pick.
document.addEventListener("change", async e => {
  if (e.target.id !== "studiofiles") return;
  const files = [...e.target.files]; e.target.value = "";
  if (!files.length) return;
  try {
    const r = await rpc("studio_presets", { files: await Promise.all(files.map(f => f.text())) }, false);
    toast(`${r.added} preset${r.added === 1 ? "" : "s"} added` + (r.skipped ? `, ${r.skipped} skipped (not a filament preset)` : ""));
  } catch (err) { toast(err.message); }
});

// One path for a chosen file and a stored model: upload or draft, then the same Print now steps.
async function pnModelStart(name, send) {
  if (!ninfo) await loadStep2();
  const printer = PN.printer || PRINTER;
  pnNewModel();
  pnProgress(`Uploading ${name}…`);
  try {
    const body = await send(printer);
    if (!serverSlicer()) { pnProgress(""); return toast("Sent to Orca-Cad"); }
    PN.id = body.id; PN.reqPrinter = printer; PN.facts = body.facts || { plates: 1, colors: [] }; PN.name = name;
    pnModelReady();
  } catch (e) { pnProgress(e.message); }
}
function pnUseModel(id, name) {
  return pnModelStart(name, printer => rpc("model_use", { id, printer }));
}

$("mfile").onchange = async () => {
  const f = $("mfile").files[0]; $("mfile").value = ""; if (!f) return;
  if (f.size > 100 * 1024 * 1024) return toast("File too big: 100 MB max");
  if (/\.gcode\.3mf$/i.test(f.name)) {  // already sliced: stays in Print now, only on a printer it fits
    try {
      await pnSliced(await putFile(`/upload/${encodeURIComponent(f.name)}`, f));
      toast(`Sliced file added: ${f.name}`);
    } catch (e) { toast(e.message, 12000); }
    return;
  }
  return pnModelStart(f.name, printer => {
    const draft = serverSlicer() ? "?draft=1" : "";
    return putFile(`/model/${encodeURIComponent(printer)}/${encodeURIComponent(f.name)}${draft}`, f);
  });
};
// iOS ignores user-scalable=no in Safari: block the pinch gesture itself.
document.addEventListener("gesturestart", e => e.preventDefault());
const asked = new Set();
function answer(r) {
  // A plate question gets the plate list; anything else stays free text.
  if (/plate/i.test(r.note || "")) return askPlate(r);
  // ponytail: native prompt() is the popup; a styled sheet only if it gets in the way.
  const text = prompt(`Orca-Cad needs you${r.note ? ":\n" + r.note : ""}`, "");
  if (text && text.trim()) act(() => rpc("reply_request", { request_id: r.id, reply: text.trim() }), "Sent to Orca-Cad");
}
let plateThen = null;  // what to do once a plate is picked outside an Orca-Cad request (the Print button)
async function askPlate(r, then = null, printer = "") {
  plateThen = then; $("platepick").dataset.printer = printer;
  let types = [];
  try { types = (await rpc("printer_info", printer ? { printer } : {})).choices.plate_types || []; } catch (e) {}
  $("ppnote").textContent = r.note || "";
  $("ppopts").innerHTML = types.map(t => `<button class="opt" data-plate="${esc(t)}">${esc(plateLabel(t))}</button>`).join("");
  $("platepick").dataset.rid = r.id || "";
  $("platepick").hidden = false;
}
$("platepick").onclick = e => {
  const plate = e.target.dataset.plate, rid = Number($("platepick").dataset.rid), printer = $("platepick").dataset.printer;
  if (e.target.id === "platepick" || e.target.id === "ppclose") { $("platepick").hidden = true; plateThen = null; return; }
  if (!plate) return;
  $("platepick").hidden = true;
  const then = plateThen; plateThen = null;
  // Same as the Filament tab, then the request goes back to Orca-Cad, or the print the person just tried carries on.
  act(async () => {
    await rpc("set_plate", printer ? { plate, printer } : { plate });
    if (rid) await rpc("reply_request", { request_id: rid, reply: `Plate set: ${plate}` });
    if (then) await then();
  }, `Plate: ${plateLabel(plate) || plate}`);
};
// A blocked request still needs the user: ask once for each new question.
function offerAnswer(q) {
  const b = q.find(r => r.status === "blocked" && !asked.has(r.id + ":" + r.note));
  if (b && !document.hidden) { asked.add(b.id + ":" + b.note); answer(b); }
}
async function watchRequests() {
  if (!EMBED && token && !document.hidden && $("confirm").hidden && $("dev").hidden) {
    try { offerAnswer((await rpc("print_requests", {})).requests); } catch (e) {}
  }
  setTimeout(watchRequests, 5000);
}
watchRequests();

// Step 4: slice, then print or queue. Nothing ever starts by itself.
function pnWarnings(meta) {
  const w = [];
  const pt = (PN.info || {}).plate_type;
  if (meta && meta.plate && pt && meta.plate !== pt) w.push(`Plate in the printer: ${plateLabel(pt)}, this file expects ${plateLabel(meta.plate)}`);
  for (const slot of new Set(PN.slots)) {
    const f = ((PN.info || {}).filaments || []).find(x => x.slot === slot);
    if (f && f.grams_remaining != null && meta && meta.weight_g != null && meta.weight_g > f.grams_remaining)
      w.push(`Spool ${slot} may run out`);
  }
  return w;
}
async function pnReady(r) {
  PN.sliced = true; PN.fileId = r.file_id;
  if ((r.plates || []).length > 1) return pnReadyMany(r);  // the model came out as several plates: list them all
  $("pnplates").hidden = true; $("pnacts").hidden = false;
  pnPreview(PN.fileId, $("pnthumb"));
  try { PN.meta = (await rpc("ready_files", {})).files.find(f => f.file_id === r.file_id) || null; } catch (e) { PN.meta = null; }
  try { PN.info = await rpc("printer_info", { printer: PN.printer }); ninfo = PN.info; } catch (e) {}
  const m = PN.meta;
  $("pnsliceprog").hidden = true;
  $("pnmeta").textContent = m
    ? `${Math.round(m.time_s / 60)} min${m.weight_g != null ? ` · ${Math.round(m.weight_g)} g` : ""}${m.plate ? ` · ${plateLabel(m.plate)}` : ""}` : "";
  pnWarnPaint();
  $("pnresult").hidden = false;
  pnBusyPaint();
  pnGcodeGate();
  paintSteps();
}
function pnWarnPaint() {
  const w = pnWarnings(PN.meta);
  $("pnwarn").hidden = !w.length; $("pnwarn").textContent = w.join(" ");
}
function pnBusyPaint() {
  const off = !!(PN.info && PN.info.power === "off");
  const busy = off || !!(PN.info && PN.info.free === false);
  $("pnacts").hidden = false;
  $("pnprint").hidden = busy;
  $("pnbusy").hidden = !busy;
  $("pnpoweron").hidden = !(off && powerAcc());
  if (off) { $("pnbusy").textContent = "Printer off. Turn it on to print, or add this job to its queue."; return; }
  $("pnbusy").textContent = PN.info && PN.info.not_free_reason
    ? `Can't start now: ${PN.info.not_free_reason.replace(/^./, (c) => c.toLowerCase())}. You can add this job to its queue.`
    : "The printer is busy: add this job to its queue.";
}
$("pnpoweron").onclick = () => { const a = powerAcc(); if (a && confirm(`Turn on ${nameOf(PN.printer || PRINTER)}?`)) powerOn(a.id); };
// A sliced file prints only where it was sliced for: with no matching printer there is no PRINT and no queue.
function pnGcodeGate() {
  if (!PN.gcode || PN.id || !PN.fits || PN.fileId == null) return;  // only an uploaded sliced file, never a request
  if (PN.fits[PN.printer] === null) { pnWarnPaint(); return pnBusyPaint(); }  // the chosen printer fits: its warnings and busy state, same result
  const ok = PRINTERS.filter(a => PN.fits[a] === null);
  if (ok.length) {  // the chosen printer does not fit but another does: never leave PRINT/queue up, move to the default fitting one
    $("pnacts").hidden = true; $("pnbusy").hidden = true;
    pnDefaultPrinter(ok).then(a => { PN.printer = a; PN.info = null; paintPrinterOptions(); return loadPnInfo(); });
    return;
  }
  $("pnacts").hidden = true; $("pnbusy").hidden = true; $("pnprint").hidden = true;
  $("pnwarn").hidden = false;
  const off = PRINTERS.filter(a => PN.fits[a] === "unknown").length;  // offline or not answering: not checked
  $("pnwarn").textContent = `Sliced for ${PN.model} with a ${PN.nozzle} mm nozzle: `
    + (off ? `none of your online printers matches (${off} offline).` : "none of your printers matches.");
}
// A .gcode.3mf stays in Print now: asked once per printer (server load), then only fitting printers are offered.
async function pnSliced(file) {
  pnNewModel();  // before the first await: loadNew must see a sliced-file job and leave PN.printer alone
  PN.gcode = true; PN.name = file.name; PN.model = file.model; PN.nozzle = file.nozzle;
  if (!ninfo) await loadStep2();
  PN.facts = { plates: 1, colors: [] };
  pnEdit = 0;
  const fits = {};
  await Promise.all(PRINTERS.map(async alias => {
    try { fits[alias] = (await rpc("printer_info", { printer: alias, file_id: file.file_id })).fits ?? null; }
    catch (e) { fits[alias] = "unknown"; }
  }));
  PN.fits = fits;
  const ok = PRINTERS.filter(a => fits[a] === null);
  PN.printer = ok.length ? await pnDefaultPrinter(ok) : (PN.printer || PRINTER);
  PN.info = null; paintPrinterOptions();
  await loadPnInfo();
  PN.sliced = true; PN.fileId = file.file_id;
  await pnReady({ file_id: file.file_id });
  loadQueue();
}
// Several plates (a bundle that does not fit one plate, or a multi-plate project sliced whole): one row each.
async function pnReadyMany(r) {
  PN.plateIds = r.plates.slice(); PN.allPlates = r.plates.slice();
  try { PN.plateMeta = (await rpc("ready_files", {})).files; } catch (e) { PN.plateMeta = []; }
  try { PN.info = await rpc("printer_info", { printer: PN.printer }); ninfo = PN.info; } catch (e) {}
  PN.busy = !!(PN.info && PN.info.free === false);
  $("pnsliceprog").hidden = true; $("pnwarn").hidden = true; $("pnresult").hidden = false;
  $("pnbusy").hidden = !PN.busy;
  $("pnbusy").textContent = PN.info && PN.info.not_free_reason
    ? `Can't start now: ${PN.info.not_free_reason.replace(/^./, (c) => c.toLowerCase())}. You can add this job to its queue.`
    : "The printer is busy: add this job to its queue.";
  $("pnthumb").hidden = true; $("pnmeta").textContent = ""; $("pnacts").hidden = true;
  paintPlates(); paintSteps();
}
function paintPlates() {
  const root = $("pnplates"), meta = PN.plateMeta || [];
  root.hidden = false;
  root.innerHTML = PN.plateIds.map(id => {
    const m = meta.find(f => f.file_id === id) || {};
    return `<div class="file"><img data-qt="${id}" alt="" hidden style="width:64px;height:64px;border-radius:8px;object-fit:contain;background:#000;flex:none;margin-right:10px">
      <span style="flex:1;min-width:0"><b>Plate ${PN.allPlates.indexOf(id) + 1} of ${PN.allPlates.length}</b>
      <span class="note">${Math.round((m.time_s || 0) / 60)} min${m.weight_g != null ? ` · ${Math.round(m.weight_g)} g` : ""}</span></span>
      <span style="display:flex;gap:6px;flex:none">${PN.busy ? "" : `<button class="btn" data-pp="${id}">Print</button>`}<button class="btn" data-pq="${id}">Queue</button></span></div>`;
  }).join("") + (PN.plateIds.length > 1 ? `<button class="btn primary" data-pall="1" style="margin-top:8px;width:100%">Add all to queue</button>` : "");
  for (const img of root.querySelectorAll("img[data-qt]"))
    rpc("file_preview", { file_id: Number(img.dataset.qt) })
      .then(r => { if (r.png) { img.src = "data:image/png;base64," + r.png; img.hidden = false; } }).catch(() => {});
}
$("pnplates").onclick = e => {
  const b = e.target.closest("button"); if (!b) return;
  const printer = PN.printer || PRINTER;
  if (b.dataset.pp) {  // the plates left over go to the queue behind it, in order
    const id = Number(b.dataset.pp);
    return pnStartPrint(id, null, printer, PN.plateIds.filter(x => x !== id));
  }
  const ids = b.dataset.pall ? PN.plateIds.slice() : [Number(b.dataset.pq)];
  act(async () => {
    for (const id of ids) await rpc("queue_add", { file_id: id, own: true, printer });
    pnRememberPrinter(printer);
    PN.plateIds = PN.plateIds.filter(id => !ids.includes(id));
    if (PN.plateIds.length) { paintPlates(); return loadQueue(); }
    // Every plate is queued: close the request (each "started" moves a multi-plate request on by one plate)
    for (const _ of PN.allPlates) await rpc("print_requests", { id: PN.id, status: "started" }).catch(() => {});
    pnReset();
  }, "Added to the queue");
};
async function pnApply(r) {
  PN.status = r.status;
  if (r.status === "draft") {
    if (!PN.facts) {
      PN.facts = r.facts || { plates: 1, colors: [] };
      PN.name = r.file_name || r.url || "Model";
      pnModelReady();
    }
  } else if (r.status === "blocked") {
    pnProgress("Needs you: " + enNote(r.note || "Needs your answer"));
    offerAnswer([r]);
  } else if (r.status === "pending" || r.status === "working") {
    pnProgress(PN.running && PN.slicedKey !== pnSliceKey() ? "Slicing again with your changes…"
      : PN.running || PN.sliced ? "Slicing…" : "Fetching…");
  } else if (r.status === "ready" && r.file_id != null && (PN.running || !PN.stale) && !(PN.dropped && PN.dropped.has(r.file_id))) {
    const ended = PN.running, again = PN.again;
    PN.running = false; PN.again = false;
    // The settings changed while it ran: this result is for an old key, drop it and slice the new one
    if (ended && (PN.stale || PN.slicedKey !== pnSliceKey())) {
      (PN.dropped ||= new Set()).add(r.file_id);  // the next poll sees the same "ready" record: ignore it
      PN.sliced = false; PN.fileId = null; PN.stale = false; $("pnsliceprog").hidden = true; paintSteps();
      pnAutoSlice();
      return;
    }
    if (PN.fileId !== r.file_id) await pnReady(r);
    else paintSteps();
  } else if (r.status === "failed") {
    $("pnresult").hidden = true;
    const again = PN.again;
    PN.running = false; PN.again = false;
    PN.sliced = !!PN.facts;  // a fetch that failed speaks in step 1, a slice in step 4
    PN.sliceFailed = !!PN.facts;  // shows "Slice again"
    pnProgress(enNote(r.note || "Slicing failed"), true);
    paintSteps();
    if (again) pnAutoSlice();
  }
}
async function pnPoll() {
  if (!PN.id || !PN.reqPrinter || PN.requesting) return;
  try {
    const q = (await rpc("print_requests", { printer: PN.reqPrinter })).requests;
    const r = q.find(x => x.id === PN.id);
    if (r && !PN.requesting) await pnApply(r);  // while slice_request is out, the record is still the previous one
  } catch (e) {}
}
// Multi-plate project (the user 2026-11-15): a sheet with each plate's thumbnail and a short description.
const pnPlate = () => PN.plateFor === PN.id ? PN.plateNo : null;
function openPlatePicker() {
  const info = PN.facts.plate_info || Array.from({ length: PN.facts.plates }, (_, i) => ({ n: i + 1, objects: [], colors: [] }));
  $("platecards").innerHTML = info.map(p => `<button class="platecard" data-n="${p.n}"><img alt="" data-thumb="${p.n}">`
    + `<span><b>Plate ${p.n}${p.name ? " · " + esc(p.name) : ""}</b>`
    + `<span class="note">${esc((p.objects || []).join(", ") || "No objects listed")}</span>`
    + `<span class="note">${(p.colors || []).map(c => `<i class="colsq" style="background:${esc(c)}"></i> ${esc(colourName(c))}`).join(" ")}</span>`
    + `</span></button>`).join("");
  for (const b of $("platecards").querySelectorAll(".platecard")) b.onclick = () => {
    PN.plateNo = Number(b.dataset.n); PN.plateFor = PN.id;
    $("platesheet").hidden = true; toast(`Plate ${PN.plateNo}`);
    $("pnslice").onclick();
  };
  for (const img of $("platecards").querySelectorAll("img[data-thumb]"))
    rpc("plate_preview", { id: PN.id, plate: Number(img.dataset.thumb) })
      .then(r => { if (r.png) img.src = "data:image/png;base64," + r.png; }).catch(() => {});
  $("platesheet").hidden = false;
}
$("pnslice").onclick = async () => {
  if (PN.running || PN.requesting) return;
  if (!PN.id || !PN.facts) return toast("Add a model first");
  if ((PN.facts.plates || 1) > 1 && !pnPlate()) return openPlatePicker();
  if (PN.facts.files && !(PN.files || []).length) return toast("Pick at least one file");
  if (!PN.info || PN.slots.some(s => !s)) return toast("Pick a spool for every colour");
  PN.slicedKey = pnSliceKey(); PN.running = PN.requesting = true; PN.again = false; PN.sliceFailed = false;  // before the await: one slice at a time
  try {
    // One slot per model colour; a printer without AMS sends its one spool for every colour.
    const ncol = Math.max(1, ((PN.facts || {}).colors || []).length);
    const slots = Array.from({ length: ncol }, (_, i) => PN.slots[i] || PN.slots[0]);
    await rpc("slice_request", { id: PN.id, slots, choices: { ...printChoices(/\.3mf$/i.test(PN.name)),
      ...(PN.facts.files ? { files: PN.files } : {}) },
      copies: copiesNow(), standard: !$("pcustom").checked, printer: PN.printer,
      ...((PN.facts.plates || 1) > 1 ? { plate_no: pnPlate() } : {}) });
    PN.sliced = true; PN.reqPrinter = PN.printer; PN.fileId = null; PN.stale = false; PN.requesting = false;
    pnEdit = 0;
    $("pnresult").hidden = true;
    $("s1status").hidden = true;
    pnProgress("Slicing…");
    paintSteps();
    pnPoll();
  } catch (e) { PN.running = PN.requesting = false; PN.sliceFailed = true; paintSteps(); toast(e.message); }
};
// `rest`: the other plates of the same model, queued behind this one once the print has started.
async function pnStartPrint(fileId, reqId, printer, rest = []) {
  const alias = printer || PN.printer || PRINTER;
  try {
    const prep = await rpc("prepare_print_start", { file_id: fileId, printer: alias });
    ask("Start this print?", prep, "Start print", false, (t, slots) => act(async () => {
      // Sending takes a few seconds (upload, light, checks): say so, or the screen looks stuck (the user)
      pnProgress("Sending the file to the printer…"); $("pnprint").disabled = $("pnqueue").disabled = true;
      // Also on the Files page, where the line above is not shown: stay on screen until the printer answers (up to ~3 min)
      toast("Sending the file to the printer… waiting for it to start (up to 3 minutes)", 240000);
      try {
        await confirmStart({ token: t, idempotency_key: key(), printer: alias }, slots);
        pnRememberPrinter(alias);
      } finally {
        $("pnsliceprog").hidden = true; $("pnprint").disabled = $("pnqueue").disabled = false;
      }
      if (reqId) rpc("print_requests", { id: reqId, status: "started" }).catch(() => {});
      for (const id of rest) await rpc("queue_add", { file_id: id, own: true, printer: alias });
      if (rest.length)  // every plate is placed: close the request (each "started" moves a multi-plate request on by one)
        for (const _ of PN.allPlates) await rpc("print_requests", { id: PN.id, status: "started" }).catch(() => {});
      pnReset();
      if (alias !== PRINTER) selectPrinter(alias);
      document.querySelector('.tabs [data-t="main"]').click();
    }, "Print started"));
    if (!prep.thumb) pnPreview(fileId, $("cthumb"));  // the sliced plate next to the camera photo
  } catch (e) {
    // The plate on the printer is unknown or different: ask which one is mounted, then start again (a toast alone vanished and left Print doing nothing)
    if (/needs the .* plate|plate is set/i.test(e.message)) return askPlate({ note: e.message }, () => pnStartPrint(fileId, reqId, printer, rest), alias);
    toast(e.message);
  }
}
$("pnprint").onclick = () => PN.fileId && pnStartPrint(PN.fileId, PN.id, PN.printer);
$("pnqueue").onclick = () => PN.fileId && act(async () => {
  await rpc("queue_add", { file_id: PN.fileId, own: !PN.gcode, printer: PN.printer || PRINTER });  // an uploaded sliced file is the user's: removing the job must not delete it
  pnRememberPrinter(PN.printer || PRINTER);
  pnReset();
}, "Added to queue");
// Cancel: drop the project in Print now (the open request too), keep printer and spools list
$("pnclear").onclick = () => {
  if (!confirm(pnEdit === 4 ? "Close this file? It stays in Ready to print." : "Cancel this project? It is removed from Print now.")) return;
  if (PN.id && !PN.sliced) rpc("cancel_request", { request_id: PN.id }).catch(() => {});
  pnReset();
};
function pnReset() {
  const printer = PN.printer || PRINTER;
  PN = { id: null, reqPrinter: null, facts: null, name: "", status: "", sliced: false, fileId: null, meta: null, slots: [], printer };
  pnEdit = 0;
  $("s1file").hidden = true; $("s1status").hidden = true; $("s1cols").innerHTML = "";
  $("s1files").hidden = true; $("s1files").textContent = "";
  $("pnresult").hidden = true; $("pnsliceprog").hidden = true; $("pnwarn").hidden = true; $("pnmeta").textContent = "";
  $("pnbusy").hidden = true;
  $("pncopies").value = 1;
  paintSpools(); paintSteps(); loadQueue();
}

