// Printer stg_cur codes (as decoded by the community integration). 0 = printing, 255/-1 = idle: no extra text.
const STAGE = { 1: "Auto bed leveling", 2: "Heating bed", 3: "Sweeping XY mech mode", 4: "Changing filament",
  5: "Paused", 6: "Paused: filament runout", 7: "Heating nozzle", 8: "Calibrating extrusion", 9: "Scanning bed surface",
  10: "Inspecting first layer", 11: "Identifying build plate", 12: "Calibrating lidar", 13: "Homing", 14: "Cleaning nozzle",
  15: "Checking extruder temperature", 16: "Paused by user", 17: "Paused: front cover falling", 18: "Calibrating lidar",
  19: "Calibrating extrusion flow", 20: "Paused: nozzle temperature fault", 21: "Paused: bed temperature fault",
  22: "Unloading filament", 23: "Paused: skipped step", 24: "Loading filament", 25: "Calibrating motor noise",
  26: "Paused: AMS lost", 27: "Paused: heatbreak fan", 29: "Cooling chamber", 30: "Paused by G-code",
  31: "Motor noise showoff", 32: "Paused: nozzle covered", 34: "Paused: first layer error", 35: "Paused: nozzle clog" };
function stageOf(s) {
  if (s.state === "PREPARE" && s.prepare_percent != null && s.prepare_percent < 100) return `Downloading ${s.prepare_percent}%`;
  return STAGE[s.stage] || "";
}
function lineOf(s) {
  const st = STATE[s.state] || (s.state || "").toLowerCase(), stage = stageOf(s);
  return s.connected ? `Online · <b>${st}</b>${stage ? " · " + stage : ""}` : "Printer offline";
}

// Load and Unload only when they make sense, and the printer's own step while it works.
function filamentState(s) {
  const fc = s.filament_change, hasAms = (s.ams_units || []).length > 0, tray = s.tray_now;
  let loaded = null;
  if (Number.isInteger(tray)) {
    if (hasAms) loaded = tray === 254 ? true : tray === 255 ? false : null;
    else if (tray === 254 || (s.filament_sensor === true && tray !== 255)) loaded = true;
    else if (tray === 255 && s.filament_sensor !== true) loaded = false;
  }
  if (fc) {
    const temp = fc.target > 0 && fc.nozzle != null ? ` · ${Math.round(fc.nozzle)}/${Math.round(fc.target)} °C` : "";
    return { loadOk: false, unloadOk: false, why: "The printer is working on the filament.",
      progress: `${fc.kind === "unload" ? "Unloading" : "Loading"} filament · ${fc.step}${temp}` };
  }
  return { loadOk: loaded !== true, unloadOk: loaded !== false, progress: "",
    why: loaded === true ? "Filament is already loaded: unload it first." : loaded === false ? "No filament is loaded." : "" };
}
function paintFil(s) {
  const f = filamentState(s);
  $("fload").disabled = !f.loadOk; $("funload").disabled = !f.unloadOk;
  $("fwhy").textContent = f.why; $("fwhy").hidden = !f.why;
  for (const id of ["fprog", "fprogp"]) { $(id).textContent = f.progress; $(id).hidden = !f.progress; }
}
function render(s) {
  last = s;
  paintFil(s);
  const st = STATE[s.state] || (s.state || "–").toLowerCase();
  $("pname").textContent = nameOf(PRINTER);
  posLine(s);
  // Klipper printers report their own position: relative jog instead of the absolute move UI.
  const jogStyle = s.motion_style === "jog";
  $("xyzabs").hidden = jogStyle; $("xyzjog").hidden = !jogStyle;
  if (jogStyle) { kposLine(s); kstepOpts(); }
  $("online").style.setProperty("--dot", s.connected ? "var(--accent)" : "var(--bad)");
  $("online").innerHTML = lineOf(s); paintCamOff();
  const t = { ...(s.temperatures || {}) };
  t.nozzle_target = held("nozzle_target", t.nozzle_target); t.bed_target = held("bed_target", t.bed_target);
  $("noz").textContent = Math.round(t.nozzle ?? 0); $("nozt").textContent = `/${Math.round(t.nozzle_target ?? 0)} °C`;
  $("heat").hidden = !(t.nozzle_target > 0 && t.nozzle < t.nozzle_target - 2);
  $("bed").textContent = Math.round(t.bed ?? 0); $("bedt").textContent = `/${Math.round(t.bed_target ?? 0)} °C`;
  const ch = chamberText(s); $("chamb").hidden = !ch;  // only printers that report a chamber reading send it
  $("chamb").textContent = EMBED ? ch.replace(" °C / ", "/") : ch;  // one line in a column's small tile
  // Heater on: value turns orange.
  $("noz").style.color = t.nozzle_target > 0 ? "#ff9f0a" : ""; $("bed").style.color = t.bed_target > 0 ? "#ff9f0a" : "";
  if (lightHold && Date.now() < lightHold.until && !!s.chamber_light !== lightHold.on) s.chamber_light = lightHold.on; else lightHold = null;
  const lights = s.lights || [];
  const lightOn = lights.length > 1 ? lights.some(l => l.on) : !!s.chamber_light;
  $("lightv").textContent = lightOn ? "On" : "Off"; $("tog").classList.toggle("on", !!lightOn);
  const lvl = held("speed", s.speed_level);
  $("speed").textContent = SPEED[lvl] || "–";
  // The printer takes a speed only while printing or paused (set_print_speed refuses otherwise).
  $("speedbtn").disabled = !["RUNNING", "PAUSE"].includes(s.state);
  if ($("speedbtn").disabled) $("speeds").hidden = true;
  // Rebuild only on change: a repaint between finger down and up swallows the tap.
  const so = Object.entries(SPEED).map(([v, n]) => `<button class="opt ${+v === lvl ? "on" : ""}" data-v="${v}">${n}</button>`).join("");
  if ($("speedopts").dataset.html !== so) { $("speedopts").innerHTML = so; $("speedopts").dataset.html = so; }
  $("hms").textContent = s.hms_count ? s.hms_count : "None";
  // Errors from the printer, plus a spaghetti alarm; each one can be dismissed when it is a false positive.
  const ah = alertHtml(s);
  $("alert").hidden = !ah;
  if ($("alert").dataset.html !== ah) { $("alert").innerHTML = ah; $("alert").dataset.html = ah; }
  const p = Math.round(s.progress ?? 0), active = ["RUNNING", "PAUSE", "PREPARE"].includes(s.state);
  // Not printing: one clear line instead of an empty bar and greyed buttons.
  document.querySelector(".job").classList.toggle("idle", !active);
  $("jobnote").hidden = active;
  fileState.busyState = active ? s.state : null;  // the Files tile stays put; a tap while busy says why
  filesTick(s);
  $("fname").textContent = active ? (s.subtask_name || "Printing") : !s.connected ? "Offline"
    : s.awaiting_plate_clear ? "Clear the plate" : "Ready to print";
  $("platefree").hidden = active || !s.connected || !s.awaiting_plate_clear;
  $("jobnote").textContent = !s.connected ? "The printer is not answering" : s.awaiting_plate_clear
    ? `${s.subtask_name || "The last print"} is still on the plate` : "Nothing printing";
  $("pct").textContent = s.subtask_name ? p + "%" : "–"; $("bar").style.width = (s.subtask_name ? p : 0) + "%";
  $("layer").textContent = s.total_layers ? `Layer ${s.layer_num}/${s.total_layers}` : "";
  if (active && s.remaining_time) {
    const end = new Date(Date.now() + s.remaining_time * 60000);
    $("left").textContent = `−${s.remaining_time} min`; $("eta").textContent = "done " + end.toTimeString().slice(0, 5);
  } else { $("left").textContent = st; $("eta").textContent = ""; }
  $("pause").textContent = s.state === "PAUSE" ? "Resume" : "Pause";
  $("pause").disabled = busy || !s.connected || !["RUNNING", "PAUSE"].includes(s.state)
    || (s.state === "PAUSE" && !!s.resume_blocked);
  // Past Klipper's idle_timeout the motors are off: RESUME would reheat and then fail to home.
  const pnote = s.resume_blocked ? "Pause expired: motors and heaters are off. This print can't be resumed."
    : typeof s.pause_left_s === "number"
      ? `Pause times out in ${s.pause_left_s < 60 ? Math.ceil(s.pause_left_s) + " s" : Math.ceil(s.pause_left_s / 60) + " min"}`
      : "";
  $("pausenote").hidden = !pnote; $("pausenote").textContent = pnote;
  $("stop").disabled = busy || !s.connected || !active;
  $("skipobj").hidden = !["RUNNING", "PAUSE"].includes(s.state); $("skipobj").disabled = busy || !s.connected;
  // The server refuses motion in these states (MOTION_BLOCKED); the tile says so instead of opening.
  const moving = ["RUNNING", "PAUSE", "PREPARE", "SLICING"].includes(s.state);
  // Axes limits are measured per model (only the A1 so far): elsewhere the tile stays grey.
  const unmeasured = s.motion === false;
  // CoreXY printers move the bed in Z: the top button raises the bed (Z-), the bottom one lowers it (Z+).
  const bedZ = !!(s.motion && s.motion.bed_z);
  $("zup").textContent = bedZ ? "Bed ↑" : "Z ↑"; $("zup").dataset.d = bedZ ? -1 : 1;
  $("zdn").textContent = bedZ ? "Bed ↓" : "Z ↓"; $("zdn").dataset.d = bedZ ? 1 : -1;
  jogFree = s.motion_style === "jog";  // Klipper guards its own moves: Motion needs no Expert mode there
  $("xyzbtn").disabled = moving || unmeasured; $("xyzbtn").hidden = !(expert || jogFree);
  $("xyzbtn").querySelector(".val").innerHTML = unmeasured ? '<small style="font-size:14px;font-weight:500">Not measured</small>' : moving ? "Locked" : "XYZ";
  if (moving || unmeasured || !(expert || jogFree)) $("xyz").hidden = true;
  previewFor(s);
}

// "Chamber 42 °C" ("/ 60 °C" while a chamber heater has a target), or "" when the printer reports no chamber reading.
function chamberText(s) {
  const c = s.chamber_temp, t = (s.chamber_heater || {}).target;
  if (!(typeof c === "number" && isFinite(c) && c > 0)) return "";
  return `Chamber ${Math.round(c)} °C` + (typeof t === "number" && t > 0 ? ` / ${Math.round(t)} °C` : "");
}

// Overview: the whole Printer tab of several printers side by side (each column is app?embed=<alias>).
// localStorage "pygmy.overview" = {order, hidden}; the older plain list only carries an order.
function ovLayout() {
  let v = null;
  try { v = JSON.parse(localStorage.getItem("pygmy.overview")); } catch (e) {}
  const o = Array.isArray(v) ? { order: v } : v || {};
  const order = Array.isArray(o.order) ? o.order : [], hidden = Array.isArray(o.hidden) ? o.hidden : [];
  return [...new Set([...order.filter(a => PRINTERS.includes(a)), ...PRINTERS])].map(a => ({ a, on: !hidden.includes(a) }));
}
function ovSave(l) {
  const v = { order: l.map(x => x.a), hidden: l.filter(x => !x.on).map(x => x.a) };
  try { localStorage.setItem("pygmy.overview", JSON.stringify(v)); } catch (e) {}
  ovRender();
}
// A column has its iframe only while in (or near) view: off screen it must stop polling and streaming.
function ovFrame(a) {
  const f = document.createElement("iframe");
  f.loading = "lazy"; f.title = nameOf(a); f.src = "/app?embed=" + encodeURIComponent(a);
  f.setAttribute("scrolling", "no");  // only the page scrolls: the column grows with the frame's content
  f.onload = () => ovFit(f);
  return f;
}
// The column takes the content's height and keeps it while unloaded, so nothing jumps.
function ovFit(f) {
  const doc = f.contentDocument, col = f.parentElement;
  if (!col || !doc || !doc.documentElement.classList.contains("embed")) return;
  // The frame's own ResizeObserver (same origin): it goes away with the frame.
  // Resized on the next frame: doing it inside the callback trips "ResizeObserver loop".
  new f.contentWindow.ResizeObserver(() => requestAnimationFrame(() => {
    const h = doc.body.offsetHeight;
    if (!h || !f.parentElement) return;
    col.style.minHeight = "0"; col.style.height = h + 2 + "px";  // 2: the column's border
    ovSlices();
  })).observe(doc.body);
}
// A frame as tall as its content has no viewport of its own: tell it which slice of it is on screen
// (--vtop, --vh), so that its sheets, toast and full screen camera open there.
function ovSlices() {
  const tabs = document.querySelector(".tabs").getBoundingClientRect().top;
  for (const f of $("ovgrid").querySelectorAll("iframe")) {
    const root = f.contentDocument && f.contentDocument.documentElement;
    if (!root) continue;
    const r = f.getBoundingClientRect(), top = Math.max(0, -r.top), bottom = Math.min(r.height, tabs - r.top);
    root.style.setProperty("--vtop", top + "px");
    root.style.setProperty("--vh", Math.max(0, bottom - top) + "px");
  }
}
addEventListener("scroll", ovSlices, { passive: true });
addEventListener("resize", ovSlices);
const ovSeen = new IntersectionObserver(es => es.forEach(e => {
  const col = e.target;
  clearTimeout(col.ovOff);
  // Unload after a moment, not at once: scrolling a bit past and back must not restart the camera.
  if (!e.isIntersecting) col.ovOff = setTimeout(() => col.replaceChildren(), 3000);
  else if (!col.firstChild) col.appendChild(ovFrame(col.dataset.p));
}), { rootMargin: "200px 0px" });
function ovColumn(a) {
  const col = document.createElement("div");
  col.className = "ovcol"; col.dataset.p = a;
  return col;
}
function ovDrop(col) { ovSeen.unobserve(col); clearTimeout(col.ovOff); col.remove(); }
function ovClear() { [...$("ovgrid").children].forEach(ovDrop); }
function ovPick() {
  const l = ovLayout(), box = $("ovpick"), h = l.map((x, i) =>
    `<div class="ovitem" data-a="${esc(x.a)}"><label><input type="checkbox"${x.on ? " checked" : ""}> ${esc(nameOf(x.a))}</label>`
    + `<button class="btn" data-mv="-1" aria-label="Move up"${i ? "" : " disabled"}>↑</button>`
    + `<button class="btn" data-mv="1" aria-label="Move down"${i < l.length - 1 ? "" : " disabled"}>↓</button></div>`).join("");
  if (box.dataset.html !== h) { box.dataset.html = h; box.innerHTML = h; }
}
// Never moves or rebuilds a column that stays: moving an iframe in the DOM reloads it, so the order is CSS.
function ovRender() {
  const l = ovLayout(), grid = $("ovgrid"), on = l.filter(x => x.on).map(x => x.a);
  for (const c of [...grid.children]) if (!on.includes(c.dataset.p)) ovDrop(c);
  on.forEach((a, i) => {
    let col = [...grid.children].find(c => c.dataset.p === a);
    if (!col) { col = ovColumn(a); grid.appendChild(col); ovSeen.observe(col); }
    col.style.order = i;
    if (col.firstChild) col.firstChild.title = nameOf(a);
  });
  $("ovnone").hidden = !l.length || on.length > 0;
  ovPick();
  ovSlices();
}
$("ovpick").onchange = e => {
  const a = e.target.closest(".ovitem").dataset.a;
  ovSave(ovLayout().map(x => x.a === a ? { a, on: e.target.checked } : x));
};
$("ovpick").onclick = e => {
  const b = e.target.closest("[data-mv]"); if (!b) return;
  const l = ovLayout(), i = l.findIndex(x => x.a === b.closest(".ovitem").dataset.a), j = i + +b.dataset.mv;
  if (i < 0 || !l[j]) return;
  [l[i], l[j]] = [l[j], l[i]];
  ovSave(l);
};
$("ovcustom").onclick = () => { $("ovpick").hidden = !$("ovpick").hidden; };
// The Overview hides the printer header, so it carries its own Settings button.
$("ovset").innerHTML = $("setbtn").innerHTML;
$("ovset").onclick = () => $("setbtn").click();
// Picks up printers added, removed or renamed while the tab is open.
let ovSynced = 0;
function ovTick() {
  if (!token || document.hidden || !$("tab-ov").offsetParent) return;
  ovRender();
  ovRoom();
  // The parent is not polling here: ask for the printer list now and then, for one added elsewhere.
  if (Date.now() - ovSynced < 30000) return;
  ovSynced = Date.now();
  syncPrinters().then(() => { if (!$("tab-ov").hidden) ovRender(); });
}
// The one thing the parent still reads here: the room devices, which no column shows.
async function ovRoom() {
  try { paintRoom($("ovroom"), (await rpc("status", {})).room || [], ovRoom); } catch (e) {}
}
// A new key or Expert mode: the columns read them only when they load.
function ovReload() { ovClear(); ovTick(); }
setInterval(ovTick, 5000);
// Under 900 px the Overview tab button is gone: leave the tab for Printer.
matchMedia("(min-width: 900px)").addEventListener("change", e => {
  if (!e.matches && $("tab-ov").offsetParent) document.querySelector('.tabs [data-t="main"]').click();
});

