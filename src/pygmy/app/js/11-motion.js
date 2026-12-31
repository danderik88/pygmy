// Axes: homing and jog. In the app the tap is the human yes and the camera replaces the plate photo:
// moves run prepare+confirm in one go, only Home all asks (Z probes the bed). The photo check is for agents.
// Limits come from Pygmy per model (status.motion), measured on the real printers; the A1's until the first status.
const A1_ENV = { x: [-48, 256], y: [0, 256], z: [0, 256], safe: { x: -48, y: 256 }, keep_out: null, first: { x: -48, y: 256, z: 10 } };
const env = () => (last && last.motion) || A1_ENV;
let jstep = 10;
function posLine(s) {
  const ax = s.axes || {}, p = ax.pos || {};
  // These printers report no XY and screen moves leave no trace in MQTT (A1 capture 2026-11-30): this is Pygmy's own idea of the position.
  $("pos").textContent = !ax.homed ? "Not homed: Home all first" : p.z == null ? "Homed · position unknown"
    : `Position per Pygmy: X ${p.x}  Y ${p.y}  Z ${p.z} · moved it from the printer screen? Home XY first`;
}
const stepOpts = () => opts("jstep", [1, 10, 50], jstep, x => x + " mm");
stepOpts();
$("jstep").onclick = e => { const b = e.target.closest(".opt"); if (b) { jstep = +b.dataset.v; stepOpts(); } };
const confirmMove = (_, args) => act(async () => rpc("confirm_move",
  { token: (await rpc("prepare_move", args)).confirm_token, idempotency_key: key() }));
const homeNow = async axes => rpc("confirm_home",
  { token: (await rpc("prepare_home", { axes })).confirm_token, idempotency_key: key() });
// Mirrors Pygmy's guards: one move at a time, Z never under 1 mm, X/Y only from Z >= 10.
let busyUntil = 0;
const moveTime = (dx, dy, dz) => (Math.hypot(dx, dy) / 50 + Math.abs(dz) / 10) * 1000 + 500;
$("homexy").onclick = () => act(() => homeNow("xy"), "Homing");
$("homeall").onclick = () => ask("Home all axes?", { text: "Z probes the bed: it must be clear." }, "Home", false,
  () => act(() => homeNow("all"), "Homing"));
$("jog").onclick = e => {
  const b = e.target.closest("button"), ax = last.axes || {}, p = ax.pos || {};
  if (!b) return;
  if (Date.now() < busyUntil) return toast("Previous move still running");
  if (!ax.homed) return toast("Home all axes first");
  const E = env();
  // First move after homing: Z is unknown, so go to the model's first pose with confirmation.
  if (p.z == null) return ask("Go to the start position first?", { text: `After Home the head first goes to X ${E.first.x} Y ${E.first.y} Z ${E.first.z}; from there each tap moves ${jstep} mm.` },
    "Go", false, () => { busyUntil = Date.now() + 500; confirmMove("First move", { x: E.first.x, y: E.first.y, z: E.first.z }); });
  const a = b.dataset.a, [lo, hi] = E[a], v = Math.min(hi, Math.max(lo, p[a] + b.dataset.d * jstep));
  if (v === p[a]) return toast("Limit reached");
  if (a === "z" && v < 1) return toast("Z can't go below 1 mm");
  if (a !== "z" && p.z < 10) return toast("Raise Z to at least 10 mm before moving X/Y");
  const k = E.keep_out, nx = a === "x" ? v : p.x, ny = a === "y" ? v : p.y;
  if (k && nx >= k[0] && nx <= k[2] && ny >= k[1] && ny <= k[3]) return toast("Filament cutter corner: the head can't go there");
  const dt = moveTime(a === "x" ? v - p.x : 0, a === "y" ? v - p.y : 0, a === "z" ? v - p.z : 0);
  if (a === "z" && v < p.z && (!E.safe || p.x !== E.safe.x || p.y !== E.safe.y)) {
    busyUntil = Date.now() + dt;
    return confirmMove(E.bed_z ? `Raise the bed to Z ${v} mm?` : `Lower Z to ${v} mm?`, { z: v });
  }
  busyUntil = Date.now() + dt;
  act(() => rpc("move", { [a]: v, idempotency_key: key() }));
};
// Klipper jog: relative moves from the position the printer reports. An axis shown green is homed.
let kstep = 10;
const kstepOpts = () => opts("kstep", [0.1, 1, 10, 100], kstep, x => x + " mm");
kstepOpts();
$("kstep").onclick = e => { const b = e.target.closest(".opt"); if (b) { kstep = +b.dataset.v; kstepOpts(); } };
function kposLine(s) {
  const ax = s.axes || {}, p = ax.pos || {}, homed = new Set((ax.homed_axes || "").split(""));
  $("kpos").innerHTML = ["x", "y", "z"].map(a =>
    `<span style="color:${homed.has(a) ? "var(--accent)" : "var(--muted)"}">${a.toUpperCase()} ${p[a] ?? "–"}</span>`).join("  ");
}
const khome = axes => act(() => rpc("home", { axes, idempotency_key: crypto.randomUUID() }), "Homing");
$("khomexy").onclick = () => khome("xy");
$("khomeall").onclick = () => ask("Home all axes?", { text: "Z probes the bed: it must be clear." }, "Home", false,
  () => khome("all"));
$("kmotors").onclick = () => ask("Release the motors?", { text: "The printer forgets where the head is: Home again before moving." },
  "Release", true, () => act(() => rpc("motors_off", { idempotency_key: crypto.randomUUID() }), "Motors released"));
$("kjog").onclick = e => {
  const b = e.target.closest("button");
  if (!b) return;
  const a = b.dataset.a, name = a.toUpperCase(), d = b.dataset.d * kstep;
  if (!((last.axes || {}).homed_axes || "").includes(a)) return toast(`Axis ${name} is not homed: Home first`);
  act(() => rpc("jog", { axis: a, distance: d, idempotency_key: crypto.randomUUID() }),
    `Jog ${name} ${d > 0 ? "+" : ""}${d} mm`);
};
// Fullscreen camera (the user): pinch to zoom, drag to move, double tap back to 1x, one tap leaves.
const camBox = document.querySelector(".cam");
const camIsFull = () => camBox.classList.contains("full") || (!EMBED && matchMedia("(orientation: landscape) and (max-height: 500px)").matches);
let camZ = { s: 1, x: 0, y: 0 }, camT = null, camMoved = false, camTap = 0, camTapT = 0;
function camApply() {
  const r = camBox.getBoundingClientRect(), lx = (camZ.s - 1) * r.width / 2, ly = (camZ.s - 1) * r.height / 2;
  camZ.x = Math.max(-lx, Math.min(lx, camZ.x)); camZ.y = Math.max(-ly, Math.min(ly, camZ.y));
  for (const m of camBox.querySelectorAll("img, video")) m.style.transform = camZ.s > 1 ? `translate(${camZ.x}px, ${camZ.y}px) scale(${camZ.s})` : "";
}
const camReset = () => { camZ = { s: 1, x: 0, y: 0 }; camApply(); };
const camDist = t => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
const camGrab = t => t.length === 2 ? { d: camDist(t), s: camZ.s } : { px: t[0].clientX - camZ.x, py: t[0].clientY - camZ.y };
camBox.addEventListener("touchstart", e => { if (camIsFull()) { camMoved = false; camT = camGrab(e.touches); } }, { passive: true });
camBox.addEventListener("touchmove", e => {
  if (!camIsFull() || !camT) return;
  e.preventDefault(); camMoved = true;
  const t = e.touches;
  if (t.length === 2 && camT.d) camZ.s = Math.min(6, Math.max(1, camT.s * camDist(t) / camT.d));
  else if (t.length === 1 && camT.px !== undefined) { camZ.x = t[0].clientX - camT.px; camZ.y = t[0].clientY - camT.py; }
  camApply();
}, { passive: false });
camBox.addEventListener("touchend", e => { camT = e.touches.length ? camGrab(e.touches) : null; }, { passive: true });
document.addEventListener("gesturestart", e => { if (camIsFull()) e.preventDefault(); });
camBox.onclick = () => {
  if (camMoved) { camMoved = false; return; }
  const now = Date.now();
  clearTimeout(camTapT);
  if (now - camTap < 300) { camTap = 0; return camReset(); }
  camTap = now;
  camTapT = setTimeout(() => { camBox.classList.toggle("full"); camReset(); }, 300);
};
