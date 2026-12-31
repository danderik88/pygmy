// Display names come from Pygmy (printer_info.names); this map holds them after the first sync.
const NAMES = {};
const nameOf = a => NAMES[a] || a.toUpperCase();
let PRINTER = "", PRINTERS = [], PUBLIC_URL = "";
// app?embed=<alias>: an Overview column. One locked printer, no chrome, the saved printer is never written.
const EMBED = new URLSearchParams(location.search).get("embed") || "";
const STATE = { RUNNING: "printing", PAUSE: "paused", PREPARE: "preparing", FINISH: "finished", FAILED: "stopped", IDLE: "idle", SLICING: "preparing" };
const SPEED = { 1: "Silent", 2: "Standard", 3: "Sport", 4: "Ludicrous" };
const $ = id => document.getElementById(id);
let powerStarting = false;  // turn-on sent: "Starting…" until the printer reports connected
let token = null, last = {}, busy = false, onYes = null, offNo = null, askAgain = null, info = null;
try { token = localStorage.getItem("pygmy_token"); PRINTER = localStorage.getItem("pygmy.printer") || PRINTER; } catch (e) {}
if (EMBED) { PRINTER = EMBED; document.documentElement.classList.add("embed"); $("skipobj").textContent = "Skip";
  $("noztile").querySelector(".t").textContent = "Nozzle"; $("pager").appendChild($("fprogp")); }
function rememberPrinter(a, name = "pygmy.printer") {
  if (EMBED) return;
  try { localStorage.setItem(name, a); } catch (e) {}
}
// Setup link: /app#k=<key> stores the key once and removes it from the address bar.
if (location.hash.startsWith("#k=")) {
  token = decodeURIComponent(location.hash.slice(3));
  try { localStorage.setItem("pygmy_token", token); } catch (e) {}
  history.replaceState(null, "", location.pathname);
}
// Add a device link: /app#p=<code> trades the 6-digit code for this device's key.
const PAIR = location.hash.startsWith("#p=") ? location.hash.slice(3) : "";
if (PAIR) history.replaceState(null, "", location.pathname);
async function redeem(code) {
  const r = await fetch("/pair", { method: "POST", body: JSON.stringify({ code }) });
  return r.ok ? (await r.json()).key : "";
}
// Tapping a notification opens /app?printer=<alias>.
{ const p = !EMBED && new URLSearchParams(location.search).get("printer");
  if (p) { PRINTER = p; rememberPrinter(p); history.replaceState(null, "", location.pathname); } }
if ("serviceWorker" in navigator && (location.protocol === "https:" || location.hostname === "localhost")) navigator.serviceWorker.register("/sw.js").catch(() => {});

function toast(text, ms = 4000) { const t = $("toast"); t.textContent = text; t.hidden = false; clearTimeout(toast.t); toast.t = setTimeout(() => t.hidden = true, ms); }
function askToken() { $("login").hidden = false; }
function key() { return "app-" + crypto.getRandomValues(new Uint32Array(3)).join("-"); }

async function rpc(name, args, translate = true) { return rpcReal(name, args, translate); }
