// Asks Projector for approved films every 30 minutes and imports them through
// Letterboxd's own import page, in this browser, as you.
//
// It uses the session you already have. If Letterboxd shows a sign-in page or a
// human check, it stops and has Projector tell you.
importScripts("import_page.js");
const IMPORT_URL = "https://letterboxd.com/import/";
let running = false;

const ready = fetch(chrome.runtime.getURL("config.json")).then((r) => r.json()); // written by Projector

// Created whenever this starts, since a restarted container can lose its alarms.
chrome.alarms.get("check").then((a) => a ?? chrome.alarms.create("check", { delayInMinutes: 0.5, periodInMinutes: 30 }));
chrome.runtime.onStartup.addListener(() => {}); // makes Chromium start this file
chrome.alarms.onAlarm.addListener(async () => {
  // After a failed import, wait six hours rather than opening a tab every half hour,
  // unless you have signed in since.
  const { retryAt = 0, who } = await chrome.storage.local.get(["retryAt", "who"]);
  check(Date.now() < retryAt && who === (await signedInAs()));
});
chrome.action.onClicked.addListener(() => check());

async function api(path, body) {
  const { address, key } = await ready;
  const r = await fetch(address + path, {
    method: body ? "POST" : "GET",
    headers: { Authorization: "Bearer " + key, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
    signal: AbortSignal.timeout(20000),
  });
  if (!r.ok) throw new Error("Projector answered " + r.status);
  return r.json();
}

// Who this browser is signed in as, so Settings can show it. Empty if nobody.
async function signedInAs() {
  const c = await chrome.cookies.get({ url: "https://letterboxd.com", name: "letterboxd.signed.in.as" }).catch(() => null);
  return c ? c.value.replace(/^"|"$/g, "") : "";
}

async function check(waiting = false) {
  if (running) return "Already uploading.";
  running = true;
  let text;
  try {
    const job = await api("/api/uploader/next?signed_in_as=" + encodeURIComponent(await signedInAs()));
    if (!job.count) text = "Nothing to upload.";
    else if (waiting) text = "Waiting before trying again.";
    else {
      const result = await upload(job.csv).catch((e) => ({ ok: false, message: String(e.message || e) }));
      await api("/api/uploader/result", { ...result, batch: job.batch, count: job.count });
      await chrome.storage.local.set({ retryAt: result.ok ? 0 : Date.now() + 6 * 3600e3, who: await signedInAs() });
      text = result.message;
    }
  } catch (e) { text = e.message; }
  running = false;
  console.log(text);
  return text;
}

async function upload(csv) {
  const tab = await chrome.tabs.create({ url: IMPORT_URL, active: false });
  try {
    await loaded(tab.id);
    let out;
    try {
      [out] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, func: importOnPage, args: [csv] });
    } catch { throw new Error("The Letterboxd import page did not open properly."); }
    return out?.result ?? { ok: false, message: "The Letterboxd page closed or moved before the import finished." };
  } finally { chrome.tabs.remove(tab.id).catch(() => {}); }
}

async function loaded(id) {
  for (let i = 0; i < 60; i++) {
    if ((await chrome.tabs.get(id)).status === "complete") return;
    await new Promise((r) => setTimeout(r, 1000));
  }
  throw new Error("Letterboxd took too long to load.");
}
