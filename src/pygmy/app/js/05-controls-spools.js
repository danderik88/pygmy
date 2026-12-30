// Camera / print-preview pager: page 2 is the image of the job printing now, fetched once per job name.
const pages = $("pages"), pdots = $("pdots");
let prevJob = "";
function showPreview(png) {
  $("prevpage").hidden = $("pdots").hidden = !png;
  if (png) $("previmg").src = "data:image/png;base64," + png;
  else $("previmg").removeAttribute("src");
  if (!png) pages.scrollLeft = 0;
  pdots.querySelectorAll("i").forEach((d, n) => d.classList.toggle("on", n === 0));
}
function previewFor(s) {
  const active = ["RUNNING", "PAUSE"].includes(s.state), job = active ? (s.subtask_name || "") : "";
  if (!job) { if (prevJob) { prevJob = ""; showPreview(null); } return; }
  if (job === prevJob) return;
  prevJob = job;
  rpc("print_preview", {})
    .then(r => { if (prevJob === job) showPreview(r && r.png ? r.png : null); })
    .catch(() => { if (prevJob === job) showPreview(null); });
}
pages.addEventListener("scroll", () => {
  const i = Math.round(pages.scrollLeft / pages.clientWidth);
  pdots.querySelectorAll("i").forEach((d, n) => d.classList.toggle("on", n === i));
}, { passive: true });

// The printer reports a change ~10 s late: show what was asked until it reports it (or 10 s pass).
var holds = {}; // var: render() may run before this line
function hold(k, v) { holds[k] = { v, until: Date.now() + 10000 }; }
function held(k, v) {
  const h = holds[k];
  if (!h || Date.now() > h.until || h.v === v) { delete holds[k]; return v; }
  return h.v;
}
// The attention card: the printer's own answers per prompt, Dismiss / Ignore for the rest, the spaghetti alarm.
function alertHtml(s) {
  const items = (s.attention || []).filter(a => a.description), sp = (s.spaghetti || {}).verdict;
  const withAns = items.filter(a => (a.answers || []).length), plain = items.filter(a => !(a.answers || []).length).map(a => a.description);
  // A warning the pause stopped on can be ignored (the print continues); anything else is only dismissed.
  const ignoring = s.state === "PAUSE" && s.print_error;
  // The printer's own buttons for a prompt (Done / Retry...): one button per answer, the first is the primary one.
  const ansHtml = withAns.map(a => `<p>${esc(a.description)}</p><div class="aacts">${a.answers.map((b, i) =>
    `<button class="btn${i ? "" : " primary"}" data-al="answer" data-code="${esc(a.code)}" data-id="${+b.id}" data-label="${esc(b.label)}" data-sec="${a.handling === "sicurezza" ? 1 : 0}">${esc(b.label)}</button>`).join("")}</div>`).join("");
  return ansHtml + (plain.length ? `<p>${esc(plain.join(" · "))}</p><div class="aacts">${ignoring
    ? `<button class="btn" data-al="ignore">Ignore warning</button>`
    : `<button class="btn" data-al="clear">Dismiss</button>`}</div>` : "")
    + (["warning", "failure"].includes(sp) ? `<p>🍝 Possible spaghetti${sp === "failure" ? ", likely failed" : ""}: check the camera.</p>
      <div class="aacts"><button class="btn" data-al="nospag">Not spaghetti</button>${s.state === "RUNNING" ? `<button class="btn" data-al="pause">Pause</button>` : ""}</div>` : "");
}
async function act(fn, ok) {
  busy = true; render(last);
  try { await fn(); if (ok) toast(ok); } catch (e) { toast(e.message, 12000); }  // a refusal is long and says why: leave time to read it
  busy = false; try { render(await rpc("status", {})); } catch (e) {}
}

// ponytail: optimistic flip held 10 s, because the printer's report lags and stale polls would flip it back
var lightHold = null; // var: render() may run before this line
function paintLights() {
  const lights = (last || {}).lights || [];
  $("lightrows").innerHTML = lights.map(l =>
    `<div class="row"><span>${esc(l.label || l.name)}</span><button class="sw ${l.on ? "on" : ""}" data-light="${esc(l.name)}" data-v="${!!l.on}"></button></div>`).join("");
  for (const b of $("lightrows").querySelectorAll("[data-light]")) b.onclick = async () => {
    const on = b.dataset.v !== "true"; b.classList.toggle("on", on); b.dataset.v = String(on);
    try { await rpc("set_light", { on, light: b.dataset.light }); } catch (e) {
      b.classList.toggle("on", !on); b.dataset.v = String(!on); toast(e.message);
    }
  };
}
$("light").onclick = async () => {
  const lights = (last || {}).lights || [];
  if (lights.length > 1) { paintLights(); $("lights").hidden = false; return; }
  const on = !last.chamber_light; lightHold = { on, until: Date.now() + 10000 }; render(last);
  try { await rpc("set_light", { on }); } catch (e) { lightHold = null; last.chamber_light = !on; render(last); toast(e.message); }
};
$("pause").onclick = () => last.state === "PAUSE"
  ? act(() => rpc("resume", { idempotency_key: key() }), "Resumed")
  : act(() => rpc("pause", { idempotency_key: key() }), "Paused");
// Two-step commands: Pygmy's prepare gives a summary (and a plate photo), the tap on Yes is the confirmation.
function ask(title, r, yes, danger, then, no = "Cancel", onNo = null) {
  $("ctitle").textContent = title; $("csum").textContent = r.text || ""; // r.summary is Pygmy's Italian text for agents
  $("cphoto").hidden = !r.photo_url; if (r.photo_url) $("cphoto").src = new URL(r.photo_url).pathname;  // same server, whatever name the phone used
  pnPreview(null, $("cthumb"));  // a start-print dialog puts its own plate image back below
  if (r.thumb) { $("cthumb").src = "data:image/png;base64," + r.thumb; $("cthumb").hidden = false; }
  paintSpools(r);
  $("cno").textContent = no; offNo = onNo;
  $("cyes").textContent = yes; $("cyes").className = "btn " + (danger ? "stop" : "primary");
  const go = () => then(r.confirm_token, spoolChoice());
  askAgain = () => { onYes = go; $("confirm").hidden = false; };  // same sheet, same choices: pick again
  onYes = go; $("confirm").hidden = false;
}
// Spools of a print start: one row per colour of the plate, the chosen tray in a menu (fixed: nothing to choose).
const trayText = t => [t.type, colourName(t.color), t.label].filter(Boolean).join(" · ");
function paintSpools(r) {
  const el = $("cspools"), feed = r.feed || [], trays = r.trays || [];
  el.hidden = !feed.length;
  el.innerHTML = !feed.length ? "" : "<b>Spools</b>" + feed.map(f => {
    const want = `<i class="colsq" style="background:${MODELCOL(f.color)}"></i><span>${esc(f.type || "?")}</span> →`;
    if (r.fixed) {
      const t = trays.find(x => x.slot === f.slot);
      return `<div class="cspool">${want}<span class="fixed">${esc(t ? trayText(t) : "External spool")}</span></div>`;
    }
    // Only a tray of the colour's material can print it; no such tray loaded blocks the start.
    const preset = f.slot || "", known = trays.some(t => t.slot === preset);
    const other = t => !!(f.type && t.type && t.type.toUpperCase() !== f.type.toUpperCase());
    const head = !preset ? `<option value="" disabled selected>Load ${esc(f.type || "the filament")} in the AMS</option>`
      : known ? "" : `<option value="${esc(preset)}" disabled selected>Choose a spool</option>`;
    const opts = head + trays.map(t => {
      const off = t.empty || other(t);
      const text = t.empty ? `${t.label} · empty` : other(t) ? `${t.label} · ${t.type}` : trayText(t) + (t.slot === f.auto ? " (best match)" : "");
      return `<option value="${esc(t.slot)}"${t.slot === preset ? " selected" : ""}${off ? " disabled" : ""}>${esc(text)}</option>`;
    }).join("");
    const need = `Colour ${f.index + 1} needs ${f.type || "its filament"}: load it in the AMS`;
    return `<label class="cspool${preset && known ? "" : " bad"}">${want}<select data-preset="${esc(preset)}" data-need="${esc(need)}">${opts}</select></label>`;
  }).join("");
  for (const s of el.querySelectorAll("select")) s.onchange = checkSpools;
  checkSpools();
}
// Start stays off until every colour has a spool of its material; the note under the block says what is missing.
function checkSpools() {
  const bad = [...$("cspools").querySelectorAll("select")].filter(s => {
    const o = s.options[s.selectedIndex], no = !s.value || !o || o.disabled;
    s.parentNode.classList.toggle("bad", no);
    return no;
  });
  $("cspoolnote").textContent = bad.map(s => s.dataset.need).join("\n");
  $("cspoolnote").hidden = !bad.length;
  $("cyes").disabled = bad.length > 0;
}
// The spools to send: null when every menu still shows its preset (the server then uses its own choice).
// A row with no preset counts as changed once picked (value differs from the empty preset).
function spoolChoice() {
  const sel = [...$("cspools").querySelectorAll("select")];
  return sel.some(s => s.value !== s.dataset.preset) ? sel.map(s => s.value) : null;
}
// A refused spool choice keeps the token: the sheet comes back so another spool can be picked (the toast says why).
async function confirmStart(args, slots) {
  const again = askAgain;  // this sheet's, even if another question opens while the printer answers
  try { return await rpc("confirm_print_start", slots ? { ...args, slots } : args); }
  catch (e) { if (slots && /^Can't start on /.test(e.message) && again) again(); throw e; }
}
$("stop").onclick = () => act(async () => ask("Stop the print?", await rpc("prepare_stop", {}), "Yes, stop", true,
  t => act(() => rpc("confirm_stop", { token: t, idempotency_key: key() }), "Print stopped")));
