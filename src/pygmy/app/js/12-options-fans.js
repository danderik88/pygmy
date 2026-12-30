// Fans, Spool and Options tiles (status carries fans/xcam/options; the spool comes from printer_info).
const OPT_NAMES = { spaghetti_detector: "Spaghetti detection", first_layer_inspector: "First layer inspection",
  buildplate_marker_detector: "Plate marker check", printing_monitor: "AI print monitor", allow_skip_parts: "Skip objects",
  pileup_detector: "Pile-up detection", clump_detector: "Nozzle clump detection", airprint_detector: "Air printing detection",
  auto_recovery: "Recover from step loss", sound_enable: "Printer sounds", filament_tangle_detect: "Filament tangle detection", pygmy_spaghetti: "Spaghetti alarm (Pygmy)", pygmy_spaghetti_pause: "Pause on spaghetti", pygmy_start_photo: "Photo check on start" };
let extra = {};
function optLabel(k) {  // Klipper runout sensors carry their own name and say whether filament is in
  if (!k.startsWith("filament_sensor:")) return OPT_NAMES[k] || k;
  const name = k.slice(16), det = (extra.filament_sensors || {})[name];
  return `Filament sensor ${esc(name.replace(/_/g, " "))}<small class="note"> · ${det ? "filament in" : "no filament"}</small>`;
}
function optList() {
  const x = extra.xcam || {}, o = extra.options || {};
  return [...Object.keys(x).filter(k => OPT_NAMES[k] && typeof x[k] === "boolean").map(k => [k, held("opt:" + k, x[k]), "set_detector", "module"]),
          ...Object.keys(o).filter(k => typeof o[k] === "boolean").map(k => [k, held("opt:" + k, o[k]), "set_print_option", "option"])];
}
function paintExtra(s) {
  extra = s || {};
  // Like the Fans panel: show the speed just asked for until the printer reports it (~10 s later).
  const want = fanWant.part, part = want && Date.now() < want.until ? want.v : (s.fans || {}).part;
  $("fanv").innerHTML = part == null ? "–" : `${part}<small> %</small>`;
  $("fanico").style.setProperty("--spin", part ? (1.6 - part / 100 * 1.3).toFixed(2) + "s" : "0s");
  const opts = optList(), on = opts.filter(o => o[1]).length;
  $("optv").innerHTML = opts.length ? `${on}<small> of ${opts.length} on</small>` : "–";
  $("optdots").innerHTML = opts.map(o => `<i class="${o[1] ? "on" : ""}"></i>`).join("");
  if (!$("fans").hidden) paintFans();
  paintAccTiles();
  // The status poll repaints Options every 2 s: never while someone is typing in one of its fields.
  if ((!$("opts").hidden || !$("sets").hidden) && !typingInOpts()) paintOpts();
}
// The A1 reports a new fan speed seconds later: show what was asked until it does, and never repaint under a finger.
const fanWant = {};
function paintFans() {
  // The fans this model really has, from its profile (the A1 has only the part fan and echoes it in aux/chamber).
  if ($("fanrows").querySelector("input[data-drag]")) return;
  const f = { ...(extra.fans || {}) };
  for (const [k, w] of Object.entries(fanWant)) {
    // The printer reports 0-15, so a reading within one step (~7 %) means the printer took it.
    // The first report after a command echoes the target, then the real spin-down (40, 10, 0): hold 8 s at least.
    if (Date.now() < w.until && (Date.now() < w.until - 12000 || !(Math.abs((f[k] ?? -99) - w.v) <= 7))) f[k] = w.v; else delete fanWant[k];
  }
  $("fanrows").innerHTML = (((info || {}).profile || {}).fans || ["part"]).map(k =>
    `<div class="row"><span style="width: 70px">${k[0].toUpperCase() + k.slice(1)}</span><input type="range" min="0" max="100" step="10" value="${f[k] || 0}" data-fan="${k}"><b style="width: 48px; text-align: right">${f[k] ?? "–"} %</b></div>`).join("");
  for (const r of $("fanrows").querySelectorAll("input")) {
    r.onpointerdown = () => r.dataset.drag = "1";
    r.onpointerup = r.onpointercancel = () => setTimeout(() => delete r.dataset.drag, 300);  // A tap with no change fires no change event.
    r.oninput = () => { r.dataset.drag = "1"; r.nextElementSibling.textContent = r.value + " %"; };
    r.onchange = () => (delete r.dataset.drag, fanWant[r.dataset.fan] = { v: Number(r.value), until: Date.now() + 20000 }, act(() => rpc("set_fan", { fan: r.dataset.fan, percent: Number(r.value), idempotency_key: key() }), `Fan ${r.value} %`));
  }
}
