"""Web UI. Server-rendered pages, one password, no build step."""
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from zoneinfo import ZoneInfo, available_timezones

from fastapi import FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import __version__, clients, db, sync
from .clients import ServiceError, Tautulli
from .letterboxd_files import read_export, render
from .text import norm

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs full URLs, and Tautulli's key is in them
HERE = Path(__file__).parent
SESSION_DAYS = 90
PAGE = 100
SELF_URL = os.environ.get("SELF_URL", "http://projector:7979")      # how the browser container reaches this one
BROWSER_PORT = os.environ.get("BROWSER_PORT", "7980")
failures = []


@asynccontextmanager
async def lifespan(_):
    db.init()
    write_uploader()
    prepare_browser_login()
    stop = threading.Event()
    if os.environ.get("PROJECTOR_SCHEDULER", "1") == "1":
        threading.Thread(target=sync.scheduler, args=(stop,), daemon=True).start()
    yield
    stop.set()


def write_uploader():
    """Put the extension where the browser container loads it, already knowing its address and key."""
    out = db.DATA_DIR / "uploader"
    key = secrets.token_urlsafe(24)
    try:
        key = json.loads((out / "config.json").read_text())["key"]
    except (OSError, ValueError, KeyError):
        pass
    out.mkdir(exist_ok=True)
    for f in (HERE / "uploader").iterdir():
        shutil.copyfile(f, out / f.name)
    manifest = json.loads((out / "manifest.json").read_text())
    manifest["host_permissions"].append(re.sub(r":\d+$", "", SELF_URL) + "/*")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (out / "config.json").write_text(json.dumps({"address": SELF_URL, "key": key}))
    db.put(uploader_hash=sha(key))


# --- The browser container's login --------------------------------------------------------
# Docker only reads .env when it creates a container, so the password lives in a file instead.
# The browser reads it as it starts, and apply-password.sh restarts it when the file changes.
def browser_password_file():
    return db.DATA_DIR / "browser" / "password"


def set_browser_password(password):
    f = browser_password_file()
    new = f.with_suffix(".new")
    new.touch(mode=0o600)
    new.write_text(password)  # no newline: the container takes the file as it is
    new.replace(f)


def prepare_browser_login():
    """Before anyone can open the browser there has to be a password, so start with a random one."""
    init = browser_password_file().parent / "init"
    init.mkdir(parents=True, exist_ok=True)
    script = init / "apply-password.sh"
    shutil.copyfile(HERE / "browser" / "apply-password.sh", script)
    script.chmod(0o755)
    f = browser_password_file()
    if not f.exists() or not f.read_text():
        set_browser_password("-".join(secrets.token_hex(3) for _ in range(3)))


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


def ago(ts):
    if not ts:
        return "never"
    minutes = int((time.time() - int(ts)) / 60)
    if minutes < 2:
        return "just now"
    if minutes < 90:
        return f"{minutes} min ago"
    return f"{round(minutes / 60)} hours ago" if minutes < 48 * 60 else f"{round(minutes / 1440)} days ago"


def stars(r):
    return "★" * (r // 2) + "½" * (r % 2) if r else ""


templates.env.filters |= {"ago": ago, "stars": stars, "day": lambda d: date.fromisoformat(d)}


# --- Password and sessions ----------------------------------------------------------------
def hash_password(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    return salt + "$" + hashlib.scrypt(pw.encode(), salt=salt.encode(), n=2**14, r=8, p=1).hex()


def sha(token):
    return hashlib.sha256(token.encode()).hexdigest()


def signed_in(request):
    token = request.cookies.get("projector")
    if not token:
        return False
    with db.connect() as con:
        return con.execute("SELECT 1 FROM sessions WHERE token_hash=? AND created_at>?",
                           (sha(token), int(time.time()) - SESSION_DAYS * 86400)).fetchone() is not None


def start_session(request, to):
    token = secrets.token_urlsafe(32)
    with db.connect() as con:
        con.execute("DELETE FROM sessions WHERE created_at<?", (int(time.time()) - SESSION_DAYS * 86400,))
        con.execute("INSERT INTO sessions VALUES(?,?)", (sha(token), int(time.time())))
    r = RedirectResponse(to, 303)
    r.set_cookie("projector", token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
                 secure=request.url.scheme == "https")
    return r


def uploader_key_ok(request):
    stored = db.get("uploader_hash")
    given = request.headers.get("authorization", "").removeprefix("Bearer ")
    return bool(stored and given) and hmac.compare_digest(sha(given), stored)


@app.middleware("http")
async def gate(request: Request, call_next):
    p = request.url.path
    if p.startswith("/api/uploader/") and not uploader_key_ok(request):
        return JSONResponse({"error": "That key does not match."}, 401)
    if not (p.startswith("/static/") or p in ("/healthz", "/login") or signed_in(request)
            or (p.startswith("/api/uploader/") and uploader_key_ok(request))):
        return RedirectResponse("/login", 303) if request.method == "GET" else Response("Signed out", 401)
    r = await call_next(request)
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"
    return r


def page(request, name, **ctx):
    s = db.all_settings()
    problems = [(label, s[f"err_{k}"]) for k, label in
                (("tautulli", "Tautulli"), ("plex", "Plex"), ("letterboxd", "Letterboxd feed"), ("pushback", "Writing to Plex"), ("uploader", "Letterboxd upload"))
                if s.get(f"err_{k}")]
    return templates.TemplateResponse(request, name, {
        "s": s, "problems": problems, "version": __version__, "counts": sync.counts(),
        "syncing": sync.lock.locked(), "this_year": str(date.today().year), "msg": request.query_params.get("msg"), **ctx})


def back(to, msg=""):
    return RedirectResponse(f"{to}?msg={quote(msg)}" if msg else to, 303)


@app.get("/healthz")
def healthz():
    with db.connect() as con:
        con.execute("SELECT 1")
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"first": not db.get("password"), "error": None})


@app.post("/login")
def login(request: Request, password: str = Form(...)):
    def fail(first, error):
        return templates.TemplateResponse(request, "login.html", {"first": first, "error": error}, status_code=400)
    stored = db.get("password")
    if not stored:
        if len(password) < 8:
            return fail(True, "Use at least 8 characters.")
        db.put(password=hash_password(password))
        return start_session(request, "/settings")
    failures[:] = [t for t in failures if t > time.time() - 300]
    if len(failures) >= 10:
        return fail(False, "Too many tries. Wait five minutes.")
    if not hmac.compare_digest(hash_password(password, stored.split("$")[0]), stored):
        failures.append(time.time())
        return fail(False, "That password is not right.")
    return start_session(request, "/")


@app.post("/password")
def change_password(request: Request, current: str = Form(...), password: str = Form(...)):
    stored = db.get("password")
    if not hmac.compare_digest(hash_password(current, stored.split("$")[0]), stored):
        return back("/settings", "Your current password is not right, so nothing changed.")
    if len(password) < 8:
        return back("/settings", "Use at least 8 characters.")
    db.put(password=hash_password(password))
    with db.connect() as con:
        con.execute("DELETE FROM sessions")  # signs out every other device
    return start_session(request, "/settings?msg=" + quote("Password changed. Other devices are signed out."))


@app.post("/browser-password")
def change_browser_password(password: str = Form(...)):
    if not re.fullmatch(r"[!-~]{8,64}", password):
        return back("/settings", "Use 8 to 64 letters, numbers or symbols, with no spaces.")
    set_browser_password(password)
    return back("/settings", "Browser password changed. It restarts to pick that up, so give it a minute.")


@app.post("/browser-password/show")
def show_browser_password():
    return JSONResponse({"password": browser_password_file().read_text()}, headers={"Cache-Control": "no-store"})


@app.post("/logout")
def logout(request: Request):
    with db.connect() as con:
        con.execute("DELETE FROM sessions WHERE token_hash=?", (sha(request.cookies.get("projector", "")),))
    return RedirectResponse("/login", 303)


# --- Queue --------------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def queue(request: Request):
    s = db.all_settings()
    if not sync.configured(s):
        return RedirectResponse("/settings", 303)
    tz, q = ZoneInfo(s["timezone"]), request.query_params
    pick = {"device": q.get("device", ""), "seen": q.get("seen", ""), "q": q.get("q", "").strip()}
    with db.connect() as con:
        def load(status, order):
            return sync.with_rewatch(con, con.execute(f"SELECT * FROM watches WHERE status=? ORDER BY watched_at {order}", (status,)))
        everything, approved = load("pending", "DESC"), load("approved", "ASC")
        batch = con.execute("SELECT MAX(batch_id) FROM watches WHERE status='approved'").fetchone()[0]
        stale = len(sync.unconfirmed(con))
        has_export = con.execute("SELECT 1 FROM entries WHERE origin='zip' LIMIT 1").fetchone()
    devices = Counter(w["player"] or "Unknown device" for w in everything).most_common()
    pending = [w for w in everything
               if (not pick["device"] or (w["player"] or "Unknown device") == pick["device"])
               and (not pick["seen"] or w["logged"] == (pick["seen"] == "logged"))
               and norm(pick["q"]) in norm(w["title"])]
    pages = max(1, -(-len(pending) // PAGE))
    n = min(pages, max(1, int(q["page"]) if q.get("page", "").isdigit() else 1))
    shown = pending[(n - 1) * PAGE:n * PAGE]
    for w in shown:
        w["time"] = datetime.fromtimestamp(w["watched_at"], tz).strftime("%-I:%M %p")
    return page(request, "queue.html", pending=shown, matching=pending, all_ids=",".join(str(w["id"]) for w in everything),
                total=len(everything), devices=devices, pick=pick,
                filtered=any(pick.values()), page_n=n, pages=pages, query=urlencode(pick), approved=approved[:PAGE], batch=batch,
                stale=stale, has_export=has_export, logged=sum(w["logged"] for w in everything), auto=sync.uploading(s),
                by_hand=sum(not (w["tmdb_id"] or w["imdb_id"]) for w in approved), can_undo=q.get("undo") and s.get("last_bulk"))


def same_list(request):
    """Back to the queue with the filter and page you were on."""
    u = urlsplit(request.headers.get("referer", ""))
    return RedirectResponse("/?" + u.query if u.path == "/" and u.query else "/", 303)


@app.post("/watch/{wid}")
def decide(request: Request, wid: int, action: str = Form(...), rating10: str = Form(""), rewatch: str = Form(""),
           rewatch_was: str = Form("")):
    if action not in ("include", "exclude", "save", "undo"):
        return Response("Unknown action", 400)
    with db.connect() as con:
        if action == "undo":
            con.execute("UPDATE watches SET status='pending', excluded=0, batch_id=NULL, sent_at=NULL WHERE id=?", (wid,))
        else:
            rating = int(rating10) if rating10.isdigit() and 1 <= int(rating10) <= 10 else None
            con.execute("UPDATE watches SET rating10=? WHERE id=?", (rating, wid))
            if bool(rewatch) != bool(rewatch_was):  # only a box you changed is fixed; the rest is worked out at upload
                con.execute("UPDATE watches SET rewatch=? WHERE id=?", (int(bool(rewatch)), wid))
            if action != "save":
                con.execute("UPDATE watches SET excluded=? WHERE id=? AND status='pending'", (int(action == "exclude"), wid))
    if request.headers.get("x-projector"):
        return JSONResponse(sync.counts())
    return same_list(request)


def listed(con, ids):
    """Pending films among the ids a page showed. One that arrived since then waits for its own look."""
    wanted = {int(i) for i in ids.split(",") if i.isdigit()}
    return [r for r in con.execute("SELECT * FROM watches WHERE status='pending'").fetchall() if r["id"] in wanted]


@app.post("/bulk")
def bulk(request: Request, action: str = Form(...), ids: str = Form("")):
    if action not in ("include", "exclude"):
        return Response("Unknown action", 400)
    with db.connect() as con:
        con.executemany("UPDATE watches SET excluded=? WHERE id=?",
                        [(int(action == "exclude"), r["id"]) for r in listed(con, ids)])
    return same_list(request)


@app.post("/process")
def process(ids: str = Form("")):
    """Everything goes to Letterboxd except what you left out."""
    with db.connect() as con:
        rows = listed(con, ids)
        con.executemany("UPDATE watches SET status=?, approved_at=?, batch_id=NULL WHERE id=?",
                        [("skipped" if r["excluded"] else "approved", int(time.time()), r["id"]) for r in rows])
    out = sum(r["excluded"] for r in rows)
    db.put(last_bulk=",".join(str(r["id"]) for r in rows))
    return RedirectResponse("/?undo=1&msg=" + quote(f"{len(rows) - out} going to Letterboxd, {out} left out."), 303)


@app.post("/bulk/undo")
def bulk_undo():
    ids = [(int(i),) for i in db.get("last_bulk").split(",") if i]
    with db.connect() as con:
        # Anything already uploaded stays as it is.
        con.executemany("UPDATE watches SET status='pending', batch_id=NULL WHERE id=? AND status IN ('approved','skipped')", ids)
    db.put(last_bulk="")
    return back("/", "Undone.")


@app.post("/export.csv")
def export():
    batch, rows = sync.make_batch()
    if not rows:
        return back("/", "Nothing is approved yet.")
    return Response(render(rows), media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="letterboxd-{date.today()}-{batch}.csv"'})


@app.post("/imported")
def imported():
    with db.connect() as con:
        n = con.execute("UPDATE watches SET status='sent', sent_at=? WHERE status='approved' AND batch_id IS NOT NULL",
                        (int(time.time()),)).rowcount
    if n:
        db.put(last_reminder=int(time.time()))
    return back("/", f"Done. {n} sent to Letterboxd." if n else "Download the file first.")


@app.post("/requeue")
def requeue(there: str = Form("")):
    with db.connect() as con:
        ids = [(i,) for i in sync.unconfirmed(con)]
        if there:
            con.executemany("UPDATE watches SET status='synced' WHERE id=?", ids)
        else:
            con.executemany("UPDATE watches SET status='approved', batch_id=NULL, sent_at=NULL WHERE id=?", ids)
    return back("/", "" if there else "Going in again. Importing twice is safe.")


# --- Uploader extension -------------------------------------------------------------------
@app.get("/api/uploader/next")
def uploader_next(signed_in_as: str = ""):
    s = db.all_settings()
    db.put(seen_uploader=int(time.time()), browser_user=signed_in_as[:60])
    if s["auto_upload"] != "1" or not sync.configured(s):
        return {"count": 0}
    if signed_in_as and signed_in_as.lower() != s["letterboxd_user"]:
        db.put(err_uploader=f"The browser is signed in as {signed_in_as[:60]}, but Settings says {s['letterboxd_user']}.")
        return {"count": 0}
    if s.get("err_uploader", "").startswith("The browser is signed in as"):
        db.put(err_uploader="")
    batch, rows = sync.make_batch(automatic=True)
    return {"batch": batch, "count": len(rows), "csv": render(rows) if rows else ""}


@app.post("/api/uploader/result")
def uploader_result(result: dict):
    if not result.get("ok"):
        db.put(err_uploader=str(result.get("message") or "The upload did not finish.")[:300])
        return {"sent": 0}
    # Letterboxd said how many it saved. If that covers the batch, there is nothing left to confirm.
    batch = int(result.get("batch") or 0)
    complete = int(result.get("saved") or 0) >= int(result.get("count") or 1)
    with db.connect() as con:
        n = con.execute("UPDATE watches SET status=?, sent_at=? WHERE status='approved' AND batch_id=?",
                        ("synced" if complete else "sent", int(time.time()), batch)).rowcount
    db.put(err_uploader="", alerted_uploader="")
    return {"sent": n}


@app.post("/sync")
def sync_now():
    return back("/", "Synced." if sync.run() else "A sync is already running.")


@app.get("/poster/{wid}")
def poster(wid: int):
    with db.connect() as con:
        w = con.execute("SELECT thumb FROM watches WHERE id=?", (wid,)).fetchone()
    plex = sync.plex_client(db.all_settings())
    if not w or not w["thumb"] or not plex:
        return Response(status_code=404)
    try:
        body, kind = plex.poster(w["thumb"])
    except ServiceError:
        return Response(status_code=404)
    if not kind.startswith("image/"):
        return Response(status_code=404)
    return Response(body, media_type=kind, headers={"Cache-Control": "private, max-age=604800"})


# --- Activity -----------------------------------------------------------------------------
@app.get("/activity", response_class=HTMLResponse)
def activity(request: Request):
    with db.connect() as con:
        pushes = con.execute("SELECT * FROM pushes ORDER BY (status='error') DESC, updated_at DESC LIMIT 100").fetchall()
        history = con.execute("SELECT * FROM watches WHERE status IN ('sent','synced','skipped') ORDER BY watched_at DESC LIMIT 100").fetchall()
        older = con.execute("SELECT COUNT(*) FROM entries WHERE baseline=1 AND (rating10 IS NOT NULL OR review IS NOT NULL)").fetchone()[0]
        reviews = con.execute("SELECT COUNT(*) FROM entries WHERE baseline=1 AND review IS NOT NULL").fetchone()[0]
    return page(request, "activity.html", pushes=pushes, history=history, older=older, older_reviews=reviews)


@app.post("/backfill")
def backfill():
    with db.connect() as con:
        con.execute("UPDATE entries SET baseline=0")
    threading.Thread(target=sync.run, daemon=True).start()
    return back("/activity", "Writing older ratings and reviews to Plex. Refresh in a minute.")


@app.post("/retry")
def retry():
    with db.connect() as con:
        con.execute("UPDATE pushes SET attempts=0 WHERE status='error'")
    sync.run()
    return back("/activity")


# --- Settings -----------------------------------------------------------------------------
@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    s = db.all_settings()
    users, user_error = [], None
    if s["tautulli_url"] and s["tautulli_key"]:
        try:
            users = Tautulli(s["tautulli_url"], s["tautulli_key"]).users()
        except ServiceError as e:
            user_error = str(e)
    with db.connect() as con:
        players = [r[0] for r in con.execute("SELECT DISTINCT player FROM watches WHERE player<>'' ORDER BY player")]
    return page(request, "settings.html", browser_url=f"https://{request.url.hostname}:{BROWSER_PORT}", players=players, my_players=s["my_players"].split("\n"), users=users, user_error=user_error, ready=sync.configured(s),
                default_start=(date.today() - timedelta(days=30)).isoformat(), zones=sorted(available_timezones()))


@app.post("/settings")
async def save_settings(request: Request):
    form, old = await request.form(), db.all_settings()
    new = {k: str(form[k]).strip() for k in db.DEFAULTS if k in form and not (k in db.SECRETS and not form[k])}
    for k in ("push_ratings", "push_reviews", "push_watched", "auto_upload"):
        new[k] = "1" if k in form else "0"
    new["my_players"] = "\n".join(str(p) for p in form.getlist("my_players"))
    for k in ("tautulli_url", "plex_url", "notify_url", "public_url"):
        if new.get(k) and not re.match(r"https?://[^\s/]+", new[k]):
            return back("/settings", "Addresses need to start with http:// or https://")
    new["letterboxd_user"] = re.sub(r"^(https?://)?(www\.)?letterboxd\.com/|^@|/.*$", "", new.get("letterboxd_user", "")).lower()
    if new.get("timezone") not in available_timezones():
        return back("/settings", "That time zone is not one I know. Try something like America/New_York.")
    try:
        new["start_date"] = date.fromisoformat(new.get("start_date", "")).isoformat()
        new["threshold"] = str(min(100, max(1, int(new["threshold"]))))
        new["remind_days"] = str(min(90, max(1, int(new["remind_days"]))))
    except (ValueError, KeyError):
        return back("/settings", "Check the start date and the numbers.")
    if new["letterboxd_user"] != old["letterboxd_user"]:
        with db.connect() as con:
            con.execute("DELETE FROM entries")
        new["feed_seeded"] = ""
    db.put(**new)
    s = db.all_settings()
    if not sync.configured(s):
        missing = "Now pick whose plays to track." if s["tautulli_url"] and s["tautulli_key"] and not s["tautulli_user"] else "Saved."
        return back("/settings", missing)
    threading.Thread(target=sync.run, daemon=True).start()
    return back("/settings", "Saved. Syncing now.")


@app.post("/plex/connect")
def plex_connect():
    try:
        pin, url = clients.plex_pin()
    except ServiceError as e:
        return JSONResponse({"error": str(e)}, 502)
    db.put(plex_pin=pin)
    return {"url": url}


@app.post("/plex/check")
def plex_check():
    pin = db.get("plex_pin")
    try:
        token = clients.plex_pin_token(pin) if pin else None
    except ServiceError as e:
        return JSONResponse({"error": str(e)}, 502)
    if token:
        db.put(plex_token=token, plex_pin="")
    return {"connected": bool(token)}


@app.post("/letterboxd-export")
async def letterboxd_export(file: UploadFile):
    data = await file.read(100_000_001)
    if len(data) > 100_000_000:
        return back("/settings", "That file is too large to be a Letterboxd export.")
    try:
        entries = read_export(data)
    except (ValueError, KeyError) as e:
        return back("/settings", str(e))
    sync.store_entries(entries, "zip", baseline=True)
    sync.confirm_watches()
    return back("/settings", f"Read {len(entries)} films and diary entries.")


@app.post("/test-notification")
def test_notification():
    s = db.all_settings()
    try:
        clients.notify(s, "Projector is connected", "Check-in reminders will arrive here.")
    except ServiceError as e:
        return back("/settings", str(e))
    return back("/settings", "Sent. Check your phone.")
