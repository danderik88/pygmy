// Skip objects: a top-view map of the bed (front edge at the bottom, as the server's plate_map places it) and a list;
// the server's list decides what exists, the confirm sheet is the usual irreversible one.
var skipObjs = [], skipPick = new Set(), skipPlate = null; // var: render() may run before this line
const SKIP_NS = "http://www.w3.org/2000/svg";
function skipEl(tag, attrs) {
  const el = document.createElementNS(SKIP_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  return el;
}
// Copies share a name: their rows and the question say where they sit instead.
function skipName(o) {
  const twin = skipObjs.some(x => x !== o && x.label === o.label);
  return twin && o.where ? `${o.n} · ${o.where}` : `${o.n} ${o.label}`;
}
function paintSkip() {
  const objs = skipObjs, left = objs.filter(o => !o.skipped), mapped = objs.filter(o => o.map);
  // SVG elements have no .hidden property (HTMLElement only): toggle the attribute, or [hidden] keeps the map unseen
  const svg = $("skipmap"), show = !!(skipPlate && mapped.length); svg.textContent = ""; svg.toggleAttribute("hidden", !show);
  if (show) {
    const [, , w, h] = skipPlate, size = Math.max(w, h) / 16, pad = size / 2;
    svg.setAttribute("viewBox", `${-pad} ${-pad} ${w + 2 * pad} ${h + 2 * pad + size * 1.2}`);
    svg.append(skipEl("rect", { x: 0, y: 0, width: w, height: h, rx: size / 4, class: "skipbed", "stroke-width": size / 10 }));
    const front = skipEl("text", { x: w / 2, y: h + pad + size * 0.6, "text-anchor": "middle", "dominant-baseline": "central",
      "font-size": size * 0.8, class: "skipfront" });
    front.textContent = "Front"; svg.append(front);
    for (const o of mapped) {
      const [x, y, rw, rh] = o.map.rect, pts = o.map.points;
      const g = skipEl("g", {}); g.dataset.obj = o.id;
      const shape = pts && pts.length > 2 ? skipEl("polygon", { points: pts.map(p => p.join(",")).join(" ") })
        : skipEl("rect", { x, y, width: rw, height: rh });
      shape.setAttribute("stroke-width", size / 12);
      shape.setAttribute("class", "skipshape" + (o.skipped ? " gone" : "") + (skipPick.has(o.id) ? " sel" : "") + (o.current && !o.skipped ? " current" : ""));
      g.append(shape);
      if (o.skipped) for (const [a, b, c, d] of [[x, y, x + rw, y + rh], [x + rw, y, x, y + rh]])
        g.append(skipEl("line", { x1: a, y1: b, x2: c, y2: d, class: "skipcross", "stroke-width": size / 12 }));
      const t = skipEl("text", { x: x + rw / 2, y: y + rh / 2, "text-anchor": "middle", "dominant-baseline": "central",
        "font-size": size, class: "skipnum" });
      t.textContent = o.n; t.style.pointerEvents = "none";
      g.append(t);
      if (!o.skipped) { g.style.cursor = "pointer"; g.onclick = () => toggleSkip(o.id); }
      svg.append(g);
    }
  }
  const list = $("skiplist"); list.textContent = "";
  for (const o of objs) {
    const row = document.createElement("button");
    row.className = "btn"; row.dataset.obj = o.id; row.style.textAlign = "left";
    row.textContent = skipName(o) + (o.skipped ? " — skipped" : o.current ? " — printing now" : "") + (skipPick.has(o.id) ? " ✓ skip" : "");
    if (skipPick.has(o.id)) row.classList.add("skippick");
    row.disabled = o.skipped; if (!o.skipped) row.onclick = () => toggleSkip(o.id);
    list.append(row);
  }
  const n = skipPick.size, all = n > 0 && n >= left.length;
  $("skipgo").textContent = all ? "That is every piece left — use Stop" : `Skip ${n} piece${n === 1 ? "" : "s"}`;
  $("skipgo").disabled = n === 0 || all;
  $("skipgo").hidden = left.length < 2;  // nothing to choose: the note says why, no "Skip 0 objects"
}
function toggleSkip(id) {
  const o = skipObjs.find(x => x.id === id);
  if (!o || o.skipped) return;
  skipPick.has(id) ? skipPick.delete(id) : skipPick.add(id);
  paintSkip();
}
$("skipobj").onclick = async () => {
  skipPick = new Set(); skipObjs = []; skipPlate = null;
  $("skipnote").hidden = true;
  try {
    const r = await rpc("print_objects", {});
    skipObjs = r.objects || []; skipPlate = r.plate || null;
    $("skipnote").textContent = r.note || ""; $("skipnote").hidden = !r.note;
  } catch (e) { $("skipnote").textContent = e.message; $("skipnote").hidden = false; }
  paintSkip(); $("skipsheet").hidden = false;
};
$("skipgo").onclick = () => {
  const picked = skipObjs.filter(o => skipPick.has(o.id)), objects = picked.map(o => o.id);
  if (!objects.length) return;
  const names = picked.map(skipName).join(", ").replace(/, ([^,]*)$/, " and $1");
  act(async () => ask(`Skip ${names}? They stop printing now and cannot be brought back.`,
    await rpc("prepare_skip_objects", { objects }), "Yes, skip", true,
    t => act(async () => { await rpc("confirm_skip_objects", { token: t, idempotency_key: key() }); $("skipsheet").hidden = true; },
      `${objects.length} object${objects.length === 1 ? "" : "s"} skipped`)));
};
$("cno").onclick = () => { $("confirm").hidden = true; onYes = null; const f = offNo; offNo = null; if (f) f(); };
// A tap on the dark backdrop closes a sheet (and cancels a pending confirmation); the key sheet stays until saved.
for (const sh of document.querySelectorAll(".sheet")) sh.addEventListener("click", e => {
  if (sh.dataset.swiped) return delete sh.dataset.swiped;
  if (e.target === sh && sh.id !== "login") { sh.hidden = true; if (sh.id === "confirm") onYes = null; if (sh.id === "warn") loadFil(); }
});
// A swipe on the backdrop scrolls the sheet, never the page under it (the user).
for (const sh of document.querySelectorAll(".sheet")) {
  let y = null;
  sh.addEventListener("touchstart", e => { y = e.target === sh ? e.touches[0].clientY : null; delete sh.dataset.swiped; }, { passive: true });
  sh.addEventListener("touchmove", e => {
    if (e.target !== sh) return;
    e.preventDefault();
    if (y == null || e.touches.length > 1) return;
    const ny = e.touches[0].clientY;
    sh.firstElementChild.scrollTop += y - ny; y = ny; sh.dataset.swiped = "1";
  }, { passive: false });
}
$("cyes").onclick = () => { $("confirm").hidden = true; const f = onYes; onYes = null; if (f) f(); };

