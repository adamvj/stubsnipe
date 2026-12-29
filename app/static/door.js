/* The door scanner. The server decides who gets in. If it can't be reached, this phone checks
   passes against the list it loaded earlier, and reports back when the signal returns. */

const root = document.querySelector("[data-door]");
const part = (name) => root.querySelector(`[data-${name}]`);
const API = root.dataset.api; // the host's address for this event, or the door staff's
const QUEUE = `door-${root.dataset.door}`; // scans the server hasn't heard about yet
const PATIENCE_MS = 4000;

let guests = new Map(); // id -> guest
let byHash = new Map(); // SHA-256 of a pass -> guest

/* The queue outlives a reload. It holds guest ids, never passes. */
let queue = [];
try { queue = JSON.parse(localStorage.getItem(QUEUE)) ?? []; } catch {}
const saveQueue = () => { try { localStorage.setItem(QUEUE, JSON.stringify(queue)); } catch {} };

const load = (list) => {
  guests = new Map(list.guests.map((guest) => [guest.id, guest]));
  byHash = new Map(list.guests.map((guest) => [guest.token_hash, guest]));
  for (const scan of queue) markInside(guests.get(scan.guest_id), scan.at);
  showCount();
  showNames();
};
const markInside = (guest, at) => {
  if (guest && guest.status !== "checked_in") Object.assign(guest, { status: "checked_in", checked_in_at: at });
};
const showCount = () => {
  const all = [...guests.values()];
  part("inside").textContent = all.filter((g) => g.status === "checked_in").length;
  part("expected").textContent = all.filter((g) => ["confirmed", "checked_in"].includes(g.status)).length;
};

const hash = async (text) => {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(bytes)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
};
const newId = () => crypto.randomUUID?.() ?? `${Date.now()}-${Math.random()}`;
const clock = (iso) => new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

/* --- talking to the server --- */

const online = (yes) => {
  const line = part("signal");
  line.dataset.state = yes ? "on" : "off";
  line.textContent = yes ? "Online" : queue.length ? `No signal, ${queue.length} to send` : "No signal";
};

/* Returns null when the server couldn't be reached, which is different from it saying no. */
const ask = async (path, body) => {
  try {
    const response = await fetch(`${API}/${path}`, {
      method: body ? "POST" : "GET",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body && JSON.stringify(body),
      signal: AbortSignal.timeout(PATIENCE_MS),
    });
    if (response.status >= 500) throw new Error("server trouble");
    online(true);
    return { ok: response.ok, signedOut: [401, 404].includes(response.status), data: await response.json() };
  } catch {
    online(false);
    return null;
  }
};

/* --- checking someone in --- */

const checkIn = async ({ token, guest }) => {
  const scan_id = newId();
  guest ??= token && byHash.get(await hash(token));
  // This phone already let them in but hasn't been able to say so. Don't ask, it's a repeat.
  if (guest && queue.some((scan) => scan.guest_id === guest.id)) {
    return flash("already_scanned", guest.name, guest.checked_in_at);
  }
  const reply = await ask("checkin", token ? { qr_token: token, scan_id } : { guest_id: guest.id, scan_id });
  if (reply) {
    if (!reply.ok) return flash("invalid", null, null, reply.data.detail ?? "Sign in again on this phone.");
    const { result, guest_name, checked_in_at } = reply.data;
    if (guest && checked_in_at) markInside(guest, checked_in_at);
    flash(result, guest_name, checked_in_at);
    if (!guest && guest_name) refresh(); // they joined after the list was loaded
  } else if (guest?.status === "confirmed") {
    const at = new Date().toISOString();
    markInside(guest, at);
    queue.push({ guest_id: guest.id, scan_id, at, name: guest.name });
    saveQueue();
    online(false);
    flash("valid", guest.name, at, "No signal. Saved on this phone.");
  } else if (guest) {
    flash(guest.status === "checked_in" ? "already_scanned" : guest.status, guest.name, guest.checked_in_at);
  } else {
    flash("invalid", null, null, "No signal, and this pass isn't on the list we loaded.");
  }
  showCount();
  showNames();
};

/* The same scan_id every time, so the server can tell a repeat from a second entry. */
let syncing = false;
const sync = async () => {
  if (syncing) return;
  syncing = true;
  while (queue.length) {
    const { guest_id, scan_id, name, at } = queue[0];
    const reply = await ask("checkin", { guest_id, scan_id });
    if (!reply || reply.signedOut) break; // keep the queue until this phone is let back in
    if (reply.ok && reply.data.result !== "valid") {
      const line = document.createElement("li");
      line.textContent = `${name} was let in here at ${clock(at)} without a signal, but had already been checked in or removed. Two people may have used that pass.`;
      part("conflicts").append(line);
    }
    queue.shift();
    saveQueue();
  }
  syncing = false;
};
const refresh = async () => {
  await sync();
  const reply = await ask("door");
  if (reply?.ok) load(reply.data);
};

/* --- the big answer --- */

const ANSWERS = {
  valid: ["yes", "Let them in"],
  already_scanned: ["no", "Already scanned"],
  waitlisted: ["no", "On the waitlist"],
  cancelled: ["no", "Not coming"],
  removed: ["no", "Off the list"],
  invalid: ["no", "Not a pass for this event"],
};
let closing;
const flash = (result, name, at, why) => {
  const [state, verdict] = ANSWERS[result] ?? ANSWERS.invalid;
  const box = part("flash");
  box.dataset.state = state;
  part("mark").setAttribute("d", state === "yes" ? "M4 12.5l5.5 5.5L20 6.5" : "M5 5l14 14M19 5L5 19");
  part("verdict").textContent = verdict;
  part("who").textContent = name ?? "";
  part("why").textContent = why ?? (result === "already_scanned" && at ? `First used at ${clock(at)}` : "");
  box.hidden = false;
  box.focus();
  navigator.vibrate?.(state === "yes" ? 80 : [120, 80, 120]);
  clearTimeout(closing);
  // Good news clears itself. Bad news waits for a tap.
  if (state === "yes") closing = setTimeout(() => { box.hidden = true; }, 2200);
};
part("flash").addEventListener("click", () => { part("flash").hidden = true; });
document.addEventListener("keydown", (event) => {
  if (["Escape", "Enter", " "].includes(event.key) && !part("flash").hidden) { event.preventDefault(); part("flash").hidden = true; }
});

/* --- camera --- */

let [lastToken, lastSeen] = [null, 0];
const onRead = (token) => {
  // The camera reads a pass many times a second. Only the first counts until it leaves the
  // frame, or a guest who has just been let in would turn red.
  const repeat = token === lastToken && Date.now() - lastSeen < 2500;
  [lastToken, lastSeen] = [token, Date.now()];
  if (!repeat && part("flash").hidden) checkIn({ token });
  else if (!repeat) lastToken = null;
};
part("start-camera").addEventListener("click", async ({ currentTarget: button }) => {
  button.disabled = true;
  part("camera-error").textContent = "";
  try {
    const reader = new Html5Qrcode("camera", { formatsToSupport: [Html5QrcodeSupportedFormats.QR_CODE], verbose: false });
    const box = (w, h) => { const side = Math.floor(Math.min(w, h) * 0.75); return { width: side, height: side }; };
    await reader.start({ facingMode: "environment" }, { fps: 12, qrbox: box }, onRead, () => {});
    button.hidden = true;
    stayAwake();
  } catch {
    part("camera-error").textContent = "The camera didn't start. Allow camera access for this site, or find guests by name below.";
    button.disabled = false;
  }
});

/* A phone that locks itself between guests is no use at a door. */
const stayAwake = async () => {
  try { await navigator.wakeLock?.request("screen"); } catch {}
};
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && part("start-camera").hidden) stayAwake();
});

/* --- finding someone by name --- */

const showNames = () => {
  const words = part("search").value.trim().toLowerCase();
  const all = [...guests.values()];
  // With nothing typed, show who just came in.
  const found = words
    ? all.filter((guest) => guest.name.toLowerCase().includes(words)).slice(0, 8)
    : all.filter((guest) => guest.checked_in_at).sort((a, b) => (a.checked_in_at < b.checked_in_at ? 1 : -1)).slice(0, 5);
  part("names-label").textContent = found.length ? (words ? "" : "Just in") : words ? "Nobody by that name" : "";
  part("names").replaceChildren(...found.map((guest) => {
    const [item, button] = [document.createElement("li"), document.createElement("button")];
    const label = { confirmed: "Check in", checked_in: `In at ${clock(guest.checked_in_at)}`, waitlisted: "Waiting", cancelled: "Not coming", removed: "Off the list" }[guest.status];
    item.append(Object.assign(document.createElement("span"), { textContent: guest.name }), button);
    button.textContent = label;
    button.className = "plain";
    button.disabled = guest.status !== "confirmed";
    button.addEventListener("click", () => checkIn({ guest }));
    return item;
  }));
};
part("search").addEventListener("input", showNames);
root.querySelectorAll("[data-demo-pass]").forEach((button) => {
  button.addEventListener("click", () => checkIn({ token: button.dataset.demoPass }));
});

load(JSON.parse(root.querySelector("[data-list]").textContent));
online(navigator.onLine);
refresh();
setInterval(refresh, 8000);
addEventListener("online", refresh);
addEventListener("offline", () => online(false));
