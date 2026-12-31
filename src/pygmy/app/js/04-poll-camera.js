// A Home Assistant (or other app) asking to connect, polled app-wide (no printer needed). Per request id:
// answered ones never come back; one closed without an answer is asked again after 30 s if still pending.
const pairState = {};  // id -> { done, open, closedAt }
function askPairs(reqs) {
  const now = Date.now(), live = new Set((reqs || []).map(q => q.id));
  for (const [id, t] of Object.entries(pairState)) {
    if (!t.open || t.done) continue;
    if ($("confirm").hidden || $("ctitle").textContent !== t.title) { t.open = false; t.closedAt = now; }  // dismissed without an answer
    else if (!live.has(id)) { $("confirm").hidden = true; onYes = null; offNo = null; t.open = false; t.done = true; }  // gone (expired or answered elsewhere): close our sheet
  }
  const r = (reqs || []).find(q => { const t = pairState[q.id]; return !t || (!t.done && !t.open && now - t.closedAt >= 30000); });
  if (!r || !$("confirm").hidden) return;
  const title = `${r.name} (${r.ip}) wants to connect to Pygmy`;
  const t = pairState[r.id] = { done: false, open: true, closedAt: 0, title };
  const answer = allow => { t.done = true; t.open = false; return act(async () => {
    try { await rpc("pair_answer", { id: r.id, allow }); }
    catch (e) { t.done = false; t.closedAt = Date.now(); throw e; }  // still pending on the server: ask again in 30 s; act shows the reason
  }, allow ? "Allowed" : "Denied"); };
  ask(title, { text: (r.replaces ? `It replaces the device “${r.replaces}”. ` : "") + "Allow it only if you just started this yourself." },
    "Allow", false, () => answer(true), "Deny", () => answer(false));
}
async function pairPoll() {
  // Not in Overview columns (embed): the parent page asks, once.
  if (!EMBED && token && !document.hidden) { try { askPairs(await rpc("pair_requests", {})); } catch (e) {} }
  setTimeout(pairPoll, 2000);
}
pairPoll();
async function poll() {
  if (token && !document.hidden && $("tab-ov").hidden) {  // on the Overview the columns do their own polling
    try { const st = await rpc("status", {}); render(st); } catch (e) { $("online").textContent = "Pygmy not responding"; }
  }
  setTimeout(poll, 2000);
}

let camAt = 0, camKind = null, camUrls = null, pc = null, camGen = 0;
// WebRTC: live video for the printers whose camera is RTSP only. Any failure falls back to JPEG polling.
function stopWebrtc() {
  camGen++;  // a handshake still in flight is now stale
  if (pc) { try { pc.close(); } catch (e) {} pc = null; }
  const v = $("camvideo"), old = v.srcObject;
  v.hidden = true; v.srcObject = null;
  if (old) old.getTracks().forEach(t => t.stop());
  $("cam").hidden = false; $("cammsg").hidden = false;
}
function watchFrames(v) {
  if (!v.requestVideoFrameCallback) return;
  const tick = () => { camAt = Date.now(); $("cammsg").hidden = true; v.requestVideoFrameCallback(tick); };
  v.requestVideoFrameCallback(tick);
}
async function camInfo() {
  try { camUrls = await rpc("camera_urls", {}); camKind = camUrls.kind || "jpeg"; }
  catch (e) { camUrls = null; camKind = camKind || "jpeg"; }
  return camUrls;
}
async function webrtcStart() {
  const gen = camGen, v = $("camvideo"), stream = new MediaStream();
  const p = new RTCPeerConnection();
  pc = p;
  try {
    p.addTransceiver("video", { direction: "recvonly" });
    p.ontrack = e => {
      if (gen !== camGen) return;
      stream.addTrack(e.track); v.srcObject = stream;
      v.hidden = false; $("cam").hidden = true; $("cammsg").hidden = true;
      watchFrames(v);
    };
    p.onconnectionstatechange = () => {
      if (p.connectionState === "failed" && gen === camGen) { stopWebrtc(); camKind = "jpeg"; }
    };
    await p.setLocalDescription(await p.createOffer());
    // ICE gathering: LAN candidates arrive at once, don't wait more than 2 s for the rest.
    await new Promise(done => {
      if (p.iceGatheringState === "complete") return done();
      const t = setTimeout(done, 2000);
      p.onicegatheringstatechange = () => { if (p.iceGatheringState === "complete") { clearTimeout(t); done(); } };
    });
    if (gen !== camGen) return "aborted";
    const { answer } = await rpc("camera_webrtc", { offer: p.localDescription.sdp });
    if (gen !== camGen) return "aborted";
    await p.setRemoteDescription({ type: "answer", sdp: answer });
    // No picture in 8 s means no path through go2rtc: back to JPEG polling.
    await new Promise((resolve, reject) => {
      const t = setTimeout(() => reject(new Error("no video")), 8000);
      const check = () => {
        if (gen !== camGen || v.videoWidth) { clearTimeout(t); resolve(); }
        else setTimeout(check, 250);
      };
      check();
    });
    return "ok";
  } catch (e) {
    if (gen === camGen) { stopWebrtc(); return "failed"; }
    return "aborted";
  }
}
// iOS left the popup image frozen until the phone was rotated (2026-11-30): a fresh <img> per frame forces the repaint.
function xyzFrame(url, own = false) {
  const old = $("xyzcam"), img = old.cloneNode();
  img.onload = () => { old.replaceWith(img); if (own && old.src.startsWith("blob:")) URL.revokeObjectURL(old.src); };
  img.src = url;
}
async function camera() {
  // Nothing on the Overview: each column streams its own camera.
  if (token && !document.hidden && $("tab-ov").hidden) {
    if (camKind === null) await camInfo();
    if (camKind === "rtsp" && !pc && $("tab-ov").hidden && (await webrtcStart()) === "failed") camKind = "jpeg";
    if (!pc && $("tab-ov").hidden) {
      try {
        const r = await fetch("/camera/" + PRINTER, { headers: { "Authorization": "Bearer " + token } });
        if (r.ok) {
          const url = URL.createObjectURL(await r.blob()), img = $("cam"), old = img.src;
          img.src = url; xyzFrame(url); if (old.startsWith("blob:")) URL.revokeObjectURL(old);
          camAt = Date.now(); $("cammsg").hidden = true;
        } else if (r.status === 401) askToken();
      } catch (e) {}
    }
    // The XYZ popup has its own <img>: while WebRTC runs, give it a bearer frame fetch.
    if (pc && !$("xyz").hidden) {
      try {
        const r = await fetch("/camera/" + PRINTER, { headers: { "Authorization": "Bearer " + token } });
        if (r.ok) { const u = URL.createObjectURL(await r.blob()); xyzFrame(u, true); }
      } catch (e) {}
    }
  }
  $("camage").textContent = camAt ? Math.round((Date.now() - camAt) / 1000) + " s ago" : "–";
  // XYZ popup open: ask every second, so a jog shows within about one camera frame (the A1 sends one every 2-3 s).
  setTimeout(camera, $("xyz").hidden ? 2500 : 1000);
}
document.addEventListener("visibilitychange", () => { if (document.hidden) stopWebrtc(); });

