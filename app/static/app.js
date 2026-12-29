const send = async (url, { method = "POST", body } = {}) => {
  const response = await fetch(url, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body && JSON.stringify(body),
  });
  const result = await response.json();
  if (response.ok) return result;
  // Validation errors arrive as a list, everything else as a sentence.
  const first = Array.isArray(result.detail) ? result.detail[0] : null;
  const field = first?.loc.at(-1);
  const text = first?.msg.startsWith("Value error, ") ? first.msg.slice(13) : problems[field] ?? first?.msg;
  throw Object.assign(new Error(text ?? result.detail), { field });
};

const problems = {
  email: "Enter a valid email address.",
  name: "Enter your name.",
  title: "Give the event a name.",
  neighborhood: "Say which part of town it's in.",
  event_start_at: "Choose when doors open.",
  capacity: "Enter how many people can come, from 1 to 10,000.",
  secret_address: "Enter the street address. Guests won't see it until the reveal.",
};
const say = (problem) => (problem instanceof TypeError ? "Couldn't connect. Check your signal and try again." : problem.message);

/* --- forms --- */

const onSubmit = (selector, handler) => {
  const form = document.querySelector(selector);
  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const [error, button] = [form.querySelector(".error"), form.querySelector("button:not([type=button])")];
    error.textContent = "";
    const bad = [...form.elements].find((field) => !field.checkValidity());
    if (bad) {
      error.textContent = problems[bad.name] ?? "Check this field.";
      return bad.focus();
    }
    button.disabled = true;
    try {
      await handler(form, Object.fromEntries(new FormData(form)));
    } catch (problem) {
      error.textContent = say(problem);
      form.elements[problem.field]?.focus?.();
    }
    button.disabled = false;
  });
  return form;
};

onSubmit("[data-email-form]", async (form, body) => {
  form.querySelector(".note").textContent = (await send("/api/sign-in", { body })).message;
});

onSubmit("[data-rsvp]", async (form, body) => {
  const result = await send(`/api/public/events/${form.dataset.rsvp}/rsvp`, { body });
  const after = document.querySelector(".after-rsvp");
  after.querySelector("p").textContent = result.message;
  const link = after.querySelector("a");
  link.hidden = !result.pass_url;
  if (result.pass_url) link.href = result.pass_url;
  form.hidden = true;
  after.hidden = false;
});

const eventForm = onSubmit("[data-event-form]", async (form, body) => {
  const { url, method } = form.dataset;
  location.assign((await send(url, { method, body })).redirect_url);
});

if (eventForm) {
  const { timezone, title, neighborhood, event_start_at } = eventForm.elements;
  const here = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (timezone.dataset.detect === "yes" && here) {
    if (![...timezone.options].some((option) => option.value === here)) timezone.add(new Option(here.replaceAll("_", " "), here));
    timezone.value = here;
  }
  const preview = document.querySelector("[data-preview]");
  const draw = () => {
    const heading = preview.querySelector("[data-title]");
    heading.textContent = title.value || "Your event";
    const n = heading.textContent.length;
    heading.className = `title ${n <= 14 ? "xl" : n <= 30 ? "l" : n <= 60 ? "m" : "s"}`; // as in _flyer.html
    preview.querySelector("[data-neighborhood]").textContent = neighborhood.value || "Part of town";
    preview.querySelector("[data-starts]").textContent = event_start_at.value
      ? new Date(event_start_at.value).toLocaleString("en-US", { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })
      : "Pick a date";
    preview.className = `flyer paper-${eventForm.elements.paper.value}`;
  };
  eventForm.addEventListener("input", draw);
  draw();
}

/* --- buttons --- */

document.addEventListener("click", async (event) => {
  const copy = event.target.closest("[data-copy]");
  if (copy) {
    const link = new URL(copy.dataset.copy, location.origin).href;
    const before = copy.textContent;
    try {
      await navigator.clipboard.writeText(link);
      copy.textContent = "Copied";
    } catch {
      copy.textContent = link; // clipboard blocked, so show it to copy by hand
      return;
    }
    return setTimeout(() => { copy.textContent = before; }, 1800);
  }

  const button = event.target.closest("[data-send]");
  if (!button) return;
  const { send: url, confirm } = button.dataset;
  if (confirm && button.textContent !== confirm) {
    const before = button.textContent;
    button.textContent = confirm;
    return setTimeout(() => { button.textContent = before; }, 4000);
  }
  button.disabled = true;
  try {
    const result = await send(url);
    if (result.redirect_url) return location.assign(result.redirect_url);
    location.reload();
  } catch (problem) {
    document.getElementById("action-error").textContent = say(problem);
    button.disabled = false;
  }
});

/* --- countdowns --- */

for (const line of document.querySelectorAll("[data-countdown]")) {
  const due = new Date(line.dataset.countdown);
  const tick = () => {
    const left = Math.floor((due - Date.now()) / 1000);
    if (left <= 0) {
      clearInterval(timer);
      line.textContent = line.dataset.done ?? "Any second now";
      // Clocks differ, so give the server a moment before asking again.
      if ("reload" in line.dataset) setTimeout(() => location.reload(), 4000);
      return;
    }
    const [d, h, m, s] = [Math.floor(left / 86400), Math.floor(left / 3600) % 24, Math.floor(left / 60) % 60, left % 60];
    const parts = d ? [`${d}d`, `${h}h`, `${m}m`] : [`${h}h`, `${m}m`, `${String(s).padStart(2, "0")}s`];
    line.innerHTML = "Address goes out in <b></b>";
    line.querySelector("b").textContent = parts.join(" ");
  };
  const timer = setInterval(tick, 1000);
  tick();
}

/* --- the two things to try on the landing page --- */

const flyer = document.querySelector("[data-reveal-demo]");
flyer?.querySelector("button").addEventListener("click", ({ currentTarget: button }) => {
  const out = flyer.classList.toggle("revealed");
  [button.textContent, button.dataset.toggle] = [button.dataset.toggle, button.textContent];
  button.setAttribute("aria-pressed", out);
});

const scan = document.querySelector("[data-scan]");
let firstScan = null;
scan?.addEventListener("click", () => {
  const screen = document.querySelector("[data-scan-demo]");
  const again = firstScan !== null;
  firstScan ??= new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  screen.dataset.state = again ? "no" : "yes";
  screen.querySelector(".verdict").textContent = again ? "Already scanned" : "Let them in";
  screen.querySelector(".who").textContent = again ? `Maya Chen, first used at ${firstScan}` : "Maya Chen";
  scan.textContent = "Scan it again";
});
