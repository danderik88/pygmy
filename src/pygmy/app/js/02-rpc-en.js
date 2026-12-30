// Pygmy speaks Italian to agents; the app shows English. Known refusals get a short English line, the rest a generic one.
const SPOOL_MSG = /(AMS slot [A-D][1-4] (?:is empty now|now holds).*|This file does not match the spools.*)$/;
const EN = [
  // Klipper runs one G-code at a time: Stop, Pause and the like wait until the start routine (heating) is over
  [/filamento già caricato/, "Filament is already loaded: unload it first"],
  [/nessun filamento caricato/, "No filament is loaded"],
  [/esito non osservato/, "Sent. The printer has not confirmed yet: it is busy heating and acts as soon as that step ends"],
  [/3MF affettato/, "Could not prepare this file for printing"],
  [SPOOL_MSG, m => m.match(SPOOL_MSG)[1]],
  [/Set this spool in Filament first/, "Set this spool in Filament first"],
  [/Enter a valid email/, "Enter a valid email"],
  [/Code must be 4 to 8 digits/, "Code must be 4 to 8 digits"],
  [/Wrong or expired code/, "Wrong or expired code"],
  [/Ask for a code first/, "Ask for a code first"],
  [/Could not send the code/, "Could not send the code"],
  [/memoria della stampante non disponibile/, "No storage in the printer: insert a USB stick or SD card (FAT32). Newer printers need one for prints sent from Pygmy"],
  [/Could not slice this model/, "Could not slice this model"],
  [/Slicer not reachable/, "Slicer not reachable"],
  [/This link is not allowed/, "This link is not allowed"],
  [/File is over 100 MB/, "File is over 100 MB"],
  [/No printable file on this page/, "No printable file on this page"],
  [/Could not download this link/, "Could not download this link"],
  [/Could not download this model/, "Could not download this model"],
  [/links? need a .*app token/i, "This link needs a login token"],
  [/engine deve/, "Unknown slicing mode"],
  [/copies: da 1 a 20/, "Copies: 1 to 20"],
  [/Profilo di .* mancante/, "This printer's profile is missing"],
  [/choices deve/, "Invalid print settings"],
  [/non connessa|disconnessa|Collegamento diretto|non risponde/, "Printer offline"],
  [/Z sotto 1 mm/, "Z can't go below 1 mm"],
  [/Asse .* non azzerato/, "That axis is not homed: Home first"],
  [/fuori area/, "Out of range"],
  [/solo per stampanti Klipper/, "Only on Klipper printers"],
  [/Alza Z ad almeno 10 mm/, "Raise Z to at least 10 mm before moving X/Y"],
  [/Piatto da liberare|Piatto non liberato/, "Clear the plate first"],
  [/Movimento precedente ancora in corso/, "Previous move still running"],
  [/nello stato|durante una stampa|ancora in corso/, "Not allowed in the current printer state"],
  [/Assi non azzerati/, "Home all axes first"],
  [/deve essere un numero tra|Temperatura fuori limite|Sopra la soglia/, "Out of range"],
  [/Token|token/, "Confirmation expired, try again"],
  [/Esito dell'ultimo comando/, "Last command outcome unknown: wait a moment and retry"],
  [/Comando( luce)? non partito/, "Command not sent, try again"],
  [/camera/, "Camera did not answer"],
  [/Formato non ammesso/, "Use an STL, 3MF or STEP file"],
  [/invio del file|file incompleto/, "Could not send the file to the printer, try again"],
  [/non più presente in Pygmy/, "File no longer on Pygmy: slice it again"],
  [/non in attesa di risposta/, "This request no longer needs an answer"],
  [/Richiesta non trovata/, "Request not found"],
  [/aggiunte dall'app/, "Only printers added in the app can be changed here"],
  [/movimenti non ancora verificati/, "Moving the axes is not checked on this model yet"],
  [/non ancora testato/, "Not tested on this model yet"],
  [/La stampante non lo chiede più/, "The printer is no longer asking this"],
  [/Risposta .* non disponibile/, "That answer is not available any more"],
  [/zona del taglierino/, "Filament cutter corner: the head can't go there"],
  // Devices: the server's errors are English already, but without a match the user only sees the generic toast.
  [/is already an agent key on the server/, m => m],
  [/a device named .* already exists/, "A device with that name already exists: choose another name"],
  [/^name: 1 to 32 printable characters/, "The name must be 1 to 32 characters"],
  [/^origin: http\(s\) address needed/, "Pygmy can't make a link from this address: open it from its usual one"],
  [/built-in keys are changed on the server/, "Agent keys are set on the server and can't be removed here"],
  [/^no device named/, "That device is no longer in the list"],
  [/devices need Pygmy in control mode/, "Device management needs Pygmy in control mode, not on this build"],
];
const en = m => { const hit = EN.find(([re]) => re.test(m)); return !hit ? m : typeof hit[1] === "function" ? hit[1](m) : hit[1]; };
// Request notes are English already: translate the ones that match, leave the others as they are.
const enNote = m => (EN.find(([re]) => re.test(m)) || [0, m])[1];
async function rpcReal(name, args, translate = true) {
  const resp = await fetch("/", { method: "POST", headers: { "Authorization": "Bearer " + token, "Content-Type": "application/json", "X-Pygmy-App": "1" },
    body: JSON.stringify({ jsonrpc: "2.0", id: Date.now(), method: "tools/call", params: { name, arguments: { printer: PRINTER, ...args } } }) });
  if (resp.status === 401) { askToken(); throw new Error("invalid key"); }
  const msg = await resp.json();
  if (msg.error) { console.warn(msg.error.message); throw new Error(translate ? en(msg.error.message) : msg.error.message); }
  const texts = (msg.result.content || []).filter(c => c.type === "text").map(c => c.text);
  if (msg.result.isError) { let e = texts.join(" "); try { e = JSON.parse(e).errore || e; } catch (x) {} console.warn(e); throw new Error(translate ? en(e) : e); }
  try { return JSON.parse(texts[texts.length - 1]); } catch (e) { return texts.join(" "); }
}

