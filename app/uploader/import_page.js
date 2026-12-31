// Runs inside letterboxd.com/import/. Must be self-contained: Chrome copies it into the page.
async function importOnPage(csv) {
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  const until = async (test, seconds) => {
    for (let i = 0; i < seconds * 2; i++) { const v = test(); if (v) return v; await wait(500); }
    return null;
  };
  const stop = (message) => ({ ok: false, message });
  const text = () => document.body?.innerText ?? "";

  const input = await until(() => document.querySelector("#upload-imdb-import") ?? document.querySelector('input[type="file"]'), 10);
  if (!input) {
    if (document.querySelector("#field-password") || location.pathname.startsWith("/sign-in"))
      return stop("Sign in to Letterboxd in the browser container.");
    return stop("Letterboxd did not show its import page. It may want to check that you are human: open the browser container and take a look.");
  }
  const files = new DataTransfer();
  files.items.add(new File([csv], "projector.csv", { type: "text/csv" }));
  input.files = files.files;
  input.dispatchEvent(new Event("change", { bubbles: true }));

  if (!(await until(() => /matching complete/i.test(text()), 180)))
    return stop("Letterboxd did not finish matching the films.");
  const go = await until(() => document.querySelector("a.submit-matched-films, button.submit-matched-films"), 10);
  if (!go) return stop("Letterboxd's import page has changed, so the uploader could not find the Import button.");
  go.click();
  const saved = await until(() => text().match(/saved\s+(\d+)\s+films?/i) ?? text().match(/import complete/i), 180);
  if (!saved) return stop("Letterboxd did not confirm the import. It will be tried again, which is safe.");
  // The counter climbs while it saves. Wait for it to hold still before closing the tab.
  let last = "", still = 0;
  for (let i = 0; i < 180 && still < 5; i++) {
    const now = text().match(/saved\s+\d+\s+films?/i)?.[0] ?? "done";
    still = now === last ? still + 1 : 0;
    last = now;
    await wait(1000);
  }
  return { ok: true, saved: Number(last.match(/\d+/)?.[0] ?? 0), message: "Letterboxd " + (last === "done" ? "finished the import." : last.toLowerCase() + ".") };
}
