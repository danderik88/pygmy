// Expert mode: Motion (home/jog) is opt-in per device. Off by default; any localStorage failure means off.
const EXPERT_TEXT = "Expert mode shows Motion: home and move the axes by hand. Day-to-day printing never needs it.\n"
  + "Pygmy can't see where the head is: the printer doesn't report its position. Pygmy only knows the model's limits and the moves it sent itself. A move made from the printer screen is invisible to Pygmy.\n"
  + "Pygmy refuses moves before homing, Z below 1 mm, X/Y below Z 10 mm, the filament cutter corner, and moves while printing. It still can't see objects left on the plate or a head moved by hand.\n"
  + "Moves are G-code sent straight to your printer: a wrong move can damage it. Watch the camera while moving. You use this at your own risk.";
let expert = false;
let jogFree = false;
function applyExpert() {
  $("xyzbtn").hidden = !(expert || jogFree);
  if (!(expert || jogFree)) $("xyz").hidden = true;
  if (!$("opts").hidden || !$("sets").hidden) paintOpts();
}
function setExpert(on) {
  expert = !!on;
  try { localStorage.setItem("pygmy.expert", expert ? "1" : "0"); } catch (e) { expert = false; }
  applyExpert();
}
try { expert = localStorage.getItem("pygmy.expert") === "1"; } catch (e) { expert = false; }
applyExpert();
function toggleExpert() {
  if (expert) return setExpert(false);
  if (info && info.tested === false) return toast("Not tested on this model yet");
  ask("Turn on Expert mode?", { text: EXPERT_TEXT }, "Turn on", false, async () => {
    try { await rpc("set_expert", { enabled: true }); setExpert(true); } catch (e) { toast(e.message); }
  });
}
const renderBase = render;
render = s => { renderBase(s); try { paintExtra(s); } catch (e) {} };
// AMS as the printer app shows it: small units in the Spool tile, the full unit in Filament. Read live, up to 4 units.
let amsSel = 0;
const slotCol = sl => sl.empty || !sl.color || !/^[0-9a-fA-F]{6}/.test(sl.color) ? "#8e9196" : "#" + sl.color.slice(0, 6);
function spoolSvg(c) {
  return `<svg viewBox="0 0 64 90"><rect x="4" y="6" width="50" height="78" rx="10" fill="#9a9da2"/><rect x="10" y="8" width="38" height="74" rx="5" fill="${c}"/>`
    + `<ellipse cx="50" cy="45" rx="10" ry="39" fill="#b4b7bb"/><ellipse cx="50" cy="45" rx="3" ry="7" fill="#3d3f43"/></svg>`;
}
const profName = id => ((info && info.choices && info.choices.spool_profiles) || []).find(x => x.id === id)?.name || "";
function paintAms(s) {
  const units = (s && s.ams_units) || [], ext = (s && s.spool) || {};
  if (slotHold) {
    const sl = units.flatMap(u => u.slots).find(x => x.slot === slotHold.slot);
    if (Date.now() > slotHold.until || !sl || sl.empty || (sl.color === slotHold.color && sl.profile_id === slotHold.profile_id)) slotHold = null;
    else Object.assign(sl, { profile_id: slotHold.profile_id, color: slotHold.color, material: slotHold.material });
  }
  $("amsmini").hidden = !units.length; $("amscard").hidden = !units.length;
  if (!units.length) return;
  const extChip = ext.material ? `<i class="amx" style="background:#${(ext.color || "8e9196").slice(0, 6)}" title="External"></i>` : "";
  $("amsmini").innerHTML = units.map(u => `<i class="amu">${u.slots.map(sl => `<b class="${sl.active ? "on" : ""}" style="background:${slotCol(sl)}"></b>`).join("")}</i>`).join("") + extChip;
  const active = units.flatMap(u => u.slots).find(sl => sl.active);
  $("spoolv").innerHTML = active ? `${esc(active.material)}<small> ${active.slot}</small>` : "AMS";
  amsSel = Math.min(amsSel, units.length - 1);
  $("amstabs").innerHTML = units.map((u, i) => `<button class="${i === amsSel ? "sel" : ""}" data-u="${i}"><i class="amu">${u.slots.map(sl => `<b style="background:${slotCol(sl)}"></b>`).join("")}</i></button>`).join("")
    + (ext.material ? `<button class="ext" data-t="ext">EXT</button>` : "");
  const u = units[amsSel];
  const uname = u.unit.length === 1 ? `AMS-${u.unit}` : "AMS HT";
  $("amsname").textContent = uname + (u.model && u.model !== "AMS" && u.model !== uname ? ` · ${u.model}` : "");
  // The printer reports 5 = driest; the app shows it as A (dry) to E (wet).
  $("amshum").textContent = u.humidity ? `💧 ${"EDCBA"[u.humidity - 1] || "?"}` : "";
  $("amsspools").innerHTML = u.slots.map(sl => `<div class="${sl.active ? "on" : ""}${sl.slot === editSlot ? " edit" : ""}" data-slot="${sl.slot}" role="button" title="Edit ${sl.slot}"><div class="mat">${sl.empty ? "Empty" : esc(sl.material)}</div>
    <div class="sp">${spoolSvg(slotCol(sl))}<span class="lab">${sl.slot}</span></div>
    ${spoolCap(sl)}`
    + (sl.bay || (u.dryer && u.dryer.per_bay) ? `<div class="bayc">${sl.bay ? bayCap(sl.bay) : ""}</div>` : "")
    + (sl.bay && u.dryer && u.dryer.per_bay ? (sl.bay.drying ? `<button class="btn stop" data-bstop="${sl.bay.n}">Stop</button>` : !sl.empty ? `<button class="btn" data-bdry="${sl.bay.n}">Dry</button>` : "") : "") + `</div>`).join("");
  // AMS 2 Pro and AMS HT have a heater: dry them here, or watch the time left.
  const dl = u.dryer ? `<span class="note" style="margin:0">${esc(u.dryer.name)}${u.dryer.text ? " · " + esc(u.dryer.text) : ""}</span>` : "";
  $("amsdry").innerHTML = dl + (!u.can_dry ? (u.dryer && !u.dryer.per_bay ? (u.dryer.drying ? `<button class="btn stop" id="dstopbtn">Stop</button>` : `<button class="btn" id="ddrybtn">Dry</button>`) : "") : u.drying
    ? `<span class="note" style="margin:0">Drying · ${dryLeft(u.dry_time)}</span><button class="btn" id="drystop">Stop</button>`
    : `<button class="btn" id="drybtn">Dry</button>`);
}
const dryLeft = m => m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m} min`;
let drySel = 0;
$("amstabs").onclick = e => {
  const b = e.target.closest("[data-u]");
  if (b) { amsSel = Number(b.dataset.u); paintAms(last); }
  if (e.target.closest("[data-t=ext]")) { editSlot = null; paintAms(last); loadFil(); $("fedit").scrollIntoView({ behavior: "smooth" }); }
};
$("fread").onclick = () => editSlot && act(() => rpc("read_filament", { slot: editSlot, idempotency_key: key() }), `Reading ${editSlot}: the spool turns`);
$("amsspools").onclick = e => {
  const bt = e.target.closest("[data-bdry],[data-bstop]");
  if (bt) {
    const u = ((last || {}).ams_units || [])[amsSel], a = u && u.dryer && dryerAcc(u.dryer.id);
    if (!a) return toast("This dryer is not available right now: check Home Assistant in Settings");
    if (bt.dataset.bstop) return dryStop(a, Number(bt.dataset.bstop));
    const bay = a.bays.find(b => b.bay === Number(bt.dataset.bdry));
    if (!bay) return toast(`Bay ${bt.dataset.bdry} of ${a.name} is not reported by Home Assistant right now`);
    return openDry(a, bay);
  }
  const d = e.target.closest("[data-slot]"); if (!d) return;
  editSlot = d.dataset.slot; paintAms(last); paintEditor(); $("fedit").scrollIntoView({ behavior: "smooth" });
};
$("amsdry").onclick = e => {
  const u = ((last || {}).ams_units || [])[amsSel]; if (!u) return;
  if (e.target.id === "ddrybtn" || e.target.id === "dstopbtn") {  // one-bay dryer feeding an AMS that cannot dry itself
    const a = dryerAcc(u.dryer.id);
    if (!a || !(a.bays || []).length) return toast("This dryer is not available right now: check Home Assistant in Settings");
    return e.target.id === "dstopbtn" ? dryStop(a, a.bays[0].bay) : openDry(a, a.bays[0], u.dryer.suggest);  // guarded above: bays is not empty
  }
  if (e.target.id === "drystop") act(() => rpc("ams_dry", { unit: u.unit, action: "stop", idempotency_key: key() }, false), "Drying stopped");
  if (e.target.id === "drybtn") {
    drySel = amsSel;
    const temps = u.model === "AMS HT" ? [45, 50, 55, 60, 65, 70, 75, 80, 85] : [45, 50, 55, 60, 65];
    $("drytitle").textContent = `Dry AMS ${u.unit}`;
    const sg = u.suggest, st = sg && sg.temp != null ? temps.filter(t => t <= sg.temp).pop() ?? temps[0] : 55, sh = sg && sg.hours != null ? Math.min(24, Math.max(1, Math.floor(sg.hours))) : 8;
    $("drytemp").innerHTML = temps.map(t => `<option${t === st ? " selected" : ""}>${t}</option>`).join("");
    $("dryhours").innerHTML = Array.from({ length: 24 }, (_, i) => `<option${i + 1 === sh ? " selected" : ""}>${i + 1}</option>`).join("");
    $("drywhy").hidden = !(sg && sg.why); $("drywhy").textContent = sg && sg.why || "";
    $("dry").hidden = false;
  }
};
$("drygo").onclick = () => {
  const u = ((last || {}).ams_units || [])[drySel]; if (!u) return;
  const t = Number($("drytemp").value), h = Number($("dryhours").value);
  if (!confirm(`Dry AMS ${u.unit} at ${t} °C for ${h} h?`)) return;
  $("dry").hidden = true;
  act(() => rpc("ams_dry", { unit: u.unit, action: "start", temp: t, hours: h, idempotency_key: key() }, false), `Drying AMS ${u.unit}`);
};
$("dryclose").onclick = () => { $("dry").hidden = true; };
// The person looked at the plate (or the camera) and says it is free: the next print may start.
$("platefree").onclick = () => act(() => rpc("plate_cleared", {}), "Plate marked clear");
// printer undefined = the current printer (today's behaviour); the Overview passes its card's alias.
function answerTap(b, printer) {
  if (busy) return;  // a second tap while the first is being sent would answer twice
  const { code, label } = b.dataset, action = +b.dataset.id, pr = printer ? { printer } : {};
  const send = () => act(async () => {
    const r = await rpc("prepare_answer", { code, action, ...pr });
    await rpc("confirm_answer", { token: r.confirm_token, idempotency_key: key(), ...pr });
  }, `Sent: ${label}`);
  // Tap = the yes; a safety prompt asks first because the printer may be waiting on a physical check.
  return b.dataset.sec === "1" ? ask(label + "?", { text: "The printer is asking for a safety check. Answer only if you looked." }, label, false, send) : send();
}
// Card quick commands: same RPCs as the Printer tab, sent to the card's printer (printer: alias overrides PRINTER).
const OVSEND = new Set();
async function ovCmd(c, card, alias) {
  if (busy || OVSEND.has(alias)) return;  // a second tap while sending must not send twice
  OVSEND.add(alias);
  card.querySelectorAll("button").forEach(x => { x.disabled = true; });
  const pr = { printer: alias }, cmd = c.dataset.ov;
  const done = () => { OVSEND.delete(alias); delete OV.html[alias]; ovFetch(alias); };
  try {
    if (cmd === "pause") await act(() => rpc("pause", { idempotency_key: key(), ...pr }), "Paused");
    else if (cmd === "resume") await act(() => rpc("resume", { idempotency_key: key(), ...pr }), "Resumed");
    else if (cmd === "light") {
      const on = c.dataset.on !== "1";
      await rpc("set_light", { on, ...pr });
      // Show the new state now; the printer reports it a moment later, so refresh after that.
      c.dataset.on = on ? 1 : 0; c.textContent = `Light ${on ? "on" : "off"}`;
      card.querySelectorAll("button").forEach(x => { x.disabled = false; });
      return setTimeout(done, 1500);
    }
    else if (cmd === "stop") {
      const r = await rpc("prepare_stop", { ...pr });
      // The dialog is open: the card is usable again; Yes sends once (the dialog closes), No just leaves it.
      ask(`Stop ${nameOf(alias)}?`, r, "Yes, stop", true,
        t => act(() => rpc("confirm_stop", { token: t, idempotency_key: key(), ...pr }), "Print stopped").finally(done));
      OVSEND.delete(alias); delete OV.html[alias]; return ovFetch(alias);
    }
  } catch (e) { toast(e.message); }
  done();
}
$("tab-ov").addEventListener("click", e => {
  const card = e.target.closest(".ovcard");
  if (!card || e.target.closest("button:disabled")) return;  // a tap on a locked button must not open the printer
  const b = e.target.closest("[data-al]"), alias = card.dataset.p, c = e.target.closest("[data-ov]");
  if (c) return ovCmd(c, card, alias);
  if (b && b.dataset.al === "answer") {
    if (busy) return;
    // Plain answers: lock the card's buttons now so a second tap can't send again; safety ones are guarded by ask().
    if (b.dataset.sec !== "1") card.querySelectorAll("[data-al]").forEach(x => { x.disabled = true; });
    return Promise.resolve(answerTap(b, alias)).finally(() => { delete OV.html[alias]; ovFetch(alias); });
  }
  selectPrinter(alias);
  document.querySelector('.tabs [data-t="main"]').click();
});
$("alert").onclick = e => {
  const b = e.target.closest("[data-al]"); if (!b) return;
  if (b.dataset.al === "answer") return answerTap(b);
  const go = { clear: () => rpc("clear_errors", { idempotency_key: key() }), nospag: () => rpc("dismiss_spaghetti", {}),
               pause: () => rpc("pause", { idempotency_key: key() }),
               ignore: () => rpc("ignore", { idempotency_key: key() }) }[b.dataset.al];
  act(go, { clear: "Dismissed", nospag: "Alarm off for this print", pause: "Pausing",
            ignore: "Ignoring the warning" }[b.dataset.al]);
};
const renderAmsBase = render;
render = s => { renderAmsBase(s); try { paintAms(s); } catch (e) {} };
async function spool() {
  if (token && !document.hidden) try {
    const f = ((await rpc("printer_info", {})).filaments || [])[0];
    const g = f && f.grams_remaining;
    if ($("amsmini").hidden) $("spoolv").innerHTML = !f ? "None" : `${f.material || "?"}<small> ${g == null ? "" : Math.round(g) + " g"}</small>`;
    // ponytail: ring assumes a 1 kg spool; use the real spool weight once Pygmy tracks it.
    $("spoolring").setAttribute("stroke-dasharray", `${g == null ? 0 : Math.min(100, g / 10)} 100`);
    if (f && f.color) $("spoolring").setAttribute("stroke", "#" + f.color.slice(0, 6));
  } catch (e) {}
  setTimeout(spool, 30000);
}
// No key yet: only the key sheet. The printers come once it is saved (no empty picker on top of it).
let loops = false;  // a second key (the first was wrong) must not start a second poll loop
const firstLoad = () => syncPrinters().finally(() => {
  if (token && !PRINTERS.length) showPrinters();
  if (!loops) { loops = true; spool(); poll(); camera(); }
});
if (PAIR) { $("key").value = PAIR; $("save").onclick(); } else if (token) firstLoad();
