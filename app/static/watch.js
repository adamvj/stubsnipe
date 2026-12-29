const REFRESH_MS = 5000;
const live = () => document.getElementById("live");

const localiseTimes = () => {
  for (const time of document.querySelectorAll("time")) {
    time.textContent = new Date(time.dateTime).toLocaleString([], {
      month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit",
    });
  }
};

/* Fly the plane and its price tag from where they were to where they are now. */
const glide = (before) => {
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const timing = { duration: 1100, easing: "cubic-bezier(.45, 0, .2, 1)" };
  for (const part of live().querySelectorAll(".plane, .tag")) {
    const { left, top } = part.style;
    if (before.top) part.animate([{ left: before.left, top: before.top }, { left, top }], timing);
  }
  for (const line of live().querySelectorAll(".plot > svg:not(.plane)")) {
    line.animate([{ clipPath: "inset(-20% 100% -20% 0)" }, { clipPath: "inset(-20% 0 -20% 0)" }], timing);
  }
};

/* The server renders the page, so refreshing means swapping in its newer copy. */
const refresh = async () => {
  const response = await fetch(location.href);
  if (!response.ok) return;
  const next = new DOMParser().parseFromString(await response.text(), "text/html").getElementById("live");
  if (!next || next.dataset.version === live().dataset.version) return;
  const { left, top } = live().querySelector(".plane")?.style ?? {};
  live().replaceWith(next);
  localiseTimes();
  glide({ left, top });
};

document.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-post]");
  if (!button) return;
  button.disabled = true;
  try {
    const response = await fetch(button.dataset.post, { method: "POST" });
    const body = await response.json();
    if (!response.ok) throw new Error(body.detail);
    if (body.checkout_url) return location.assign(body.checkout_url);
    await refresh();
    document.querySelector(".trip").scrollIntoView({ block: "start", behavior: "smooth" });
  } catch (problem) {
    document.getElementById("action-error").textContent = problem.message;
    button.disabled = false;
  }
});

setInterval(() => {
  const waiting = ["active", "pending_payment"].includes(live().dataset.status);
  const busy = live().querySelector("[data-post]:disabled") || live().contains(document.activeElement);
  if (waiting && !busy && !document.hidden) refresh().catch(() => {});
}, REFRESH_MS);
localiseTimes();
