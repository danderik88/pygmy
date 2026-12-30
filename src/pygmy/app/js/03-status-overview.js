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
  const ch = chamberText(s); $("chamb").textContent = ch; $("chamb").hidden = !ch;  // only printers that report a chamber reading send it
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

// Overview: one compact card per printer, for wide windows. Chosen aliases live in localStorage "pygmy.overview".
function ovChosen() {
  let v = null;
  try { v = JSON.parse(localStorage.getItem("pygmy.overview")); } catch (e) {}
  return Array.isArray(v) ? PRINTERS.filter(a => v.includes(a)) : [...PRINTERS];
}
function ovCardHtml(alias, name, s) {
  const head = `<div class="ovcard" data-p="${esc(alias)}">`;
  if (!s) return head + `<h3>${esc(name)}<span class="ovst">Not responding</span></h3><img class="ovcam" alt="" hidden></div>`;
  const st = STATE[s.state] || (s.state || "–").toLowerCase(), t = s.temperatures || {};
  const active = ["RUNNING", "PAUSE", "PREPARE"].includes(s.state), p = Math.round(s.progress ?? 0);
  const num = v => typeof v === "number" && isFinite(v);
  const job = [];
  if (active && s.subtask_name) job.push(`<b>${esc(s.subtask_name)}</b>`);
  if (active && s.total_layers) job.push(`Layer ${esc(s.layer_num ?? 0)}/${esc(s.total_layers)}`);
  if (active && num(s.remaining_time) && s.remaining_time > 0) job.push(`−${Math.round(s.remaining_time)} min · done ${new Date(Date.now() + s.remaining_time * 60000).toTimeString().slice(0, 5)}`);
  const units = s.ams_units || [], ext = s.spool || {};
  const chips = units.flatMap(u => u.slots || []).map(sl => `<span class="ovchip${sl.active ? " on" : ""}"><i style="background:${slotCol(sl)}"></i>${sl.empty ? "Empty" : esc(sl.material || "?")}</span>`)
    .concat(ext.material ? [`<span class="ovchip"><i style="background:#${/^[0-9a-fA-F]{6}/.test(ext.color || "") ? ext.color.slice(0, 6) : "8e9196"}"></i>${esc(ext.material)}</span>`] : []);
  const data = [];
  if (chamberText(s)) data.push(chamberText(s));
  if (active && SPEED[s.speed_level]) data.push(esc(SPEED[s.speed_level]));
  if (num((s.fans || {}).part)) data.push(`Fan ${Math.round(s.fans.part)} %`);
  const lights = s.lights || [], hasLight = lights.length ? true : typeof s.chamber_light === "boolean";
  const lightOn = lights.length > 1 ? lights.some(l => l.on) : lights.length ? !!lights[0].on : !!s.chamber_light;
  const cmds = (s.state === "RUNNING" ? `<button class="btn" data-ov="pause">Pause</button>` : "")
    + (s.state === "PAUSE" ? `<button class="btn" data-ov="resume">Resume</button>` : "")
    + (["RUNNING", "PAUSE"].includes(s.state) ? `<button class="btn stop" data-ov="stop">Stop</button>` : "")
    + (hasLight ? `<button class="btn" data-ov="light" data-on="${lightOn ? 1 : 0}">Light ${lightOn ? "on" : "off"}</button>` : "");
  return head + `<h3>${esc(name)}<span class="ovst">${esc(st)}</span></h3>`
    + `<div class="ovbar"><i style="width:${active ? p : 0}%"></i></div>`
    + `<div class="ovnums"><span>${active ? p + "%" : "–"}</span><span>Nozzle ${Math.round(t.nozzle ?? 0)} °C</span><span>Bed ${Math.round(t.bed ?? 0)} °C</span></div>`
    + (job.length ? `<div class="ovrow">${job.join(" · ")}</div>` : "")
    + (chips.length ? `<div class="ovchips">${chips.join("")}</div>` : "")
    + (data.length ? `<div class="ovrow">${data.join(" · ")}</div>` : "")
    + (cmds ? `<div class="ovcmds">${cmds}</div>` : "")
    + `<img class="ovcam" alt="" hidden>` + alertHtml(s) + `</div>`;
}
const OV = { html: {}, cam: {} };
function ovPick() {
  const chosen = ovChosen(), box = $("ovpick"), h = PRINTERS.map(a =>
    `<label><input type="checkbox" data-a="${esc(a)}"${chosen.includes(a) ? " checked" : ""}> ${esc(nameOf(a))}</label>`).join("");
  if (box.dataset.html === h) return;
  box.dataset.html = h; box.innerHTML = h;
  box.querySelectorAll("input").forEach(i => i.onchange = () => {
    const on = [...box.querySelectorAll("input:checked")].map(x => x.dataset.a);
    try { localStorage.setItem("pygmy.overview", JSON.stringify(on)); } catch (e) {}
    ovTick();
  });
}
function ovPaint(alias, s) {
  const grid = $("ovgrid"), h = ovCardHtml(alias, nameOf(alias), s);
  let el = [...grid.children].find(c => c.dataset.p === alias);
  if (el && OV.html[alias] === h) return;
  OV.html[alias] = h;
  const tpl = document.createElement("template"); tpl.innerHTML = h;
  const n = tpl.content.firstChild;
  if (OV.cam[alias]) { const i = n.querySelector(".ovcam"); i.src = OV.cam[alias]; i.hidden = false; }
  if (el) el.replaceWith(n);
  else {
    grid.appendChild(n);
    const order = ovChosen();  // cards follow the chosen order, not the order the answers arrive in
    [...grid.children].sort((x, y) => order.indexOf(x.dataset.p) - order.indexOf(y.dataset.p)).forEach(c => grid.appendChild(c));
  }
}
async function ovCam(alias) {
  try {
    const r = await fetch("/camera/" + encodeURIComponent(alias), { headers: { "Authorization": "Bearer " + token }, signal: AbortSignal.timeout(10000) });
    if (!r.ok) return;
    const url = URL.createObjectURL(await r.blob()), old = OV.cam[alias];
    OV.cam[alias] = url;
    const i = document.querySelector(`#ovgrid [data-p="${CSS.escape(alias)}"] .ovcam`);
    if (i) { i.src = url; i.hidden = false; }
    if (old) URL.revokeObjectURL(old);
  } catch (e) {}
}
// One request chain per printer: a slow or hung printer only holds back its own card.
const ovInflight = new Set(), ovAgain = new Set();
async function ovFetch(a) {
  if (ovInflight.has(a)) { ovAgain.add(a); return; }  // asked again while busy: fetch once more when this one ends
  ovInflight.add(a);
  try {
    let s = null;
    try {
      s = await Promise.race([rpc("status", { printer: a }), new Promise((_, no) => setTimeout(no, 10000))]);
    } catch (e) {}
    ovPaint(a, s);
    if (s) await ovCam(a);
  } finally {
    ovInflight.delete(a);
    if (ovAgain.delete(a)) { delete OV.html[a]; ovFetch(a); }
  }
}
// The Overview hides the printer header, so it carries its own Settings button.
$("ovset").innerHTML = $("setbtn").innerHTML;
$("ovset").onclick = () => $("setbtn").click();
function ovTick() {
  if (!token || document.hidden || !$("tab-ov").offsetParent) return;
  const chosen = ovChosen();
  for (const c of [...$("ovgrid").children]) if (!chosen.includes(c.dataset.p)) {
    c.remove(); delete OV.html[c.dataset.p];
    if (OV.cam[c.dataset.p]) { URL.revokeObjectURL(OV.cam[c.dataset.p]); delete OV.cam[c.dataset.p]; }
  }
  ovPick();
  chosen.forEach(ovFetch);
}
setInterval(ovTick, 5000);
// Under 900 px the Overview tab button is gone: leave the tab for Printer.
matchMedia("(min-width: 900px)").addEventListener("change", e => {
  if (!e.matches && $("tab-ov").offsetParent) document.querySelector('.tabs [data-t="main"]').click();
});

