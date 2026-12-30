const esc = v => String(v ?? "").replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
function fileAgo(when, now) {
  const d = Math.max(0, now - when);
  return d < 60 ? "just now" : d < 3600 ? `${Math.floor(d / 60)} min ago` : d < 86400 ? `${Math.floor(d / 3600)} h ago` : `${Math.floor(d / 86400)} d ago`;
}
function fileRow(f, now) {
  const mark = f.result === "ok" ? " · ✓" : f.result === "failed" ? " · ✗" : "";
  const k = f.file_id != null ? "f:" + f.file_id : f.path ? "p:" + f.path : "";  // Pygmy's copy first: no download from the printer
  // The picture is its own button (tap = see it large); the rest of the row asks to print it again.
  return `<div class="frow"><button class="fthumb"${k ? ` data-k="${esc(k)}"` : ""} aria-label="Show ${esc(f.name)} larger"></button>`
    + `<button data-name="${esc(f.name)}" title="${esc(f.name)}"><span class="fn">${esc(f.name)}</span><span class="fm">${fileAgo(f.when, now)}${mark}</span></button></div>`;
}
// Files on the printer page: one button opens a sheet; the list is fetched only while the sheet is open.
var fileState = { printer: null, polls: 0, busy: false };
const filesOpen = () => !$("filesheet").hidden;
function filesTick(s) {
  const f = fileState;
  f.offline = !s.connected;  // offline: Pygmy's own history is still listed, with a note
  if (f.printer !== PRINTER) {  // another printer: no stale rows to tap
    clearTimeout(f.t); f.polls = 0; f.busy = false; f.printer = PRINTER;
    $("filesall").innerHTML = ""; $("filesallnote").hidden = true; $("filesheet").hidden = true;
  }
  if (["RUNNING", "PAUSE", "PREPARE"].includes(s.state)) { clearTimeout(f.t); f.polls = 0; $("filesheet").hidden = true; }
}
function paintFileRows(el, r) {
  const now = Date.now() / 1000;
  el.innerHTML = (r.files || []).map(x => fileRow(x, now)).join("");
  for (const b of el.querySelectorAll("button[data-name]")) b.onclick = () => confirmReprint(b.dataset.name);
  for (const t of el.querySelectorAll(".fthumb")) t.onclick = e => { e.stopPropagation(); showBigThumb(t); };
  paintThumbs(el, PRINTER); loadFileThumbs();
}
// A loaded picture opens large; an empty square does nothing. Any tap closes it.
function showBigThumb(t) {
  if (!t.dataset.png) return;
  $("bigthumbimg").src = "data:image/png;base64," + t.dataset.png;
  $("bigthumbimg").alt = t.getAttribute("aria-label").replace(/^Show (.*) larger$/, "$1");
  $("bigthumb").hidden = false;
}
$("bigthumb").onclick = () => { $("bigthumb").hidden = true; $("bigthumbimg").removeAttribute("src"); };
// Plate pictures of the rows: one request at a time, only while the sheet is open; kept in memory for the session.
const fileThumbs = new Map();  // printer + row key → base64 PNG (only found pictures: a miss is asked again next time)
let thumbsRunning = false, thumbsTried = new Set();
function paintThumbs(el, printer) {
  for (const s of el.querySelectorAll(".fthumb[data-k]")) {
    const png = fileThumbs.get(printer + "\0" + s.dataset.k);
    if (png) { s.style.backgroundImage = `url(data:image/png;base64,${png})`; s.dataset.png = png; }
  }
}
async function loadFileThumbs() {
  if (thumbsRunning) return;
  thumbsRunning = true;
  try {
    while (filesOpen()) {  // closing the sheet stops the loop before the next request
      const printer = PRINTER;
      const s = [...$("filesall").querySelectorAll(".fthumb[data-k]")].find(x => !fileThumbs.has(printer + "\0" + x.dataset.k) && !thumbsTried.has(printer + "\0" + x.dataset.k));
      if (!s) break;
      const k = s.dataset.k, id = printer + "\0" + k;
      thumbsTried.add(id);
      try {
        const r = await rpc("printer_file_thumb", k.startsWith("f:") ? { printer, file_id: Number(k.slice(2)) } : { printer, path: k.slice(2) });
        if (r && r.png) fileThumbs.set(id, r.png);
      } catch (e) {}  // no picture: the empty square stays
      if (printer === PRINTER) paintThumbs($("filesall"), printer);
    }
  } finally { thumbsRunning = false; }
}
async function loadPrinterFiles() {
  const f = fileState; if (!token || f.busy || !filesOpen()) return;
  const printer = PRINTER;
  f.printer = printer; f.busy = true;
  try {
    const r = await rpc("printer_files", { printer, limit: 20 });
    if (printer !== PRINTER || !filesOpen()) return;
    paintFileRows($("filesall"), r);
    const note = f.offline ? "Can't read the files: the printer is not answering" : r.note;
    $("filesallnote").textContent = note || ""; $("filesallnote").hidden = !note;
    // The printer's own list arrives in the background: ask again a few times while it is still being read.
    const reading = !f.offline && (r.reading === true || !!(r.note && r.note.startsWith("Reading the files on")));
    if (reading && f.polls < 8) { f.polls++; clearTimeout(f.t); f.t = setTimeout(() => { f.busy = false; if (printer === PRINTER && filesOpen()) loadPrinterFiles(); }, 5000); }
    else if (!reading) f.polls = 0;
  } catch (e) { if (printer !== PRINTER || !filesOpen()) return; $("filesallnote").textContent = e.message; $("filesallnote").hidden = false; }
  finally { f.busy = false; }
}
$("pfilesbtn").onclick = () => {
  const f = fileState, pn = $("pname").textContent;
  if (f.busyState) return toast(f.busyState === "PAUSE" ? `${pn} is paused: stop the print to reprint a file` : `${pn} is printing: wait for it to finish`);
  clearTimeout(f.t); f.polls = 0; f.busy = false;
  $("filestitle").textContent = "Files on " + $("pname").textContent;
  $("filesall").innerHTML = ""; $("filesallnote").hidden = true; thumbsTried = new Set();
  $("filesheet").hidden = false;
  loadPrinterFiles();
};
$("filesdone").onclick = () => { $("filesheet").hidden = true; clearTimeout(fileState.t); };
// Tap a file: a plain question first (no request), the plate is prepared only after Print.
function confirmReprint(name) {
  const alias = PRINTER, pn = $("pname").textContent;
  ask(`Print ${name} on ${pn}?`, {}, "Print", false, () => { $("filesheet").hidden = true; clearTimeout(fileState.t); reprint(name, alias); });
}
// A file from the list goes through the same confirmation sheet as Print now.
async function reprint(name, alias = PRINTER) {
  try {
    const prep = await rpc("prepare_reprint", { printer: alias, name });
    ask("Start this print?", prep, "Start print", false, (t, slots) => act(async () => {
      toast("Sending the file to the printer… waiting for it to start (up to 3 minutes)", 240000);
      await confirmStart({ token: t, idempotency_key: key(), printer: alias }, slots);
    }, "Print started"));
  } catch (e) {
    // The plate on the printer is unknown or different: ask which one is mounted, then try again (as Print now does)
    if (/needs the .* plate|plate is set/i.test(e.message)) return askPlate({ note: e.message }, () => reprint(name, alias), alias);
    toast(e.message, 12000);
  }
}
