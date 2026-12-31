// Everything here is a convenience: each form also works as a plain page load.
const $ = (s) => document.querySelector(s);
// Not form.action: these forms have buttons named "action", which shadow it.
const urlOf = (form) => form.getAttribute("action");
const post = (url, body) => fetch(url, { method: "POST", body, headers: { "x-projector": "1" } });
let timer;

function toast(text, undo) {
  const t = $("#toast");
  t.textContent = text;
  if (undo) {
    const b = document.createElement("button");
    b.textContent = "Undo";
    b.onclick = undo;
    t.append(b);
  }
  t.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => (t.hidden = true), 8000);
}

document.querySelectorAll(".decide").forEach((form) =>
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const action = e.submitter?.value ?? "mine";
    const data = new FormData(form);
    data.set("action", action);
    form.querySelectorAll("button").forEach((b) => (b.disabled = true));
    const r = await post(urlOf(form), data).catch(() => null);
    form.querySelectorAll("button").forEach((b) => (b.disabled = false));
    if (!r?.ok) return toast("That did not save. Try again.");
    const row = form.closest("li");
    const next = row.nextElementSibling ?? row.previousElementSibling;
    row.remove();
    const counts = await r.json();
    if (!next) return location.reload();
    next.querySelector("button")?.focus({ preventScroll: true });
    $("#n-pending").textContent = counts.pending;
    const bulk = $(".bulk [name=ids]");
    if (bulk) {
      bulk.value = bulk.value.split(",").filter((i) => !urlOf(form).endsWith("/" + i)).join(",");
      const n = bulk.value.split(",").length;
      $(".bulk strong").textContent = $(".bulk strong").textContent.replace(/\d+/, n);
    }
    toast(action === "mine" ? "Added to the next file" : "Skipped", async () => {
      const undo = new FormData();
      undo.set("action", "undo");
      await post(urlOf(form), undo);
      location.reload();
    });
  })
);

// Keep stars and the rewatch box as you set them, so "all of these" uses your choices.
document.querySelectorAll(".decide").forEach((form) =>
  form.addEventListener("change", async () => {
    const data = new FormData(form);
    data.set("action", "save");
    const r = await post(urlOf(form), data).catch(() => null);
    if (!r?.ok) toast("That did not save. Try again.");
  })
);

document.querySelectorAll(".filter select").forEach((s) => s.addEventListener("change", () => s.form.requestSubmit()));

$("#download")?.form.addEventListener("submit", () => setTimeout(() => ($("#imported").disabled = false), 800));

$("#plex")?.addEventListener("click", async () => {
  const state = $("#plex-state");
  const tab = window.open("", "_blank"); // open inside the click, or the browser blocks it
  const r = await post("/plex/connect").then((x) => x.json()).catch(() => ({ error: "Could not reach Projector" }));
  if (r.error) { tab?.close(); state.textContent = r.error; return; }
  if (tab) { tab.opener = null; tab.location = r.url; } else location.assign(r.url);
  state.textContent = "Waiting for you to approve in the other tab";
  for (let i = 0; i < 90; i++) {
    await new Promise((d) => setTimeout(d, 2000));
    const c = await post("/plex/check").then((x) => x.json()).catch(() => ({}));
    if (c.connected) { state.textContent = "Connected. Save to start syncing."; return; }
  }
  state.textContent = "Timed out. Try again.";
});

$("#show-password")?.addEventListener("click", async (e) => {
  const out = $("#browser-password");
  if (out.textContent) { out.textContent = ""; e.target.textContent = "Show password"; return; }
  const r = await post("/browser-password/show").then((x) => x.json()).catch(() => null);
  if (!r) return toast("Could not read the password.");
  out.textContent = r.password;
  e.target.textContent = "Hide password";
});
