// ---- Accessories: heater, fan, light and switch relayed through Home Assistant (printer's own, or room devices).
const ACC_KINDS = { heater: "Chamber heater", fan: "Fan", light: "Light", switch: "General switch", dryer: "Filament dryer", power: "Printer power" };
const ACC_KINDS_ROOM = ["fan", "light", "switch"];
const accAdd = { owner: null, kind: null, list: null, reason: "", token: 0, feed: null, link: null };  // the picker open in Options or Settings; feed: dryer just picked; link: dryer whose AMS is being changed
const feedChooser = title => `<p class="note">${title}</p><div class="opts">` + (((last || {}).ams_units) || []).map(u => `<button class="btn" data-acc="feed" data-ams="${esc(u.unit)}">AMS ${esc(u.unit)}</button>`).join("")
  + `<button class="btn" data-acc="feed" data-ams="">None</button></div><div class="row"><button class="btn" data-acc="cancel">Cancel</button></div>`;
const accOwned = owner => ((owner === "room" ? extra.room : extra.accessories) || []);
function accOptions(owner) {
  const items = accOwned(owner), kinds = (owner === "room" ? ACC_KINDS_ROOM : Object.keys(ACC_KINDS)).filter(k => k !== "power" || !items.some(a => a.kind === "power"));
  let h = items.map(a => `<div class="row"><span>${esc(a.name)} <small class="note">· ${ACC_KINDS[a.kind] || esc(a.kind)}${a.kind === "dryer" ? ` · feeds ${a.ams ? "AMS " + esc(a.ams) : "no AMS"}` : ""}</small></span>`
    + `<span style="display: flex; gap: 8px"><button class="btn" data-acc="rename" data-id="${esc(a.id)}" data-name="${esc(a.name)}">Rename</button>`
    + (a.kind === "dryer" ? `<button class="btn" data-acc="link" data-id="${esc(a.id)}">Feeds</button>` : "")
    + `<button class="btn" data-acc="remove" data-id="${esc(a.id)}" data-name="${esc(a.name)}">Remove</button></span></div>`
    + (a.reason ? `<p class="note bad">${esc(a.reason)}</p>` : "")).join("");
  if (!items.length && accAdd.owner !== owner) h += owner === "room" ? "<p class=\"note\">Home Assistant fans, lights and switches shared by the whole room.</p>"
    : "<p class=\"note\">Chamber heater, fan, light or switch from Home Assistant, shown on this printer's page.</p>";
  if (accAdd.link && items.some(a => a.id === accAdd.link)) return h + feedChooser("Which AMS does this dryer feed?");
  if (accAdd.feed && accAdd.owner === owner) return h + feedChooser(`${esc(accAdd.feed.name)}: which AMS does it feed?`);
  if (accAdd.owner !== owner) return h + `<div class="row"><button class="btn" data-acc="add" data-owner="${owner}">+ Add</button></div>`;
  if (!accAdd.kind) return h + `<p class="note">What kind of accessory?</p><div class="opts">` + kinds.map(k => `<button class="btn" data-acc="kind" data-kind="${k}">${ACC_KINDS[k]}</button>`).join("")
    + `</div><div class="row"><button class="btn" data-acc="cancel">Cancel</button></div>`;
  const list = accAdd.list;
  return h + `<p class="note">${ACC_KINDS[accAdd.kind]}: pick one from Home Assistant</p>`
    + (accAdd.reason ? `<p class="note bad">${esc(accAdd.reason)}</p>`
      : !list ? `<p class="note"><i style="display: inline-block; width: 12px; height: 12px; margin-right: 6px; vertical-align: -2px; border: 2px solid var(--muted); border-top-color: transparent; border-radius: 50%; animation: spin .8s linear infinite"></i>Asking Home Assistant…</p>`
      : `<div style="display: flex; flex-direction: column; gap: 8px">` + (list.length > 8 ? `<input id="accq" type="search" autocomplete="off" placeholder="Search ${list.length} by name"><p id="accnone" class="note" hidden>No match</p>` : "")
      + list.map(e => `<button class="btn" data-q="${esc(`${e.name || ""} ${e.entity_id}`)}" data-acc="pick" data-entity="${esc(e.entity_id)}" data-name="${esc(e.name || "")}">${esc(e.name || e.entity_id)} <small class="note">${e.bays ? `${e.bays} bay${e.bays === 1 ? "" : "s"} · ` : ""}${esc(e.entity_id)}</small></button>`).join("") + `</div>`)
    + `<div class="row"><button class="btn" data-acc="cancel">Cancel</button></div>`;
}
// A long Home Assistant list is searched by name or entity id, every typed word in any order.
const accMatch = (hay, q) => q.toLowerCase().split(/\s+/).every(w => hay.toLowerCase().includes(w));
// Hides rows in place: repainting would take the keyboard away while typing.
function accFilter() {
  const q = $("accq"); if (!q) return;
  let n = 0;
  for (const b of q.parentElement.querySelectorAll("[data-q]")) { const ok = accMatch(b.dataset.q, q.value); b.style.display = ok ? "" : "none"; n += ok; }
  $("accnone").hidden = n > 0;
}
// The integration answers on its next poll: ask again every 2 s, 15 s at most, then say so.
async function accLoad(owner, kind) {
  const mine = ++accAdd.token;
  for (let i = 0; i < 8 && mine === accAdd.token; i++) {
    try {
      const r = await rpc("accessory_entities", { kind }, false);
      if (mine !== accAdd.token) return;
      if (!r.waiting) { accAdd.list = r.entities || []; return paintOpts(); }
    } catch (e) { if (mine === accAdd.token) { accAdd.reason = e.message; paintOpts(); } return; }
    await new Promise(r => setTimeout(r, 2000));
  }
  if (mine === accAdd.token) { accAdd.reason = "Home Assistant did not send its " + ACC_KINDS[kind].toLowerCase() + " list within 15 s: check that the integration is connected in Settings"; paintOpts(); }
}
function accClick(b) {
  const d = b.dataset.acc;
  if (d === "add") { Object.assign(accAdd, { owner: b.dataset.owner, kind: null, list: null, reason: "" }); accAdd.token++; return paintOpts(); }
  if (d === "cancel") { accAdd.owner = null; accAdd.feed = accAdd.link = null; accAdd.token++; return paintOpts(); }
  if (d === "link") { accAdd.link = b.dataset.id; return paintOpts(); }
  if (d === "feed") {
    const ams = b.dataset.ams || null;
    if (accAdd.link) { const id = accAdd.link; accAdd.link = null; paintOpts(); return act(() => rpc("accessory_link", { id, ams }, false), ams ? `Feeds AMS ${ams}` : "Feeds no AMS"); }
    const args = { kind: "dryer", entity_id: accAdd.feed.entity, name: accAdd.feed.name || undefined, ams };
    accAdd.owner = null; accAdd.feed = null; accAdd.token++;
    return act(async () => { await rpc("accessory_add", args, false); }, "Accessory added");
  }
  if (d === "kind") { Object.assign(accAdd, { kind: b.dataset.kind, list: null, reason: "" }); paintOpts(); return accLoad(accAdd.owner, b.dataset.kind); }
  if (d === "pick") {
    const owner = accAdd.owner, args = { kind: accAdd.kind, entity_id: b.dataset.entity, name: b.dataset.name || undefined };
    if (owner === "room") args.room = true;
    if (accAdd.kind === "dryer") { accAdd.feed = { entity: b.dataset.entity, name: b.dataset.name }; return paintOpts(); }
    accAdd.owner = null; accAdd.token++;
    return act(async () => { await rpc("accessory_add", args, false); }, "Accessory added");
  }
  if (d === "rename") {
    const name = prompt("New name", b.dataset.name);
    if (name && name.trim()) act(() => rpc("accessory_rename", { id: b.dataset.id, name: name.trim() }, false), "Renamed");
    return;
  }
  if (d === "remove" && confirm(`Remove ${b.dataset.name}? The device stays in Home Assistant.`))
    act(() => rpc("accessory_remove", { id: b.dataset.id }, false), "Accessory removed");
}
// ---- Filament dryer: bay lines, the Dry sheet (presets come from the server's dry_presets) and Stop.
const leftS = s => dryLeft(Math.max(1, Math.ceil(s / 60)));
function bayLine(b) {
  const parts = [b.drying ? `Drying${b.left_s != null ? ` · ${leftS(b.left_s)} left` : ""}` : (b.text || "Idle")];
  if (b.current != null) parts.push(`${Math.round(b.current * 10) / 10} °C`);
  if (b.humidity != null) parts.push(`${b.humidity} % RH`);
  return parts.join(" · ");
}
// Under a spool in the Filament tab: name, then remaining, each on its own line.
function spoolCap(sl) {
  const sub = [sl.empty || sl.remain == null ? "" : `<span${sl.remain <= 10 ? ' class="low"' : ""}>${sl.remain} %</span>`, sl.active ? "in use" : ""].filter(Boolean).join(" · ");
  const nm = esc(sl.name || profName(sl.profile_id));
  // Both lines always render (blank when unknown) so the dryer block and Dry/Stop below sit on the same row in every slot.
  return `<div class="nm"${nm && !sl.empty ? ` title="${nm}"` : ""}>${(!sl.empty && nm) || "&nbsp;"}</div><div class="rem">${sub || "&nbsp;"}</div>`;
}
// Dryer bay under a spool (a column is ~80 px on a phone, so one short item per line): idle shows only its humidity
// (if known); drying shows a badge "Drying" with the time left, then °C and RH.
function bayCap(b) {
  const rh = b.humidity != null ? `<div class="rem env">${b.humidity} % RH</div>` : "";
  if (!b.drying) return rh;
  return `<div class="dpill"><b>Drying</b>${b.left_s != null ? `<span>${leftS(b.left_s)}</span>` : ""}</div>`
    + (b.current != null ? `<div class="rem env">${Math.round(b.current * 10) / 10} °C</div>` : "") + rh;
}
let dryCtx = null;
// acc = dryer accessory item (bays), b = the bay to dry (or the only one), sg = suggestion or null
function openDry(acc, b, sg) {
  if (acc.per_bay && !b) return toast(`${acc.name} needs a bay to dry, and Home Assistant reports none right now`);
  sg = sg === undefined ? b && b.suggest : sg;
  dryCtx = { id: acc.id, bay: acc.per_bay && b ? b.bay : null, min: b && b.min, max: b && b.max, timer: !!(b && b.has_timer), hmin: b && b.hours_min, hmax: b && b.hours_max, rh: sg ? sg.rh : null };
  $("dstitle").textContent = `Dry · ${acc.name}${dryCtx.bay != null ? ` · ${b.slot || "Bay " + b.bay}` : ""}`;
  const presets = (last && last.dry_presets) || [];
  $("dspre").innerHTML = presets.map((p, i) => `<button class="btn" data-pi="${i}">${esc(p.label)}</button>`).join("");
  const cl = (v, lo, hi) => Math.min(hi ?? v, Math.max(lo ?? v, v));
  $("dstemp").value = sg ? cl(sg.temp, dryCtx.min, dryCtx.max) : ""; $("dshours").value = sg && dryCtx.timer && sg.hours ? cl(sg.hours, dryCtx.hmin, dryCtx.hmax) : "";
  $("dshwrap").hidden = !dryCtx.timer;
  $("dshint").textContent = sg ? (sg.why || "") : "Unknown filament: pick a preset or enter °C" + (dryCtx.timer ? " and hours" : "") + ".";
  const clamp = (v, lo, hi) => Math.min(hi ?? v, Math.max(lo ?? v, v));
  for (const x of $("dspre").querySelectorAll("[data-pi]")) x.onclick = () => {
    const p = presets[Number(x.dataset.pi)];
    $("dstemp").value = clamp(p.temp, dryCtx.min, dryCtx.max);
    if (dryCtx.timer) $("dshours").value = clamp(p.hours, dryCtx.hmin, dryCtx.hmax);
    dryCtx.rh = p.rh;
    $("dshint").textContent = `${p.label}: ${$("dstemp").value} °C` + (dryCtx.timer ? `, ${$("dshours").value} h` : "");
  };
  $("dstemp").oninput = $("dshours").oninput = () => { dryCtx.rh = null; };  // typed by hand: the preset's humidity no longer applies
  $("drysheet").hidden = false;
}
$("dsclose").onclick = () => { $("drysheet").hidden = true; };
$("dsgo").onclick = () => {
  const c = dryCtx; if (!c) return;
  const temp = Number($("dstemp").value), hours = Number($("dshours").value);
  if ($("dstemp").value === "" || Number.isNaN(temp)) return toast("Type the drying temperature in °C");
  if (c.timer && ($("dshours").value === "" || Number.isNaN(hours) || hours <= 0)) return toast("Type the drying time in hours");
  if ((c.min != null && temp < c.min) || (c.max != null && temp > c.max)) return toast(`This dryer works between ${c.min ?? "–"} and ${c.max ?? "–"} °C`);
  const value = { temp, ...(c.timer ? { hours } : {}), ...(c.bay != null ? { bay: c.bay } : {}), ...(c.rh != null ? { rh: c.rh } : {}) };
  $("drysheet").hidden = true;
  accSend(c.id, "dry", value, `Drying at ${temp} °C`);
};
const dryStop = (a, bay) => accSend(a.id, "off", a.per_bay ? { bay } : undefined, "Drying stopped");
const dryerAcc = id => (extra.accessories || []).find(a => a.id === id);
const powerAcc = () => (extra.accessories || []).find(a => a.kind === "power");
// The camera pane: blurred "Printer off" overlay while the relay is off, "Starting…" after Turn on until the printer answers.
function paintCamOff() {
  if (powerStarting && last) {
    if (!last.connected) powerSawDown = true;
    else if (powerSawDown || (info && info.power === "on")) powerStop();  // a stale connected:true right after Turn on must not clear it
  }
  const off = !!info && info.power === "off", show = off || powerStarting;
  $("camoff").hidden = !show;
  $("camofftxt").textContent = powerStarting ? "Starting…" : "Printer off";
  $("camoffbtn").hidden = powerStarting;
}
for (const ev of ["touchstart", "touchmove", "touchend"]) $("camoff").addEventListener(ev, e => e.stopPropagation(), { passive: true });
$("camoff").onclick = e => { e.stopPropagation(); const a = powerAcc(); if (a && !powerStarting) powerOn(a.id); else if (!a && !powerStarting) toast("No power accessory for this printer"); };
let accOpen = null;  // id of the accessory whose sheet is open
let powerSawDown = false, powerTimer = null;
const powerStop = () => { powerStarting = false; powerSawDown = false; clearTimeout(powerTimer); };
async function powerOn(id) {
  powerStarting = true; powerSawDown = !(last && last.connected); paintCamOff();
  clearTimeout(powerTimer);
  powerTimer = setTimeout(() => { if (powerStarting) { powerStop(); paintCamOff(); toast("Printer didn't come online"); } }, 90000);
  try { await rpc("accessory_command", { id, action: "on" }, false); toast("Turning on"); }
  catch (e) { powerStop(); paintCamOff(); toast(e.message, 12000); return; }
  refreshFil();
}
const powerOff = a => { if (!confirm(`Turn off ${nameOf(PRINTER)}?`)) return; powerStop(); paintCamOff(); return accSend(a.id, "off", undefined, "Turned off").then(() => refreshFil()); };
const accSend = (id, action, value, ok) => act(() => rpc("accessory_command", value === undefined ? { id, action } : { id, action, value }, false), ok);
// The room devices, in the Printer tab and (once for all columns) in the Overview header.
function paintRoom(box, room, after) {
  box.hidden = !room.length;
  const h = room.length ? `<p class="note" style="margin: 0">Room</p>` + room.map(a =>
    `<div class="row"><span>${esc(a.name)}${a.reason || a.error ? ` <small class="note bad">· ${esc(a.reason || a.error)}</small>` : ""}</span>`
    + `<button class="sw ${a.state === "on" ? "on" : ""}" data-roomid="${esc(a.id)}" data-on="${a.state === "on"}"></button></div>`).join("") : "";
  if (box.dataset.html === h) return;  // a repaint between finger down and up swallows the tap
  box.dataset.html = h; box.innerHTML = h;
  for (const b of box.querySelectorAll("[data-roomid]")) b.onclick = () => accSend(b.dataset.roomid, b.dataset.on === "true" ? "off" : "on").then(after);
}
function paintAccTiles() {
  const items = extra.accessories || [], room = extra.room || [];
  $("acctiles").hidden = !items.length;
  $("acctiles").innerHTML = items.map(a => `<button class="tile" data-accid="${esc(a.id)}"><span class="t">${a.kind === "power" ? "Power" : esc(a.name)}</span>`
    + `<span class="val">${a.kind === "power" && (a.text === "On" || a.text === "Off") ? "Power " + (a.text === "On" ? "off" : "on") : esc(a.text || "–")}</span>`
    + (a.current != null && a.kind !== "dryer" ? `<span class="tgt">${Math.round(a.current * 10) / 10} °C now</span>` : "")
    + (a.reason || a.error ? `<span class="note bad">${esc(a.reason || a.error)}</span>` : "") + `</button>`).join("");
  for (const t of $("acctiles").querySelectorAll("[data-accid]")) t.onclick = () => { const pw = items.find(a => a.id === t.dataset.accid); if (pw && pw.kind === "power" && (pw.text === "On" || pw.text === "Off")) return pw.text === "On" ? powerOff(pw) : (confirm(`Turn on ${nameOf(PRINTER)}?`) && powerOn(pw.id)); accOpen = t.dataset.accid; paintAccSheet(true); $("accsheet").hidden = false; };
  paintRoom($("roomrow"), room);
  if (!$("accsheet").hidden) paintAccSheet(false);
}
function paintAccSheet(force) {
  const a = (extra.accessories || []).find(x => x.id === accOpen);
  if (!a) { $("accsheet").hidden = true; return; }
  // A repaint must not wipe the number being typed or a slider being dragged.
  if (!force && ($("accbody").contains(document.activeElement) && document.activeElement.tagName === "INPUT" || $("accbody").querySelector("[data-drag]"))) return;
  $("acctitle").textContent = a.name;
  const note = a.reason || a.error ? `<p class="note bad">${esc(a.reason || a.error)}</p>` : "";
  if (a.kind === "heater") {
    const lo = a.min, hi = a.max, clamp = v => Math.min(hi ?? v, Math.max(lo ?? v, v));
    const presets = (a.presets && a.presets.length ? a.presets : [40, 50, 60]).map(p => typeof p === "number" ? clamp(p) : p);
    const start = a.target != null ? a.target : presets.find(p => typeof p === "number") ?? 40;
    $("accbody").innerHTML = `<p>${esc(a.text || "")}${a.current != null ? ` · ${Math.round(a.current * 10) / 10} °C now` : ""}</p>${note}`
      + `<div class="opts">` + presets.map(p => `<button class="btn" data-preset="${esc(p)}" data-num="${typeof p === "number"}">${typeof p === "number" ? p + " °C" : esc(p)}</button>`).join("") + `</div>`
      + `<div class="acts"><input id="accval" type="number" inputmode="decimal"${lo != null ? ` min="${lo}"` : ""}${hi != null ? ` max="${hi}"` : ""} value="${start}">`
      + `<button class="btn primary" id="accheat">Heat to ${start} °C</button></div><button class="btn stop" id="accstop">Stop</button>`;
    const val = $("accval"), heat = $("accheat");
    val.oninput = () => heat.textContent = `Heat to ${val.value || "…"} °C`;
    heat.onclick = () => { const v = Number(val.value); if (val.value === "" || Number.isNaN(v)) return toast("Type a temperature in °C"); accSend(a.id, "heat", v, `Heating to ${v} °C`); };
    $("accstop").onclick = () => accSend(a.id, "off", undefined, "Stopped");
    for (const b of $("accbody").querySelectorAll("[data-preset]")) b.onclick = () => {
      // The server sends a controller's presets as names (strings, even "50") and a climate's as numbers (inside min/max).
      const p = b.dataset.preset;
      if (b.dataset.num === "true") accSend(a.id, "heat", Number(p), `Heating to ${p} °C`); else accSend(a.id, "preset", p, p);
    };
    return;
  }
  if (a.kind === "dryer") {
    $("accbody").innerHTML = `<p>${esc(a.text || "")}</p>${note}` + (a.bays || []).map(b => `<div class="row"><span>${a.per_bay ? `${esc(b.slot || "Bay " + b.bay)} · ` : ""}${esc(bayLine(b))}</span>`
      + (b.drying ? `<button class="btn stop" data-dstop="${b.bay}">Stop</button>` : `<button class="btn" data-dry="${b.bay}">Dry</button>`) + `</div>`).join("");
    for (const x of $("accbody").querySelectorAll("[data-dry]")) x.onclick = () => openDry(a, a.bays.find(b => b.bay === Number(x.dataset.dry)));
    for (const x of $("accbody").querySelectorAll("[data-dstop]")) x.onclick = () => dryStop(a, Number(x.dataset.dstop));
    return;
  }
  const on = a.state === "on";
  $("accbody").innerHTML = `<div class="row"><span>${esc(a.text || "–")}</span><button class="sw ${on ? "on" : ""}" id="accsw"></button></div>${note}`
    + (a.kind === "fan" && a.can_speed ? `<div class="row"><span style="width: 70px">Speed</span><input type="range" min="0" max="100" step="10" value="${a.speed || 0}" id="accspeed"><b style="width: 48px; text-align: right">${a.speed ?? "–"} %</b></div>` : "");
  $("accsw").onclick = () => a.kind === "power" ? (on ? powerOff(a) : powerOn(a.id)) : accSend(a.id, on ? "off" : "on");
  const r = $("accspeed");
  if (r) {
    r.onpointerdown = () => r.dataset.drag = "1";
    r.onpointerup = r.onpointercancel = () => setTimeout(() => delete r.dataset.drag, 300);
    r.oninput = () => { r.dataset.drag = "1"; r.nextElementSibling.textContent = r.value + " %"; };
    r.onchange = () => { delete r.dataset.drag; accSend(a.id, "speed", Number(r.value), `Speed ${r.value} %`); };
  }
}
$("accdone").onclick = () => { $("accsheet").hidden = true; accOpen = null; };
