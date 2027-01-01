function copyText(text) {
  const done = () => toast("Copied");
  if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text).then(done, () => toast(text));
  const t = document.createElement("textarea");  // not a secure context: the old way still works
  t.value = text; document.body.appendChild(t); t.select();
  try { document.execCommand("copy"); done(); } catch (e) { toast(text); }
  t.remove();
}
// Where Home Assistant picks this camera up: the RTSP stream.
// Home Assistant over MQTT: the switch and the broker fields. The password is write-only (never sent back).
let hamqtt = null, haLoadError = null, haLoading = false;
function haEntities() {
  if (!hamqtt) {
    if (haLoadError) return `<p class="note">Could not load the Home Assistant settings: ${esc(haLoadError)}. Reopen Pygmy to try again.</p>`;
    if (haLoading) return `<p class="note">loading…</p>`;
    haLoading = true;  // one request until the page is reopened
    rpc("ha_mqtt_get", {}).then(v => { hamqtt = v; paintOpts(); }).catch(e => { haLoadError = (e && e.message) || "no answer"; paintOpts(); });
  }
  if (!hamqtt) return `<p class="note">loading…</p>`;
  const h = hamqtt, fld = (id, label, val, ph, extra = "") => `<div class="row"><span>${label}</span><input autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" data-1p-ignore data-lpignore="true" data-form-type="other" id="${id}" value="${esc(val)}" placeholder="${esc(ph)}" ${extra} style="flex:1;min-width:0"></div>`;
  const modes = [["off", "Off"], ["integration", "Integration"], ["mqtt", "MQTT"]];
  return `<span class="note">Home Assistant</span><p class="note">Pygmy shows every printer in Home Assistant, named <code>sensor.pygmy_&lt;printer&gt;_state</code>, <code>…_progress</code> and so on.</p>`
    + `<div class="row">` + modes.map(([m, t]) => `<button class="btn ${h.mode === m ? "primary" : ""}" data-ham="${m}" style="flex:1">${t}</button>`).join("") + `</div>`
    + (h.mode === "integration" ? `<p class="note">In Home Assistant, add Pygmy from Settings, Devices &amp; services: it finds Pygmy on your network. Then tap Allow here.</p>` : "")
    + (h.mode === "mqtt" ? `<p class="note">Over MQTT it needs your Mosquitto broker; Home Assistant then finds the entities by itself (MQTT discovery).</p>`
      + fld("ha-host", "Host", h.host, "192.0.2.10") + fld("ha-port", "Port", h.port, "1883", 'inputmode="numeric"')
      + fld("ha-user", "User", h.user, "") + fld("ha-pass", "Password", "", h.password_set ? "unchanged" : "", 'type="password"')
      + `<div class="row"><button class="btn" data-ha="save">Save</button>` + (h.password_set ? `<button class="btn" data-ha="clearpw">Clear login</button>` : "") + `</div>` : "");
}
function haSave(patch, done) {
  const f = id => { const e = $(id); return e ? e.value.trim() : undefined; };
  const body = patch.mode ? patch  // mode alone: half-typed broker fields untouched
    : { mode: "mqtt", host: f("ha-host") ?? hamqtt.host, port: Number(f("ha-port") || hamqtt.port) || 1883, user: f("ha-user") ?? hamqtt.user, ...(f("ha-pass") ? { password: f("ha-pass") } : {}) };
  act(async () => {
    hamqtt = await rpc("ha_mqtt_set", body); paintOpts();
    if (hamqtt.error) throw new Error(hamqtt.error);
  }, done);
}
function camOptions() {
  if (!camUrls) return haEntities();
  // The stream password is never shown, only copied.
  const line = (label, url) => `<div class="row"><span>${label}</span><code style="flex:1;word-break:break-all;font-size:12px">${esc(url.replace(/\/\/([^:@\/]+):[^@\/]+@/, "//$1:••••@"))}</code><button class="btn" data-copy="${esc(url)}">Copy</button></div>`;
  return haEntities() + `<span class="note">Home Assistant camera</span>`
    + (camUrls.rtsp ? line("RTSP stream", camUrls.rtsp) + `<p class="note">Add it in Home Assistant as a Generic Camera (stream source).</p>`
                    : `<p class="note">RTSP not set up on this server</p>`);
}
// Notifications: Web Push to this device and Telegram. Home Assistant has every entity, the Alert event included.
let notif = null;
function deviceLabel() {
  const u = navigator.userAgent;
  return /iPhone/.test(u) ? "iPhone" : /iPad/.test(u) || (/Mac/.test(u) && navigator.maxTouchPoints > 1) ? "iPad"
    : /Android/.test(u) ? "Android" : /Mac/.test(u) ? "Mac" : /Windows/.test(u) ? "Windows" : "Browser";
}
function notifOptions() {
  if (!notif) {
    rpc("notify_get", {}).then(v => { notif = { channels: {}, devices: [], ...v }; paintOpts(); }).catch(() => {});
    return `<p class="note">loading…</p>`;
  }
  const sw = (k, label) => `<div class="row"><span>${label}</span><button class="sw ${notif.channels[k] ? "on" : ""}" data-k="__n_${k}" data-v="${!!notif.channels[k]}"></button></div>`;
  const canPush = "PushManager" in window && "serviceWorker" in navigator && location.protocol === "https:";
  return sw("push", "Web Push")
    + (canPush ? `<div class="row"><button class="btn" data-n="enable">Enable on this device</button><button class="btn" data-n="test-push">Send test</button></div>`
               : `<p class="note">Web Push needs Pygmy's https address. On iPhone/iPad: Share → Add to Home Screen, then open Pygmy from there.</p>`)
    + (notif.devices.length ? `<span class="note">Receiving push</span>` : "")
    + notif.devices.map(d => `<div class="row"><span>${esc(d.label)}</span><button class="btn" data-n="rm" data-id="${esc(d.id)}">Remove</button></div>`).join("")
    + sw("telegram", "Telegram")
    + (!notif.channels.telegram ? "" : `<div class="row"><input autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" data-1p-ignore data-lpignore="true" data-form-type="other" id="tgtok" type="text" class="secret" placeholder="${esc(notif.telegram.token || "Bot token")}" style="flex:1;min-width:0"><input autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" data-1p-ignore data-lpignore="true" data-form-type="other" id="tgchat" inputmode="numeric" placeholder="Chat id" value="${esc(notif.telegram.chat)}" style="width:120px"></div>`
    + `<div class="row"><button class="btn" data-n="tgsave">Save</button><button class="btn" data-n="test-telegram">Send test</button></div>`);
}
async function enablePush() {
  if (await Notification.requestPermission() !== "granted") throw new Error("Notifications are blocked for Pygmy in this browser's settings");
  const reg = await navigator.serviceWorker.register("/sw.js");
  await navigator.serviceWorker.ready;
  const b64 = notif.vapid_public.replace(/-/g, "+").replace(/_/g, "/");
  const key = Uint8Array.from(atob(b64 + "=".repeat((4 - b64.length % 4) % 4)), c => c.charCodeAt(0));
  const sub = (await reg.pushManager.getSubscription()) || await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: key });
  await rpc("push_subscribe", { sub: sub.toJSON(), label: deviceLabel() });
  notif = await rpc("notify_get", {}); paintOpts();
}
function notifClick(b) {
  const n = b.dataset.n;
  if (n === "enable") return act(enablePush, "Notifications on for this device");
  if (n === "rm") return act(async () => { notif = await rpc("push_remove", { id: b.dataset.id }); paintOpts(); }, "Device removed");
  if (n === "tgsave") return act(async () => { notif = await rpc("notify_set", { telegram: { token: $("tgtok").value.trim(), chat: $("tgchat").value.trim() } }); paintOpts(); }, "Telegram saved");
  if (n.startsWith("test-")) return act(async () => { const r = await rpc("notify_test", { channel: n.slice(5) }); if (!r.ok) throw new Error(r.detail); }, "Test sent");
}
function notifToggle(b) {
  const k = b.dataset.k.slice(4), want = b.dataset.v !== "true";
  act(async () => { notif = await rpc("notify_set", { channels: { [k]: want } }); paintOpts(); }, `${{ push: "Web Push", telegram: "Telegram" }[k]} ${want ? "on" : "off"}`);
}
let devs = null, devAdded = null;
function devOptions() {
  if (!devs) {
    rpc("device_list", {}).then(v => { devs = v.devices; paintOpts(); }).catch(() => {});
    return `<p class="note">loading…</p>`;
  }
  // Built-in keys are agent keys set on the server: listed only when this device uses one.
  const agents = devs.filter(d => d.builtin && !d.me).length;
  return devs.filter(d => !d.builtin || d.me).map(d => `<div class="row"><span>${esc(d.name)}${d.me ? " (this device)" : ""}</span>`
      + (d.builtin ? `<span class="note">agent key</span>` : `<button class="btn" data-d="rm" data-name="${esc(d.name)}">Remove</button>`) + `</div>`).join("")
    + (agents ? `<p class="note">${agents} agent key${agents > 1 ? "s" : ""}, set on the server</p>` : "")
    + (devAdded
      ? `<div class="row" style="flex-direction:column;align-items:center;gap:8px"><img src="${esc(devAdded.qr)}" alt="QR code" style="width:220px;height:220px;background:#fff;border-radius:8px">`
        + `<b style="font-size:30px;letter-spacing:6px">${esc(devAdded.code)}</b>`
        + `<span class="note">On ${esc(devAdded.name)}: scan the QR, open the link, or type the code in Pygmy. Valid 10 minutes.</span></div>`
        + `<div class="row"><button class="btn" data-copy="${esc(devAdded.link)}">Copy link</button><button class="btn" data-d="done">Done</button></div>`
      : `<div class="row"><input autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" data-1p-ignore data-lpignore="true" data-form-type="other" id="devname" placeholder="Name, e.g. iPad" maxlength="32" style="flex:1;min-width:0"><button class="btn" data-d="add">Add a device</button></div>`);
}
function devClick(b) {
  const d = b.dataset.d;
  if (d === "done") {
    if (devAdded) rpc("device_cancel", { name: devAdded.name }).catch(() => {});
    devAdded = null; return paintOpts();
  }
  if (d === "secure") return act(async () => {
    // Pair this device with the https address in one tap: new key, then open the app there with it.
    const name = deviceLabel() + " (secure)", add = () => rpc("device_add", { name, origin: PUBLIC_URL });
    let added;
    try { added = await add(); }
    catch (e) { await rpc("device_remove", { name }).catch(() => {}); added = await add(); }
    const r = await fetch("/pair", { method: "POST", body: JSON.stringify({ code: added.code }) });
    const { key } = await r.json();
    if (!key) throw new Error("Pairing with the secure address failed, try again");
    location.href = PUBLIC_URL + "/app#k=" + key;
  });
  if (d === "add") return act(async () => { devAdded = await rpc("device_add", { name: $("devname").value.trim(), origin: location.origin }); devs = devAdded.devices; paintOpts(); }, "Device added");
  const me = devs.some(x => x.me && x.name === b.dataset.name);
  if (d === "rm" && confirm(`Remove ${b.dataset.name}? Its key stops working at once.${me ? " This is the device you are using: Pygmy will ask for a key again." : ""}`))
    act(async () => { devs = (await rpc("device_remove", { name: b.dataset.name })).devices; paintOpts(); }, "Device removed");
}
// Options in groups that open with a tap; Printer open at first. Open/closed survives the 2 s repaint.
const secOpen = { printer: true };
const sec = (id, title, summary, body) => `<details class="sec" data-sec="${id}"${secOpen[id] ? " open" : ""}>`
  + `<summary><b>${title}</b><span class="note">${summary}</span></summary><div class="secbody">${body}</div></details>`;
const OPT_BOXES = ["optrows", "setrows"];
const optAll = sel => OPT_BOXES.flatMap(b => [...$(b).querySelectorAll(sel)]);
const typingInOpts = () => ["INPUT", "SELECT"].includes(document.activeElement.tagName) && OPT_BOXES.some(b => $(b).contains(document.activeElement));
function paintOpts() {
  const opts = optList(), ch = (notif || {}).channels || {};
  const flow = (extra.options || {}).pygmy_flow_cali;
  // The 2 s repaint must not wipe what the user typed (iOS blurs the field before the tap on Add).
  const keep = {}; for (const i of optAll("input[id]")) keep[i.id] = i.value;
  $("optrows").innerHTML = sec("printer", "Printer", opts.length ? `${opts.filter(o => o[1]).length} of ${opts.length} on` : "",
      (opts.map(([k, v, tool, arg]) =>
        `<div class="row"><span>${optLabel(k)}</span><button class="sw ${v ? "on" : ""}" data-k="${k}" data-tool="${tool}" data-arg="${arg}" data-v="${v}"></button></div>`).join("")
      || "<p>The printer has not reported its options yet.</p>")
      + (powerAcc() && info ? `<div class="row"><span>Auto power off</span><select data-autooff>`
          + [["off", "Off"], ["end", "At end of print"], ["5", "5 min"], ["15", "15 min"], ["30", "30 min"], ["60", "60 min"]].map(([v, t]) => `<option value="${v}"${v === (info.auto_off || "off") ? " selected" : ""}>${t}</option>`).join("")
          + `</select></div><p class="note">Cuts the printer's power by itself once it is idle and cool. No confirmation is asked.</p>` : "")
      + (extra.spaghetti_engine === false ? `<p class="note bad">Spaghetti detection is not running on this server: nothing watches your prints.</p>` : "")
      + (flow ? `<div class="row"><span>Flow calibration</span><select data-flow>`
          + ["auto", "on", "off"].map(m => `<option value="${m}"${m === flow ? " selected" : ""}>${m[0].toUpperCase() + m.slice(1)}</option>`).join("")
          + `</select></div><p class="note">Flow Dynamics Calibration before each print (On: always, Auto: the printer decides).</p>` : "")
      + ((((info || {}).choices || {}).user_processes || []).length
        ? `<div class="row"><span>Print profile</span><select data-proc><option value="">Built-in (OrcaSlicer)</option>`
          + info.choices.user_processes.map(n => `<option${n === info.choices.default_process ? " selected" : ""}>${esc(n)}</option>`).join("")
          + `</select></div><p class="note">The profile Standard printing uses on this printer. Your own Orca profiles, from Orca Cloud or uploaded.</p>` : ""))
    + sec("hashare", "Home Assistant", info && info.ha_share === false ? "not shared" : "shared",
      `<div class="row"><span>Share with Home Assistant</span><button class="sw ${info && info.ha_share === false ? "" : "on"}" data-k="__ha_share" data-v="${!(info && info.ha_share === false)}"></button></div>`
      + `<p class="note">Off: this printer, its AMS and its cameras leave Home Assistant, and Home Assistant cannot control it.</p>`)
    + sec("acc", "Accessories", String(accOwned("acc").length), accOptions("acc"))
    // jog-capable (Klipper) printers don't need Expert mode; hide the whole Advanced section there
    + (jogFree ? "" : sec("adv", "Advanced", expert ? "Expert mode on" : "",
      `<div class="row"><span>Expert mode</span>${info && info.tested === false ? `<span class="note">Not tested on this model yet</span>` : ""}`
      + `<button class="sw ${expert && !(info && info.tested === false) ? "on" : ""}" data-k="__expert" data-v="${expert}"${info && info.tested === false ? " disabled" : ""}></button></div>`));
  $("setrows").innerHTML = sec("notif", "Notifications", notif ? [ch.push && "Web Push on", ch.telegram && "Telegram on"].filter(Boolean).join(" · ") || "off" : "", notifOptions())
    + (PUBLIC_URL && location.origin !== PUBLIC_URL
      ? sec("secure", "Secure address", "", `<p class="note">Use the secure https address on this device: it works at home and away (keep Tailscale on).</p>`
          + `<div class="row"><button class="btn primary" data-d="secure">Switch</button></div>`)
      : "")
    + sec("devs", "Devices", devs ? String(devs.filter(d => !d.builtin).length) : "", devOptions())
    + sec("room", "Room", String(accOwned("room").length), accOptions("room"))
    + sec("ha", "Home Assistant", "", camOptions())
    + sec("orca", "Orca Cloud", cloudStatus ? (cloudStatus.logged_in ? "signed in" : "not signed in") : "",
        `<div class="row"><span>OrcaSlicer filaments and print profiles</span><button class="btn" data-orca-sheet>Open</button></div>`)
    + sec("studio", "Bambu Studio presets", "",
        `<p class="note">Spools set in Bambu Studio with your own filament presets show only the material. Pick the preset files once and Pygmy shows their names: in Bambu Studio's folder, user → your id → filament → base, select all the .json files.</p>`
        + `<label class="btn" style="text-align:center">Choose preset files<input id="studiofiles" type="file" accept=".json,application/json" multiple hidden></label>`);
  for (const id in keep) if ($(id)) $(id).value = keep[id];
  if ($("accq")) { $("accq").oninput = accFilter; accFilter(); }
  for (const d of optAll("details")) d.ontoggle = () => secOpen[d.dataset.sec] = d.open;
  for (const b of optAll("[data-copy]")) b.onclick = () => copyText(b.dataset.copy);
  for (const b of optAll("[data-n]")) b.onclick = () => notifClick(b);
  for (const b of optAll("[data-d]")) b.onclick = () => devClick(b);
  for (const b of optAll("[data-acc]")) b.onclick = () => accClick(b);
  for (const b of optAll("[data-orca-sheet]")) b.onclick = () => { $("orcasheet").hidden = false; paintCloud(); };
  for (const s of optAll("[data-flow]")) s.onchange = () => {
    const mode = s.value;
    act(() => rpc("set_print_option", { option: "pygmy_flow_cali", mode, idempotency_key: key() }), `Flow calibration ${mode}`);
  };
  for (const s of optAll("[data-autooff]")) s.onchange = () => {
    const value = s.value;
    act(() => rpc("set_auto_off", { value }).then(async () => { info = holdSpool(await rpc("printer_info", {})); paintOpts(); }), "Auto power off saved");
  };
  for (const s of optAll("[data-proc]")) s.onchange = () => {
    const process = s.value;
    act(() => rpc("set_print_option", { option: "pygmy_default_process", process, idempotency_key: key() }).then(async () => { info = holdSpool(await rpc("printer_info", {})); paintOpts(); }),
        process ? "Print profile saved" : "Print profile: built-in");
  };
  for (const b of optAll("[data-ha]")) b.onclick = () => b.dataset.ha === "clearpw" ? haSave({ mode: "mqtt", user: "", clear_password: true }, "Login cleared") : haSave({}, "Home Assistant MQTT saved");
  for (const b of optAll("[data-ham]")) b.onclick = () => b.dataset.ham !== hamqtt.mode && haSave({ mode: b.dataset.ham }, "Home Assistant: " + b.textContent);
  for (const b of optAll(".sw")) b.onclick = () => {
    if (b.dataset.k === "__expert") return toggleExpert();
    if (b.dataset.k === "__ha_share") {
      const on = b.dataset.v !== "true";
      return act(async () => { await rpc("set_ha_share", { on }); info = holdSpool(await rpc("printer_info", {})); paintOpts(); },
                 on ? "Shared with Home Assistant" : "Not shared with Home Assistant");
    }
    if (b.dataset.k.startsWith("__n_")) return notifToggle(b);
    const want = b.dataset.v !== "true", k = "opt:" + b.dataset.k;
    hold(k, want); paintExtra(extra);
    act(() => rpc(b.dataset.tool, { [b.dataset.arg]: b.dataset.k, enabled: want, idempotency_key: key() })
      .catch(e => { delete holds[k]; paintExtra(extra); throw e; }), `${OPT_NAMES[b.dataset.k]} ${want ? "on" : "off"}`);
  };
}
$("speedopts").onclick = e => {
  const b = e.target.closest("[data-v]"); if (!b) return;
  const level = Number(b.dataset.v); hold("speed", level); render(last);
  act(() => rpc("set_print_speed", { level, idempotency_key: key() }).catch(e => { delete holds.speed; throw e; }), `Speed ${SPEED[level]}`);
};
$("fanbtn").onclick = () => { paintFans(); $("fans").hidden = false; };
$("setbtn").onclick = () => { paintOpts(); $("sets").hidden = false; paintCloud(); };
$("optbtn").onclick = () => { paintOpts(); $("opts").hidden = false; if (!camUrls) camInfo().then(paintOpts); };
