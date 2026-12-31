const opts = (id, items, cur, label = x => x) => $(id).innerHTML = items.map(x =>
  `<button class="opt${String(x) === String(cur) ? " on" : ""}" data-v="${esc(x)}">${esc(label(x))}</button>`).join("");
const COLORS = [["FFFFFFFF", "White"], ["000000FF", "Black"], ["8E9089FF", "Grey"], ["C12E1FFF", "Red"], ["FF6A13FF", "Orange"],
  ["F4EE2AFF", "Yellow"], ["00AE42FF", "Green"], ["0A2989FF", "Blue"], ["5E43B7FF", "Purple"], ["1FB5A5FF", "Turquoise"]];
const NOZZLE_TYPE = { stainless_steel: "Stainless steel", hardened_steel: "Hardened steel" };
// Display only: the value sent to the server stays "High Temp Plate".
const plateLabel = v => v === "High Temp Plate" ? "Smooth PEI / High Temp Plate" : v;

// ponytail: same 10 s optimistic hold as the light; the printer reports the new spool a few seconds late
var spoolHold = null;
function holdSpool(info) {
  const h = spoolHold, sp = info.filaments[0];
  if (!h || Date.now() > h.until) { spoolHold = null; return info; }
  if (sp && sp.profile_id === h.profile_id && (sp.color || "").toUpperCase().slice(0, 6) === h.color.slice(0, 6)) { spoolHold = null; return info; }
  info.filaments[0] = { ...(sp || {}), profile_id: h.profile_id, color: h.color, material: (sp && sp.material) || h.profile_id };
  return info;
}
// Vendor first (the maker's own profiles on top, Generic at the end), then sorted by material then name.
// Orca Cloud: the slicer runs OrcaSlicer, the user signs in once in its own window,
// then Pygmy keeps the filaments and the user's process profiles up to date by itself.
let cloudEmail = false, cloudStatus = null;
// The summary line in the Settings sheet; updated in place so a repaint never wipes what is being typed.
function cloudSummary() {
  const el = document.querySelector('#setrows [data-sec="orca"] summary .note');
  if (el) el.textContent = cloudStatus ? (cloudStatus.logged_in ? "signed in" : "not signed in") : "";
}
async function paintCloud() {
  const box = $("orcacloud");
  if (!box) return;
  let c;
  try { c = await rpc("orca_cloud", {}); } catch (e) { box.innerHTML = ""; cloudStatus = null; cloudSummary(); return; }
  cloudStatus = c; cloudSummary();
  box.innerHTML = c.logged_in
    ? `<p class="note">Signed in. Your filaments appear in the Filament list and your print profiles in Print now → Custom.</p>`
      + `<p class="note">${c.filaments} filament${c.filaments === 1 ? "" : "s"}, ${c.processes} print profile${c.processes === 1 ? "" : "s"}</p>`
      + `<button class="btn" data-act="orcacloudlogout">Sign out of Orca Cloud</button>`
    : c.login_state === "link" && c.login_link
      ? `<p class="note"><b>1.</b> Open the sign-in page and sign in.</p>`
        + `<a class="btn primary" href="${esc(c.login_link)}" target="_blank" rel="noopener">Open sign-in page</a>`
        + `<p class="note"><b>2.</b> At the end your browser says it cannot connect to "localhost". That is expected: copy the whole address from the address bar (on an iPhone tap the bar first to see all of it) and paste it here.</p>`
        + `<input id="orcacloudurl" type="url" placeholder="http://localhost:…/callback?…" autocapitalize="off" autocorrect="off" spellcheck="false">`
        + `<button class="btn primary" data-act="orcacloudpaste">Finish</button><button class="btn" data-act="orcaclouddone">Cancel</button>`
      : c.login_state === "starting"
        ? `<p class="note">Preparing the sign-in, this takes up to a minute…</p>`
        : cloudEmail
          ? `<p class="note">Sign in with your Orca Cloud email. Your password goes to your own Pygmy, which types it into OrcaSlicer and does not store it.</p>`
            + `<input id="orcaemail" type="email" placeholder="Email" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false">`
            + `<input id="orcapass" type="password" placeholder="Password" autocomplete="off">`
            + `<button class="btn primary" data-act="orcacloudemail">Sign in</button>`
            + `<button class="btn" data-act="orcacloudemailback">Back</button>`
          : `<p class="note">Sign in to Orca Cloud once and your OrcaSlicer profiles stay up to date here by themselves. Best done on a computer.</p>`
            + (c.login_state === "failed" ? `<p class="note">${esc(c.login_error || "The sign-in did not start")}. Try again.</p>` : "")
            + ["google", "apple", "github"].map(p => `<button class="btn" data-act="orcacloudlogin:${p}">Continue with ${p[0].toUpperCase() + p.slice(1)}</button>`).join("")
            + `<button class="btn" data-act="orcacloudemailform">Continue with email</button>`;
}
async function cloudWait(done, secs) {
  for (let i = 0; i < secs / 2; i++) {
    const c = await rpc("orca_cloud", {}, false);
    if (done(c)) return c;
    await new Promise(r => setTimeout(r, 2000));
  }
  return null;
}
const vrank = v => v === "My Orca profiles" ? -1 : v[0] === "B" ? 0 : v === "Generic" ? 2 : 1;
var fromPrinter = "";  // material only the printer reports (nothing saved): the placeholder says why
function paintProfiles(cur, PH) {
  const prof = info.choices.spool_profiles, byVendor = {};
  for (const p of prof) (byVendor[p.vendor] ||= []).push(p);
  const vendors = Object.keys(byVendor).sort((a, b) => vrank(a) - vrank(b) || a.localeCompare(b));
  const chosen = prof.find(p => p.id === cur), vendor = chosen ? chosen.vendor : vendors[0];
  $("fvendor").innerHTML = vendors.map(v => `<option value="${esc(v)}"${v === vendor ? " selected" : ""}>${esc(v)}</option>`).join("");
  $("fprof").innerHTML = (chosen ? "" : `<option value="">${esc(PH ? PH + " (from printer): choose its profile" : "Choose…")}</option>`) + (byVendor[vendor] || []).map(p =>
    `<option value="${esc(p.id)}"${p.id === cur ? " selected" : ""}>${esc(p.name)}</option>`).join("");
}
$("fvendor").onchange = e => {
  $("fprof").innerHTML = `<option value="">${esc(fromPrinter ? fromPrinter + " (from printer): choose its profile" : "Choose…")}</option>` + info.choices.spool_profiles
    .filter(p => p.vendor === e.target.value)
    .map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("");
};
// What the external spool fields show: the saved spool, else what the printer itself reports (status.external_spool: state = material, color = "#RRGGBB").
function extSpoolShow(sp, ext) {
  if (sp && sp.material) return { material: sp.material, color: sp.color || "" };
  const e = ext || {}, mat = e.state && e.state !== "empty" ? e.state : "";
  return { material: mat, color: mat && /^#[0-9a-f]{6}$/i.test(e.color || "") ? e.color.slice(1).toUpperCase() + "FF" : "" };
}
async function loadFil() {
  const who = PRINTER;
  let inf; try { inf = await rpc("printer_info", {}); } catch (e) { if (who === PRINTER) toast(e.message); return; }
  if (who !== PRINTER) return;  // a slow answer from the printer just left must not paint over the new one
  info = holdSpool(inf);
  let st = null; try { st = await rpc("status", {}); } catch (e) {}
  if (who !== PRINTER) return;
  const c = info.choices, sp0 = info.filaments[0] || {}, prof = c.spool_profiles;
  const own = extSpoolShow(sp0, st && st.external_spool), sp = sp0.material ? sp0 : { ...sp0, color: own.color };
  paintHead(info);
  const pname = (prof.find(x => x.id === sp.profile_id) || {}).name;
  $("fspool").textContent = sp.material ? `${pname || sp.material}${sp.grams_remaining != null ? ` · ${Math.round(sp.grams_remaining)} g left` : ""}` : "No filament loaded";
  // Filament picker in two steps: vendor, then that vendor's filaments (Orca order: material, then name).
  fromPrinter = sp0.material ? "" : own.material;
  paintProfiles(sp.profile_id, fromPrinter);
  const cur = (sp.color || "").toUpperCase();
  $("fcol").innerHTML = (COLORS.some(x => x[0] === cur) ? "" : `<option value="">${cur ? "Custom #" + esc(cur.slice(0, 6)) : "Choose…"}</option>`)
    + COLORS.map(([h, n]) => `<option value="${h}"${h === cur ? " selected" : ""}>${n}</option>`).join("");
  $("fpick").value = "#" + (cur || "FFFFFFFF").slice(0, 6).toLowerCase();
  opts("fdia", c.nozzle_diameters, info.nozzle.diameter, x => x + " mm");
  opts("ftype", c.nozzle_types, info.nozzle.type, x => NOZZLE_TYPE[x] || x);
  opts("fplate", c.plate_types, info.plate_type, plateLabel);
  paintEditor();
}
// Nozzle tile: the real toolhead of the selected printer model, drawn from photos of each model.
// The filament runs in the loaded spool's colour and is hidden when nothing is loaded.
const HEAD = (() => {
  const RAIL = "#a3a8ae";
  // Extruded filament: a strand from the nozzle tip that bends onto the plate, over earlier layers.
  const extrude = (x, y) => `<g class="filon">
    <rect x="14" y="${y+11}" width="132" height="2.4" rx="1.2" fill="var(--fil)" opacity=".5"/>
    <rect x="14" y="${y+13.6}" width="132" height="2.4" rx="1.2" fill="var(--fil)" opacity=".35"/>
    <path d="M${x} ${y} q0 8 8 9 h44" fill="none" stroke="var(--fil)" stroke-width="3" stroke-linecap="round"/></g>`;
  const nozzle = (x, y, body) => `<path d="M${x-7} ${y}h14l-4 8h-6z" fill="${body}"/><path d="M${x-2.5} ${y+8}h5l-1 3h-3z" fill="#b8913f"/>`;
  // Filament visible inside a translucent tube.
  const tube = (d, w = 10) => `<path d="${d}" fill="none" stroke="#efefec" stroke-width="${w}" stroke-linecap="round"/>
    <path class="filon" d="${d}" fill="none" stroke="var(--fil)" stroke-width="3.5" stroke-linecap="round" opacity=".7"/>`;
  // Round fan seen through the cover: bezel, blade ring, hub.
  const fan = (cx, cy, bezel, rim) => `<circle cx="${cx}" cy="${cy}" r="30" fill="${rim}"/><circle cx="${cx}" cy="${cy}" r="28" fill="${bezel}"/>
    <circle cx="${cx}" cy="${cy}" r="23.5" fill="#131416"/>
    <circle cx="${cx}" cy="${cy}" r="21" fill="none" stroke="#36383c" stroke-width="2.5" stroke-dasharray="1.2 2.1"/>
    <circle cx="${cx}" cy="${cy}" r="17.5" fill="#202124"/><circle cx="${cx}" cy="${cy}" r="2" fill="#3c3d41"/>`;

  const HEADS = {
    // A1 / A1 mini: light cover on a bracket with two screws, PTFE coupler on top, round window with the
    // amber hotend fan, cutter lever on the right, dark lower part with "Caution hot" hotend and side lobes.
    a1head: a1Head(0, "#4b4d51"), h2s: a1Head(9, "#cfd0d2"),

    // X1 / X1C / X1E: white cover with rounded shoulders, open top frame with the tube,
    // fan in a silver bezel, black lower band with two feet and the micro lidar box on the right.
    x1: `<rect x="0" y="96" width="160" height="7" rx="3.5" fill="${RAIL}"/><rect x="0" y="130" width="160" height="7" rx="3.5" fill="${RAIL}"/>
      ` + tube("M90 0C90 18 84 26 80 44") + `
      <path d="M36 52q0-14 14-14h60q14 0 14 14v108H36z" fill="url(#gPale)" stroke="#bfc2c6"/>
      <rect x="58" y="38" width="44" height="12" rx="3" fill="#cfcdc7"/>
      <path d="M128 58v40" stroke="#d9d7d2" stroke-width="4" stroke-linecap="round"/>
      ` + fan(80, 104, "#c3c5c8", "#a9acb0") + `
      <rect x="34" y="158" width="92" height="22" rx="4" fill="#1d1e21"/>
      <path d="M40 180h26v10h-26zM94 180h26v10h-26z" fill="#1d1e21"/>
      <path d="M118 166h22l4 6v14h-26z" fill="#18191b"/><rect x="132" y="171" width="6" height="4" rx="1" fill="#2fbf71" opacity=".8"/>
      ` + nozzle(80, 182, "#26272a") + extrude(80, 193),

    // P2S: very light grey rounded body (P1/X1 too; only the A series is white), filament tube into the top slot, big fan in a white bezel,
    // dark grey lower band, hotend below.
    p2s: `<rect x="0" y="96" width="160" height="7" rx="3.5" fill="${RAIL}"/><rect x="0" y="132" width="160" height="7" rx="3.5" fill="${RAIL}"/>
      ` + tube("M92 0C92 18 84 28 80 46") + `
      <rect x="33" y="40" width="94" height="130" rx="15" fill="url(#gPale)" stroke="#bfc2c6"/>
      <rect x="65" y="43" width="30" height="6" rx="3" fill="#a7a5a0"/>
      ` + fan(80, 106, "#f2f1ed", "#d6d4ce") + `
      <path d="M33 150h94v8q0 16-15 16H48q-15 0-15-16z" fill="#5d5e62"/>
      <rect x="52" y="174" width="56" height="14" rx="3" fill="#3c3d41"/>`
      + nozzle(80, 188, "#26272a") + extrude(80, 199),

    h2d: h2(false), h2c: h2(true),

    // Any other printer (Klipper and the rest): a Stealthburner-style head like the user's reference photo.
    // Faceted teal shell over a black body, hotend fan behind the upper "eye", LED logo, round part-cooling
    // fan below it, black duct and a green LED glow on the plate under the nozzle.
    klipper: `<defs><radialGradient id="gKglow" cx=".5" cy=".5" r=".5"><stop offset="0" stop-color="#3dff8a" stop-opacity=".75"/><stop offset="1" stop-color="#3dff8a" stop-opacity="0"/></radialGradient>
        <linearGradient id="gKbrass" x1="0" x2="1"><stop offset="0" stop-color="#8a6a26"/><stop offset=".45" stop-color="#e2c071"/><stop offset="1" stop-color="#9b7a30"/></linearGradient></defs>
      <rect x="0" y="96" width="160" height="7" rx="3.5" fill="${RAIL}"/><rect x="0" y="130" width="160" height="7" rx="3.5" fill="${RAIL}"/>
      ` + tube("M80 0C80 10 80 16 80 24") + `
      <path d="M52 22h56l8 10v26H44V32z" fill="#1c1d1f"/><path d="M52 22h56l8 10H44z" fill="#2c2d31"/>
      <rect x="62" y="12" width="20" height="12" rx="2" fill="#26272a"/><rect x="100" y="16" width="14" height="22" rx="2" fill="#12937f"/>
      <path d="M44 40h72l14 30-2 82-12 26H44l-12-26-2-82z" fill="#12937f"/>
      <path d="M44 40h72l14 30H30z" fill="#1fb39b"/>
      <path d="M30 70l14 0 6 82-6 26-12-26z" fill="#0d7a69"/><path d="M130 70h-14l-6 82 6 26 12-26z" fill="#0f8572"/>
      <path d="M44 152h72l-6 26H50z" fill="#0f8572"/>
      <path d="M62 52h36l12 24-12 24H62L50 76z" fill="#0b0c0d"/>
      <circle cx="80" cy="76" r="17" fill="#18191b"/>
      <g fill="#2a2c30">${[0, 1, 2, 3, 4, 5, 6].map(k => `<path d="M80 76 C82 69 87 64 93 63 C91 69 87 73 80 76z" transform="rotate(${k * 360 / 7} 80 76)"/>`).join("")}</g>
      <circle cx="80" cy="76" r="4.5" fill="#26272a"/>
      <path d="M74 120l4-8h3l-4 8zM81 120l4-8h3l-4 8z" fill="#5ad8ff"/><path d="M74 120l4-8h3l-4 8zM81 120l4-8h3l-4 8z" fill="none" stroke="#5ad8ff" stroke-width="3" opacity=".25"/>
      <circle cx="80" cy="148" r="20" fill="#0b0c0d"/><circle cx="80" cy="148" r="17" fill="#18191b"/>
      <g fill="#2a2c30">${[0, 1, 2, 3, 4, 5, 6].map(k => `<path d="M80 148 C82 141 87 136 93 135 C91 141 87 145 80 148z" transform="rotate(${k * 360 / 7} 80 148)"/>`).join("")}</g>
      <circle cx="80" cy="148" r="5" fill="#26272a"/>
      <g fill="#0b6e5f"><circle cx="61" cy="131" r="1.8"/><circle cx="99" cy="131" r="1.8"/><circle cx="61" cy="165" r="1.8"/><circle cx="99" cy="165" r="1.8"/></g>
      <path d="M50 178h60l-8 14H58z" fill="#1c1d1f"/><path d="M50 178h60l-3 5H53z" fill="#2c2d31"/>
      <ellipse cx="80" cy="207" rx="34" ry="7" fill="url(#gKglow)"/>
      <path d="M74 192h12l-3 7h-6z" fill="url(#gKbrass)"/><path d="M78 199h4l-1 3h-2z" fill="#b8913f"/>
      ` + extrude(80, 202),
  };
  // P1P / P1S: the user says it is the P2S head with a slightly smaller fan.
  const p2sFan = fan(80, 106, "#f2f1ed", "#d6d4ce");
  HEADS.p1 = HEADS.p2s.replace(p2sFan, `<g transform="translate(80 106) scale(.82) translate(-80 -106)">${p2sFan}</g>`);

  // A1 / A1 mini, and H2S, which uses the same head. dx shifts the fan window, lobe colours the side ducts.
  function a1Head(dx, lobe) { return `<rect x="0" y="118" width="160" height="16" fill="${RAIL}" opacity=".7"/>
      <rect x="71" y="0" width="18" height="44" rx="5" fill="#ecece9" stroke="#d2d2ce"/>
      <rect x="78" y="0" width="4" height="46" rx="2" fill="var(--fil)" class="filon" opacity=".7"/>
      <rect x="65" y="34" width="30" height="20" rx="3" fill="#dededa"/>
      <path d="M38 50h84l4 22H34z" fill="#d6d6d2"/>
      <circle cx="44" cy="60" r="5.5" fill="#a3a39f"/><circle cx="44" cy="60" r="2.2" fill="#6c6c68"/>
      <circle cx="116" cy="60" r="5.5" fill="#a3a39f"/><circle cx="116" cy="60" r="2.2" fill="#6c6c68"/>
      <path d="M122 76l9-5q5-1 5 4v28l-11 8z" fill="#dcdcd8" stroke="#c4c4c0"/>
      <rect x="35" y="68" width="90" height="112" rx="9" fill="url(#gLight)" stroke="#c9c9c5"/>
      <path d="M44 70v4M116 70v4M44 174v4M116 174v4" stroke="#b5b5b1" stroke-width="1.5"/>
      <rect x="57" y="84" width="46" height="2" rx="1" fill="#b3b3af"/><rect x="63" y="88" width="34" height="2" rx="1" fill="#b3b3af"/>
      <g transform="translate(${dx} 0)"><circle cx="80" cy="120" r="20" fill="#d0d0cc"/><circle cx="80" cy="120" r="17" fill="#e6e6e3"/>
      <circle cx="80" cy="120" r="12" fill="none" stroke="#e9a020" stroke-width="3.5" stroke-dasharray="11 4.7"/>
      <circle cx="80" cy="108" r="2.6" fill="#e9a020"/><circle cx="90.4" cy="126" r="2.6" fill="#e9a020"/><circle cx="69.6" cy="126" r="2.6" fill="#e9a020"/>
      <path d="M80 112l7 12-7 4-7-4z" fill="#8e8f93"/><circle cx="80" cy="121" r="3.4" fill="#e9a020"/></g>
      <rect x="33" y="178" width="27" height="22" rx="9" fill="${lobe}"/><rect x="100" y="178" width="27" height="22" rx="9" fill="${lobe}"/>
      <rect x="57" y="176" width="46" height="26" rx="5" fill="#1d1e21"/>
      <path d="M76 181q-2 2 0 4t0 4M80 181q-2 2 0 4t0 4M84 181q-2 2 0 4t0 4" fill="none" stroke="#e9a020" stroke-width="1.2"/>
      <rect x="74" y="191" width="12" height="1" fill="#e9a020"/>
      <text x="80" y="198" text-anchor="middle" font-family="system-ui,sans-serif" font-size="4.2" fill="#e9a020">CAUTION HOT</text>`
      + nozzle(80, 202, "#26272a") + extrude(80, 213); }

  // H2 family, from the user's H2D photo: smoked see-through cover showing the extruder gears and the
  // "L Extruder / Extruder R" marks, grey side wings, two tubes into the top corners, black lower block
  // with side ducts, per-hotend nozzle-size strip and orange "Caution hot" plate, camera box on the right.
  // H2S: same head with one extruder. H2C: right hotend is the induction (Vortek) one.
  function h2(vortek) {
    const dual = true, xs = [62, 98], L = 28, R = 132;
    const hotend = (x, i) => { const y = i ? 152 : 155;  // the right hotend sits a little higher
      if (vortek && i) return `<rect x="${x-12}" y="${y+2}" width="24" height="12" rx="2" fill="#18191b"/>
      <path d="M${x-9} ${y+5}h18M${x-9} ${y+8}h18M${x-9} ${y+11}h18" stroke="#3a3b3f" stroke-width="1.4"/>
      <rect x="${x-10}" y="${y+16}" width="20" height="12" rx="5" fill="#222326"/>
      <rect x="${x-4}" y="${y+16}" width="8" height="28" rx="3" fill="#2d2e32"/>` + nozzle(x, y + 44, "#1a1b1d");
      return `<rect x="${x-14}" y="${y+2}" width="28" height="7" rx="1.5" fill="#101113"/>
      <text x="${x}" y="${y+7.3}" text-anchor="middle" font-family="system-ui,sans-serif" font-size="4.6" fill="#e6e6e6">0.2 | 0.4</text>
      <rect x="${x-14}" y="${y+11}" width="28" height="21" rx="3.5" fill="#28292c"/>
      <path d="M${x-4} ${y+14}q-2 2 0 4t0 4M${x} ${y+14}q-2 2 0 4t0 4M${x+4} ${y+14}q-2 2 0 4t0 4" fill="none" stroke="#f08a1c" stroke-width="1.2"/>
      <rect x="${x-6}" y="${y+24}" width="12" height="1" fill="#f08a1c"/>
      <text x="${x}" y="${y+29.5}" text-anchor="middle" font-family="system-ui,sans-serif" font-size="3.8" fill="#f08a1c">CAUTION HOT</text>
          <path d="M${x-10} ${y+33}h20v8l-4 4h-12l-4-4z" fill="#1f2023"/>` + nozzle(x, y + 45, "#1a1b1d"); };
    return `<rect x="0" y="76" width="160" height="12" fill="${RAIL}" opacity=".6"/>
      <path d="M${L+2} 66l-10-6q-5-1-4 4l7 58 7 4z" fill="#c4c5c7"/><path d="M${R-2} 66l10-6q5-1 4 4l-7 58-7 4z" fill="#c4c5c7"/>
      ${xs.map((x, i) => tube(`M${dual ? x - 6 + 12 * i : x} 0v34`, 8)).join("")}
      ${xs.map((x, i) => `<rect x="${(dual ? x - 6 + 12 * i : x) - 7}" y="30" width="14" height="8" rx="2" fill="#3a3b3f"/>`).join("")}
      ${vortek ? `<rect x="${L}" y="34" width="${R-L}" height="112" rx="12" fill="#6d6f73"/>
      <rect x="${L+16}" y="40" width="${R-L-32}" height="3" rx="1.5" fill="#d8d9db"/>` : `    <rect x="${L}" y="34" width="${R-L}" height="112" rx="12" fill="#2b2c30" stroke="#5a5c60"/>
      <rect x="${L+3}" y="37" width="${R-L-6}" height="4" rx="2" fill="#fff" opacity=".12"/>
      ${xs.map(x => `<rect x="${x-10}" y="56" width="20" height="18" rx="2" fill="none" stroke="#45474b" stroke-width="2"/><circle cx="${x}" cy="65" r="4" fill="#3b3d41"/>`).join("")}
      ${dual ? `<text x="${L+8}" y="49" font-family="system-ui,sans-serif" font-size="4.6" fill="#a6a8ac">L Extruder</text>
      <text x="${R-8}" y="49" text-anchor="end" font-family="system-ui,sans-serif" font-size="4.6" fill="#a6a8ac">Extruder R</text>` : ""}
      <circle cx="80" cy="88" r="5" fill="none" stroke="#45474b" stroke-width="2"/><circle cx="80" cy="99" r="4" fill="#3b3d41"/><circle cx="80" cy="110" r="3" fill="#202124"/>
      <path d="M${L+14} 100h${R-L-28}v18q0 4-4 4h${-(R-L-36)}q-4 0-4-4z" fill="none" stroke="#3f4145" stroke-width="2"/>`}
      <rect x="${L+2}" y="144" width="${R-L-4}" height="10" fill="#141517"/>
      <rect x="${L-8}" y="150" width="14" height="44" rx="6" fill="#1f2023"/><rect x="${R-6}" y="150" width="14" height="44" rx="6" fill="#1f2023"/>
      <rect x="${R+10}" y="160" width="13" height="13" rx="2" fill="#2b2c30" stroke="#55575b"/><path d="M${R+14} 163v7M${R+18} 163v7M${R+14} 166.5h4" stroke="#55575b"/>
      ${xs.map(hotend).join("")}` + extrude(xs[0], 211);
  }

  // Model name from printer_info → drawing. Unknown models (Klipper...) get the generic toolhead.
  function headFor(model) {
    const m = String(model || "").toUpperCase().replace(/\s+/g, "");
    for (const [p, k] of [["H2C","h2c"],["H2D","h2d"],["H2S","h2s"],["P2S","p2s"],["X1","x1"],["P1","p1"]]) if (m.includes(p)) return k;
    return m.startsWith("A1") ? "a1head" : "klipper";  // anything not from that list: the generic toolhead
  }
  // self-check
    console.assert(headFor("A1 mini") === "a1head" && headFor("P1S") === "p1" && headFor("X1 Carbon") === "x1"
    && headFor("P2S") === "p2s" && headFor("H2D Pro") === "h2d" && headFor("H2C") === "h2c"
    && headFor("Sovol SV08") === "klipper" && headFor("Ender 3, modded") === "klipper");
  return { HEADS, headFor };
})();
function paintHead(info) {
  const svg = $("head"), sp = info.filaments[0], c = sp && sp.color ? "#" + sp.color.slice(0, 6) : null;
  const k = HEAD.headFor(info.model);  // Pygmy knows every real printer's model
  if (svg.dataset.k !== k) { svg.innerHTML = HEAD.HEADS[k]; svg.dataset.k = k; }
  if (c) svg.style.setProperty("--fil", c);
  svg.querySelectorAll(".filon").forEach(g => g.style.display = c ? "" : "none");
}
const refreshFil = () => token && !document.hidden && rpc("printer_info", {}).then(i => {
  info = holdSpool(i); paintHead(info); paintCamOff();
  if (info.tested === false && expert) setExpert(false);  // an untested model keeps Expert mode off
  if (!$("opts").hidden || !$("sets").hidden) paintOpts();
}).catch(() => {});
setTimeout(refreshFil, 1500); setInterval(refreshFil, 30000);
// Keep the Filament tab in sync with changes made on the printer; skip while a field is focused or a sheet is open.
setInterval(() => {
  if (token && !document.hidden && $("tab-fil").offsetParent && !["SELECT", "INPUT"].includes(document.activeElement.tagName)
      && !document.querySelector(".sheet:not([hidden])")) loadFil();
}, 10000);
// Gestures, only while no sheet is open: pull down from the top to refresh, swipe left/right to change tab.
(() => {
  if (EMBED) return;  // in a column a drag scrolls the Overview: no pull to refresh, no tab swipe
  const pill = document.createElement("div");
  pill.style.cssText = "position:fixed;top:calc(env(safe-area-inset-top) + 8px);left:50%;transform:translateX(-50%);padding:4px 12px;border-radius:99px;background:var(--panel);color:var(--muted);border:1px solid var(--line);font:12px -apple-system,sans-serif;z-index:99;display:none";
  document.body.appendChild(pill);
  const order = ["tab-new", "main", "tab-fil", "tab-ov"];
  // a swipe that starts on a control or a sideways-scrolling strip belongs to that element, not to the tabs
  const ownsX = el => { for (; el && el !== document.body; el = el.parentElement) {
    if (["INPUT", "SELECT", "TEXTAREA"].includes(el.tagName)) return true;
    if (el.scrollWidth > el.clientWidth && /auto|scroll/.test(getComputedStyle(el).overflowX)) return true; } return false; };
  let x0 = null, y0 = null, top = false, ready = false, skipX = false;
  addEventListener("touchstart", e => {
    // a sheet, the fullscreen camera (pinch/drag) or two fingers own the gesture
    if (document.querySelector(".sheet:not([hidden])") || e.touches.length > 1 || camIsFull()
        || e.target.closest?.(".pager")) { x0 = null; return; }
    x0 = e.touches[0].clientX; y0 = e.touches[0].clientY; top = scrollY <= 0; ready = false; skipX = ownsX(e.target);
  }, { passive: true });
  addEventListener("touchmove", e => {
    if (x0 == null || !top) return;
    const dy = e.touches[0].clientY - y0, dx = e.touches[0].clientX - x0;
    ready = dy > 80 && dy > 2 * Math.abs(dx);
    pill.style.display = dy > 20 && dy > 2 * Math.abs(dx) ? "" : "none"; pill.textContent = ready ? "Release to refresh" : "Pull to refresh";
  }, { passive: true });
  addEventListener("touchend", async e => {
    if (x0 == null) return;
    const dx = e.changedTouches[0].clientX - x0, dy = e.changedTouches[0].clientY - y0; x0 = null;
    if (!skipX && Math.abs(dx) > 60 && Math.abs(dx) > 2 * Math.abs(dy)) {
      const cur = order.indexOf(document.querySelector(".tabs button.on").dataset.t), next = order[cur + (dx < 0 ? 1 : -1)];
      const nb = next && document.querySelector(`.tabs [data-t="${next}"]`);
      if (nb && nb.offsetParent) nb.click();
    }
    if (!ready) { pill.style.display = "none"; return; }
    ready = false; pill.textContent = "Refreshing…";
    try { render(await rpc("status", {})); } catch (err) {}
    await loadFil(); pill.style.display = "none";
  });
})();
const saved = async p => { try { await p; toast("Saved"); } catch (e) { toast(e.message); } loadFil(); };
// The editor below edits the external spool, or the AMS slot tapped in the AMS card (editSlot, e.g. "A2").
let editSlot = null, slotHold = null;
const slotOf = id => ((last && last.ams_units) || []).flatMap(u => u.slots).find(sl => sl.slot === id) || {};
const editing = () => editSlot ? slotOf(editSlot) : (info.filaments[0] || {});
function setSpool(profile_id, color) {
  if (!profile_id) return toast("Pick a filament profile first");
  if (editSlot) {
    // Show the choice at once: the printer reports it a few seconds later.
    const pr = (info.choices.spool_profiles.find(x => x.id === profile_id) || {});
    slotHold = { slot: editSlot, profile_id, color: color || "FFFFFFFF", material: pr.material, until: Date.now() + 15000 };
    Object.assign(slotOf(editSlot), slotHold);
    return saved(rpc("set_spool", { profile_id, color: color || "FFFFFFFF", slot: editSlot, idempotency_key: key() }));
  }
  spoolHold = { profile_id, color: (color || "FFFFFFFF").toUpperCase(), until: Date.now() + 10000 };
  saved(rpc("set_spool", { profile_id, color: color || "FFFFFFFF", idempotency_key: key() }).catch(e => { spoolHold = null; throw e; }));
}
function paintEditor() {
  $("ftitle").textContent = editSlot ? `AMS slot ${editSlot}` : "External spool";
  $("fexacts").hidden = !!editSlot; $("fslotacts").hidden = !editSlot;
  // Never while this AMS feeds the print (the user).
  const feeding = editSlot && ["RUNNING", "PREPARE", "PAUSE"].includes((last || {}).state)
    && ((last || {}).ams_units || []).some(u => u.unit === editSlot[0] && u.slots.some(x => x.active));
  $("fread").disabled = !!feeding; $("fread").title = feeding ? "This AMS is feeding the print" : "";
  if (!editSlot || !info) return;
  fromPrinter = "";
  const sl = slotOf(editSlot), prof = info.choices.spool_profiles, pn = (prof.find(x => x.id === sl.profile_id) || {}).name;
  $("fspool").textContent = sl.empty ? "Empty: insert the filament first, the AMS shows it once it feels it" : `${pn || sl.material || "?"}${sl.remain != null ? ` · ${sl.remain} %` : ""}`;
  $("fspool").classList.toggle("low", !sl.empty && sl.remain != null && sl.remain <= 10);
  paintProfiles(sl.profile_id || "");
  const hex = (sl.color || "").slice(0, 6);
  const known = [...$("fcol").options].some(o => o.value && o.value === sl.color);
  $("fcol").querySelector('option[value=""]')?.remove();
  if (!known) $("fcol").insertAdjacentHTML("afterbegin", `<option value="">${hex ? "Custom #" + esc(hex) : "Choose…"}</option>`);
  $("fcol").value = known ? sl.color : "";
  if (hex) $("fpick").value = "#" + hex.toLowerCase();
}
const tapped = (id, f) => $(id).onclick = e => { const b = e.target.closest("[data-v]"); if (b && info) f(b.dataset.v); };
// Every Orca-Cad profile is offered; the ones this printer cannot run well ask first, unless the user ticked "Don't show again".
const NOZZLE_MAX = 300;  // ponytail: A1, P1P and P1S all stop at 300 °C; take it from printer_info when a hotter model joins.
function warnings(p) {
  const w = [];
  const model = info.model || "printer";
  if (p.max > NOZZLE_MAX) w.push(`${p.name} prints at ${p.min}-${p.max} °C. The ${model} nozzle stops at ${NOZZLE_MAX} °C.`);
  if (/-(CF|GF)$/.test(p.material) && info.nozzle.type !== "hardened_steel") w.push(`${p.material} wears out a stainless steel nozzle. Fit a hardened steel one.`);
  if (/AMS/.test(p.name) && !info.ams_present && !editSlot) w.push(`This profile is meant for the AMS. The ${model} has no AMS: the spool is external.`);
  return w;
}
const noWarn = () => { try { return JSON.parse(localStorage.getItem("pygmy_nowarn")) || []; } catch (e) { return []; } };
$("fprof").onchange = e => {
  const id = e.target.value, p = info.choices.spool_profiles.find(x => x.id === id);
  if (!p) return;
  const go = () => setSpool(id, editing().color), w = warnings(p);
  if (!w.length || noWarn().includes(id)) return go();
  $("wtext").innerHTML = w.map(x => `<p>${esc(x)}</p>`).join(""); $("wdont").checked = false; $("warn").hidden = false;
  $("wok").onclick = () => {
    if ($("wdont").checked) try { localStorage.setItem("pygmy_nowarn", JSON.stringify([...noWarn(), id])); } catch (e) {}
    $("warn").hidden = true; go();
  };
  $("wcancel").onclick = () => { $("warn").hidden = true; loadFil(); };
};
$("fcol").onchange = e => e.target.value && setSpool($("fprof").value || editing().profile_id, e.target.value);
$("fpick").onchange = e => setSpool($("fprof").value || editing().profile_id, e.target.value.slice(1).toUpperCase() + "FF");
tapped("fdia", v => saved(rpc("set_nozzle", { diameter: Number(v), type: info.nozzle.type || "stainless_steel", idempotency_key: key() })));
tapped("ftype", v => saved(rpc("set_nozzle", { diameter: Number(info.nozzle.diameter || 0.4), type: v, idempotency_key: key() })));
tapped("fplate", v => saved(rpc("set_plate", { plate: v })));
$("fload").onclick = () => act(async () => ask("Load the spool?", { ...await rpc("prepare_load_filament", {}), text: "Do this at the printer: you will push the filament and watch the nozzle." }, "Load", false,
  t => act(() => rpc("confirm_load_filament", { token: t, idempotency_key: key() }), "Loading").then(loadFil)));
$("funload").onclick = () => act(async () => ask("Unload the spool?", { ...await rpc("prepare_unload_filament", {}), text: "Do this at the printer: you will pull the filament and watch the nozzle." }, "Unload", false,
  t => act(() => rpc("confirm_unload_filament", { token: t, idempotency_key: key() }), "Unloading").then(loadFil)));

// Nozzle and Bed tiles: one sheet with the temperature and the hardware choice that belongs to it.
let heater = null;
function openDev(h) {
  heater = h; $("dtitle").textContent = h === "nozzle" ? "Nozzle & Extruder" : "Bed";
  $("dnoz").hidden = h !== "nozzle"; $("dbed").hidden = h !== "bed";
  const box = h === "bed" ? last.chamber_heater : null;  // a chamber heater the printer reports (Klipper heater_generic)
  $("dch").hidden = !box;
  if (box) {
    $("dchnote").textContent = `Chamber target (°C, ${box.min}–${box.max})`;
    $("dchtemp").min = box.min; $("dchtemp").max = box.max;
    $("dchtemp").value = Math.round(box.target || 0) || "";
  }
  $("dtemp").value = Math.round((last.temperatures || {})[h + "_target"] || 0) || "";
  $("dev").hidden = false; loadFil();
}
$("noztile").onclick = () => openDev("nozzle");
$("bedtile").onclick = () => openDev("bed");
$("dclose").onclick = () => $("dev").hidden = true;
function setTemp(target) {
  if (!Number.isInteger(target) || target < 0) return toast("Enter a temperature");
  const args = { heater, target }, name = heater === "nozzle" ? "Nozzle" : "Bed";
  act(async () => {
    try { await rpc("set_temperature", { ...args, idempotency_key: key() }); hold(heater + "_target", target); toast(target ? `${name} set to ${target} °C` : `${name} off`); }
    catch (e) {
      if (!/prepare_temperature/.test(e.message)) throw e;  // Above the profile threshold: Pygmy wants a confirmation.
      $("dev").hidden = true;
      ask(`${name} to ${target} °C?`, await rpc("prepare_temperature", args), "Heat", false,
        t => act(() => rpc("confirm_temperature", { token: t, idempotency_key: key() }).then(() => hold(heater + "_target", target)), `${name} set to ${target} °C`));
    }
  });
}
$("dset").onclick = () => setTemp(Number($("dtemp").value));
$("doff").onclick = () => setTemp(0);
// Chamber heater: off goes straight, heating always asks first; the server refuses a target outside the heater's range.
function setChamber(target) {
  const box = last.chamber_heater;
  if (!box) return toast("This printer reports no chamber heater");
  if (!Number.isInteger(target) || target < 0) return toast("Enter a chamber temperature in °C");
  if (target && (target < box.min || target > box.max)) return toast(`The printer's config allows ${box.min}–${box.max} °C for the chamber`);
  const args = { heater: "chamber", target };
  if (!target) return act(() => rpc("set_temperature", { ...args, idempotency_key: key() }), "Chamber heater off");
  act(async () => {
    $("dev").hidden = true;
    ask(`Heat the chamber to ${target} °C?`, await rpc("prepare_temperature", args), "Heat", false,
      t => act(() => rpc("confirm_temperature", { token: t, idempotency_key: key() }), `Chamber heating to ${target} °C`));
  });
}
$("dchset").onclick = () => setChamber(Number($("dchtemp").value));
$("dchoff").onclick = () => setChamber(0);

