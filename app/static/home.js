const presets = JSON.parse(document.getElementById("presets").textContent);
const form = document.getElementById("watch-form");
const fields = form.elements;
const list = document.getElementById("windows");
const verdict = document.getElementById("verdict");
const error = document.getElementById("form-error");
const tabs = [...document.querySelectorAll("[data-route]")];
let flights = [];

const money = (value) =>
  "$" + value.toLocaleString("en-US", { minimumFractionDigits: value % 1 ? 2 : 0, maximumFractionDigits: 2 });
const el = (tag, className, text = "") => Object.assign(document.createElement(tag), { className, textContent: text });
const joined = (items) => items.join(" and ");

/* The view outside depends on when the flight leaves. */
const view = (minutes) => {
  const hour = minutes / 60;
  const day = (hour - 4.5) / 16; // 4:30 AM to 8:30 PM, left to right
  const sky = hour < 7 ? "#F9A3B9" : hour < 11 ? "#8ECDF2" : hour < 16 ? "#55AEEA" : hour < 19.5 ? "#FF9D5C" : "#2B2282";
  return { sky, x: 12 + 76 * day, y: 44 - 30 * Math.sin(Math.PI * Math.min(Math.max(day, 0), 1)) };
};

/* Mirrors FlightRules.allow() in providers/base.py, but says which rules were broken. */
const broken = (flight) => {
  const [from, until] = [fields.earliest_depart_hour.value, fields.latest_depart_hour.value];
  const reasons = [];
  if (fields.nonstop_only.checked && flight.stops) reasons.push(flight.stops === 1 ? "1 stop" : `${flight.stops} stops`);
  if (fields.include_carry_on.checked && !flight.carry_on) reasons.push("no carry-on");
  if (from !== "" && flight.minutes < from * 60) reasons.push("leaves too early");
  if (until !== "" && flight.minutes > until * 60) reasons.push("leaves too late");
  return reasons;
};

const buildWindows = () => {
  list.replaceChildren(...flights.map((flight, i) => {
    const { sky, x, y } = view(flight.minutes);
    const item = el("li", "window");
    item.style.setProperty("--i", i);
    const glass = el("div", "glass");
    glass.style.setProperty("--view", sky);
    glass.style.setProperty("--sun-x", `${x}%`);
    glass.style.setProperty("--sun-y", `${y}%`);
    const fare = el("div", "fare");
    fare.append(
      el("b", "", money(flight.price)),
      el("span", "", flight.time),
      el("span", "kind", flight.stops ? `${flight.stops} stop${flight.stops > 1 ? "s" : ""}` : "Nonstop"),
    );
    const shade = el("div", "shade");
    shade.append(el("p", ""), el("s", "", money(flight.price)));
    glass.append(el("div", "sun"), el("div", "cloud"), fare, shade);
    item.append(glass);
    return item;
  }), el("li", "count"));
};

const applyRules = () => {
  const reasons = flights.map(broken);
  list.querySelectorAll(".window").forEach((item, i) => {
    const shut = reasons[i].length > 0;
    item.classList.toggle("shut", shut);
    item.querySelector(".fare").setAttribute("aria-hidden", shut);
    if (shut) {
      const text = joined(reasons[i]);
      item.querySelector(".shade p").textContent = text[0].toUpperCase() + text.slice(1);
    }
  });

  const open = reasons.filter((list) => !list.length).length;
  list.querySelector(".count").replaceChildren(el("b", "", open), open === 1 ? "fits your rules" : "fit your rules");

  const cheapest = flights.reduce((a, b) => (b.price < a.price ? b : a));
  const best = flights.filter((_, i) => !reasons[i].length).sort((a, b) => a.price - b.price)[0];
  const limit = Number(fields.max_price.value);
  const strong = (value) => el("strong", "", money(value));
  const line = [];
  if (!best) line.push("None of these five fit your rules, so we'd stay quiet until one does.");
  else if (best === cheapest) line.push("The cheapest seat here is ", strong(best.price), ", and it fits your rules.");
  else {
    const why = joined(broken(cheapest)).replace(/^(\d|no )/, "has $1");
    line.push("The cheapest seat here is ", strong(cheapest.price), `, but it ${why}. The cheapest you'd take is `, strong(best.price), ".");
  }
  if (best && limit > 0) {
    if (best.price <= limit) line.push(" That's within your limit, so you'd hear from us right away.");
    else line.push(" You'd hear from us once it's ", strong(limit), " or less.");
  }
  verdict.replaceChildren(...line);

  for (const select of [fields.earliest_depart_hour, fields.latest_depart_hour]) {
    select.closest(".rule").classList.toggle("set", select.value !== "");
  }
  const hour = (select) => select.selectedOptions[0].textContent;
  const [from, until] = [fields.earliest_depart_hour, fields.latest_depart_hour];
  const rules = [];
  if (fields.nonstop_only.checked) rules.push("nonstop");
  if (fields.include_carry_on.checked) rules.push("carry-on included");
  if (from.value !== "") rules.push(`leaving ${hour(from)} or later`);
  if (until.value !== "") rules.push(`leaving by ${hour(until)}`);
  document.getElementById("plan").textContent = rules.length
    ? `Your rules: ${rules.join(", ")}.`
    : "No rules set, so any flight counts.";
};

const showRoute = (index, prefill) => {
  const preset = presets[index];
  flights = preset.flights;
  if (prefill) {
    for (const [name, value] of Object.entries(preset.form)) {
      if (fields[name].type === "checkbox") fields[name].checked = value;
      else fields[name].value = value ?? "";
    }
  }
  tabs.forEach((tab, i) => tab.setAttribute("aria-pressed", i === index));
  buildWindows();
  requestAnimationFrame(() => requestAnimationFrame(applyRules)); // let the shades start open
};

tabs.forEach((tab, i) => tab.addEventListener("click", () => showRoute(i, true)));
for (const field of fields) field.addEventListener("input", applyRules);
/* Only the demo starts filled in. A paying customer should choose their own route. */
showRoute(0, document.currentScript.dataset.prefill === "yes" && !fields.origin.value);

/* --- submitting --- */

const problems = {
  origin: "Enter a 3-letter airport code, like AUS.",
  destination: "Enter a 3-letter airport code, like CUN.",
  depart_date: "Choose a departure date from today onward.",
  return_date: "Choose a return date from today onward.",
  max_price: "Enter a price between $0.01 and $100,000.",
  contact_email: "Enter a valid email address.",
};
const button = form.querySelector("button");

const showProblem = (name, message) => {
  error.textContent = message;
  fields[name]?.focus();
};

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  error.textContent = "";
  const invalid = Object.keys(problems).find((name) => !fields[name].checkValidity());
  if (invalid) return showProblem(invalid, problems[invalid]);

  const body = {};
  for (const field of fields) {
    if (field.name) body[field.name] = field.type === "checkbox" ? field.checked : field.value || null;
  }
  button.disabled = true;
  try {
    const response = await fetch("/api/watches", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const result = await response.json();
    if (response.ok) return location.assign(result.checkout_url);
    // Validation errors arrive as a list, everything else as a sentence.
    if (Array.isArray(result.detail)) {
      const { loc, msg } = result.detail[0];
      const ours = msg.startsWith("Value error, ");
      showProblem(loc.at(-1), ours ? msg.slice(13) : problems[loc.at(-1)] ?? msg);
    } else showProblem(null, result.detail);
  } catch {
    error.textContent = "Couldn't connect. Check your connection and try again.";
  }
  button.disabled = false;
});
// Browsers restore a disabled button when you come back from checkout.
addEventListener("pageshow", () => { button.disabled = false; });
