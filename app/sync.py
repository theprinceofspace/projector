"""The sync itself. Safe to run at any time and as often as you like."""
import hashlib
import logging
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from . import clients, db
from .clients import Plex, ServiceError, Tautulli, plex_id
from .letterboxd_files import MAX_ROWS
from .text import Films, norm, same_film

log = logging.getLogger("projector")
lock = threading.Lock()
INTERVAL = 6 * 3600
MAX_ATTEMPTS = 5
UPLOAD_ROWS = 50  # per automatic upload, so a big backlog goes in gently
GRACE = 600  # seconds an approval can still be undone before it uploads
MINE = ("approved", "sent", "synced")


def plex_client(s):
    return Plex(s["plex_url"], s["plex_token"]) if s["plex_url"] and s["plex_token"] else None


def configured(s):
    return bool(s["tautulli_url"] and s["tautulli_key"] and s["tautulli_user"] and s["letterboxd_user"])


def uploading(s):
    """The browser container has checked in at least once and uploads are on."""
    return s["auto_upload"] == "1" and bool(s.get("seen_uploader"))


class Library:
    """Your Plex films, looked up by whatever id we happen to have."""
    def __init__(self, items):
        self.by_key, self.by_tmdb, self.by_guid, self.by_title = {}, {}, {}, {}
        for m in items:
            self.by_key[m["rating_key"]] = m
            if m["tmdb_id"]:
                self.by_tmdb.setdefault(m["tmdb_id"], m)
            if m["guid"]:
                self.by_guid.setdefault(m["guid"], m)
            self.by_title.setdefault(norm(m["title"]), []).append(m)

    def find(self, film):
        if film["tmdb_id"] and film["tmdb_id"] in self.by_tmdb:
            return self.by_tmdb[film["tmdb_id"]]
        return next((m for m in self.by_title.get(norm(film["title"]), []) if same_film(m, film)), None)


# --- Steps --------------------------------------------------------------------------------
def pull_watches(s, library, plex):
    tz = ZoneInfo(s["timezone"])
    start = datetime.fromisoformat(s["start_date"]).replace(tzinfo=tz)
    since, threshold = start.timestamp(), int(s["threshold"])
    tautulli = Tautulli(s["tautulli_url"], s["tautulli_key"])
    with db.connect() as con:
        known = {r["source_key"]: dict(r) for r in con.execute("SELECT * FROM watches")}
    rows, looked_up = [], {}
    for r in tautulli.movies(s["tautulli_user"], since):
        ref, stopped = r.get("reference_id") or r.get("row_id"), r.get("stopped")
        # No id or a live state means it is still playing.
        if not ref or r.get("state") or not stopped or stopped < since:
            continue
        percent = r.get("percent_complete")
        percent = percent if percent is not None else (r.get("watched_status") or 0) * 100
        if percent < threshold:
            continue
        key = f"tautulli:{ref}"
        w = {"source_key": key, "watched_at": int(stopped), "percent": int(percent),
             "watched_date": datetime.fromtimestamp(int(stopped), tz).date().isoformat()}
        if key not in known:
            guid, rk = r.get("guid"), str(r.get("rating_key") or "")
            m = library.by_guid.get(guid) or library.by_key.get(rk) if library else None
            # A rating key can be reused after a library rebuild, so the title has to agree too.
            if m and m["guid"] != guid and norm(m["title"]) != norm(r.get("title")):
                m = None
            ids = {"tmdb": m["tmdb_id"], "imdb": m["imdb_id"]} if m else {}
            if not ids.get("tmdb"):
                if guid not in looked_up:
                    found = tautulli.ids(rk)
                    looked_up[guid] = found if found.get("tmdb") or not plex else plex.online_ids(guid) or found
                ids = looked_up[guid] or ids
            year = str(r.get("year") or "")
            w |= {"title": r.get("title") or r.get("full_title") or "Untitled", "year": int(year) if year.isdigit() else None,
                  "tmdb_id": ids.get("tmdb"), "imdb_id": ids.get("imdb"), "plex_guid": guid,
                  "rating_key": m["rating_key"] if m else None, "thumb": m["thumb"] if m else r.get("thumb"),
                  "rating10": m["rating10"] if m else None,
                  "player": " on ".join(filter(None, [r.get("player"), r.get("platform")]))}
        rows.append(w)
    new = 0
    with db.connect() as con:
        for w in rows:
            if w["source_key"] in known:
                # Finishing the credits the next day moves the date, until you have decided.
                con.execute("UPDATE watches SET watched_at=?, watched_date=?, percent=? WHERE source_key=? AND status='pending'",
                            (w["watched_at"], w["watched_date"], w["percent"], w["source_key"]))
            else:
                cols = ",".join(w)
                new += con.execute(f"INSERT OR IGNORE INTO watches({cols}) VALUES({','.join('?' * len(w))})",
                                   list(w.values())).rowcount
    return new


def store_entries(entries, origin, baseline):
    """Save what Letterboxd reported. A baseline entry you later edit becomes pushable."""
    with db.connect() as con:
        have = {r["entry_key"]: dict(r) for r in con.execute("SELECT * FROM entries")}
        other = Films(e for e in have.values() if e["origin"] != origin)
        for e in entries:
            old = have.get(e["entry_key"])
            if origin == "zip":
                if any(x["watched_date"] == e["watched_date"] for x in other.like(e)):
                    continue  # the feed has the same entry with better ids
            else:
                twin = next((x for x in other.like(e) if x["watched_date"] == e["watched_date"]
                             and x["entry_key"] in have), None)
                if twin:
                    con.execute("DELETE FROM entries WHERE entry_key=?", (twin["entry_key"],))
                    have.pop(twin["entry_key"])
                    old = old or twin
            flag = int(baseline)
            if old:
                changed = old["rating10"] != e["rating10"] or norm(old["review"]) != norm(e["review"])
                flag = 0 if changed and origin == "rss" else old["baseline"]
            row = e | {"origin": origin, "baseline": flag}
            con.execute(f"INSERT OR REPLACE INTO entries({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


def confirm_watches():
    """Anything already in your diary leaves the queue, whoever put it there."""
    with db.connect() as con:
        entries = Films(con.execute("SELECT * FROM entries WHERE watched_date IS NOT NULL"))
        done = [w["id"] for w in con.execute("SELECT * FROM watches WHERE status IN ('pending','approved','sent')").fetchall()
                if any(abs((date.fromisoformat(w["watched_date"]) - date.fromisoformat(e["watched_date"])).days) <= 1
                       for e in entries.like(w))]
        con.executemany("UPDATE watches SET status='synced' WHERE id=?", [(i,) for i in done])
    return len(done)


def approve_my_players(s):
    """Plays on devices only you use skip the queue."""
    mine = [p for p in s["my_players"].split("\n") if p]
    with db.connect() as con:
        con.execute(f"UPDATE watches SET status='approved', approved_at=? WHERE status='pending' AND player IN ({','.join('?' * len(mine))})",
                    [int(time.time()), *mine])


def push_back(s, library, plex):
    """Letterboxd -> Plex. Each value is written once, so a rating you later change in Plex is left alone."""
    with db.connect() as con:
        entries = [dict(r) for r in con.execute(
            "SELECT * FROM entries ORDER BY COALESCE(watched_date,''), published, entry_key")]
        watches = Films(con.execute("SELECT * FROM watches WHERE plex_guid IS NOT NULL"))
        done = {(r["film_key"], r["kind"]): dict(r) for r in con.execute("SELECT * FROM pushes")}
    films = {}
    for e in entries:  # oldest first, so the latest value wins
        m = library.find(e)
        guid = m["guid"] if m else next((w["plex_guid"] for w in watches.like(e)), None)
        if not (m or guid):
            continue
        f = films.setdefault(guid or m["rating_key"], {"item": m, "guid": guid, "title": e["title"]})
        if e["rating10"]:
            f["rating"] = e
        if e["review"]:
            f["review"] = e
        if e["watched_date"]:
            f["watched"] = e

    def attempt(key, film, kind, value, label, action):
        digest = hashlib.sha256(value.encode()).hexdigest()
        prev = done.get((key, kind))
        same = prev and prev["value_hash"] == digest
        if same and (prev["status"] != "error" or prev["attempts"] >= MAX_ATTEMPTS):
            return
        remote_id, detail, status = prev and prev["remote_id"], None, "ok"
        try:
            result = action(remote_id)
            if isinstance(result, tuple):
                status, detail = result
            elif result:
                remote_id = result
        except ServiceError as e:
            status, detail = "error", str(e)
        with db.connect() as con:
            con.execute("INSERT OR REPLACE INTO pushes VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (key, kind, film["title"], digest, label, status, detail, remote_id,
                         (prev["attempts"] if same else 0) + 1, int(time.time())))

    for key, f in films.items():
        m = f["item"]
        e = f.get("rating")
        if s["push_ratings"] == "1" and m and e and not e["baseline"]:
            attempt(key, f, "rating", str(e["rating10"]), str(e["rating10"]),
                    lambda _, m=m, e=e: None if m["rating10"] == e["rating10"] else plex.rate(m["rating_key"], e["rating10"]))
        e = f.get("watched")
        if s["push_watched"] == "1" and m and e and not e["baseline"]:
            attempt(key, f, "watched", "1", None, lambda _, m=m: None if m["views"] else plex.mark_watched(m["rating_key"]))
        e, pid = f.get("review"), plex_id(f["guid"])
        if s["push_reviews"] == "1" and pid and e and not e["baseline"]:
            def send(review_id, e=e, pid=pid):
                existing = plex.own_review(pid)
                if existing and existing["id"] != review_id:
                    if norm(existing["message"]) == norm(e["review"]):
                        return existing["id"]
                    return "kept", "You already have a different review on Plex, so it was left alone"
                time.sleep(1)  # be polite: a backfill can be long
                return plex.save_review(pid, e["review"], e["rating10"], e["spoilers"], existing and existing["id"])
            attempt(key, f, "review", f"{norm(e['review'])}|{e['spoilers']}", e["review"][:140], send)


# --- Orchestration ------------------------------------------------------------------------
def step(name, fn):
    """Run one step; record its health; never let it take the others down."""
    now = int(time.time())
    try:
        result = fn()
        db.put(**{f"ok_{name}": now, f"err_{name}": "", f"alerted_{name}": ""})
        return result
    except ServiceError as e:
        message = str(e)
    except Exception as e:
        log.exception("%s step failed", name)
        message = f"Unexpected problem ({type(e).__name__}). Details are in the container log."
    log.warning("%s: %s", name, message)
    db.put(**{f"err_{name}": message})
    if not db.get(f"ok_{name}"):
        db.put(**{f"ok_{name}": now})  # start the clock for the outage alert
    return None


def run():
    """Returns False if a sync is already running."""
    if not lock.acquire(blocking=False):
        return False
    try:
        s = db.all_settings()
        if not configured(s):
            return True
        plex = plex_client(s)
        library = step("plex", lambda: Library(plex.movies())) if plex else None
        step("tautulli", lambda: pull_watches(s, library, plex))

        def feed():
            entries = clients.letterboxd_feed(s["letterboxd_user"])
            store_entries(entries, "rss", baseline=not db.get("feed_seeded"))
            db.put(feed_seeded=1)
        step("letterboxd", feed)
        confirm_watches()
        approve_my_players(s)
        if library:
            step("pushback", lambda: push_back(s, library, plex))
        db.put(last_run=int(time.time()))
        return True
    finally:
        lock.release()


def counts():
    with db.connect() as con:
        c = {r[0]: r[1] for r in con.execute("SELECT status, COUNT(*) FROM watches GROUP BY status")}
        c["excluded"] = con.execute("SELECT COUNT(*) FROM watches WHERE status='pending' AND excluded=1").fetchone()[0]
    return {k: c.get(k, 0) for k in ("pending", "approved", "sent", "synced", "skipped", "excluded")}


def remind(now=None):
    """One nudge per check-in period, plus one alert if something has been broken for three days."""
    s = db.all_settings()
    if not clients.can_notify(s) or not configured(s):
        return
    now = now or time.time()
    if not s.get("last_reminder"):  # you were just here, setting it up
        db.put(last_reminder=int(now))
        return
    if not 9 <= datetime.fromtimestamp(now, ZoneInfo(s["timezone"])).hour < 21:
        return
    for name, label in (("tautulli", "Tautulli"), ("plex", "Plex"), ("letterboxd", "Letterboxd feed")):
        if s.get(f"err_{name}") and not s.get(f"alerted_{name}") and now - int(s.get(f"ok_{name}") or now) > 3 * 86400:
            clients.notify(s, "Projector needs a look", f"{label}: {s[f'err_{name}']}")
            db.put(**{f"alerted_{name}": 1})
    c = counts()
    if uploading(s) and c["approved"] and not s.get("alerted_uploader"):
        if s.get("err_uploader"):
            problem = s["err_uploader"]
        elif now - int(s["seen_uploader"]) > 3 * 86400:
            problem = "The browser container has not checked in for three days. Restart it."
        else:
            problem = None
        if problem:
            clients.notify(s, "Films are waiting to upload", problem)
            db.put(alerted_uploader=1)
    if now - int(s.get("last_reminder") or 0) < int(s["remind_days"]) * 86400:
        return
    parts = [f"{c['pending']} to review"] * bool(c["pending"])
    if c["approved"] and not uploading(s):
        parts.append(f"{c['approved']} ready to import")
    if parts:
        clients.notify(s, "Movie check-in", ", ".join(parts))
        db.put(last_reminder=int(now))


def scheduler(stop):
    while not stop.wait(60):
        try:
            if time.time() - int(db.get("last_run") or 0) > INTERVAL:
                run()
            remind()
        except ServiceError as e:
            log.warning("notification: %s", e)
        except Exception:
            log.exception("scheduler")


# --- Queue queries ------------------------------------------------------------------------
def with_rewatch(con, rows):
    """Add is_rewatch. Only viewings that are yours count, so P2 seeing it first does not."""
    mine = Films(con.execute(f"SELECT * FROM watches WHERE status IN {MINE}"))
    entries = Films(con.execute("SELECT * FROM entries"))
    out = []
    for w in map(dict, rows):
        logged = entries.like(w)
        w["logged"] = bool(logged)
        if w["rewatch"] is not None:
            w["is_rewatch"] = bool(w["rewatch"])
        else:
            cutoff = (date.fromisoformat(w["watched_date"]) - timedelta(days=1)).isoformat()
            dated = [e["watched_date"] for e in logged if e["watched_date"]]
            w["is_rewatch"] = (any(d < cutoff for d in dated)
                               or (not dated and bool(logged))  # marked watched, no date
                               or any(m["watched_date"] < w["watched_date"] for m in mine.like(w)))
        out.append(w)
    return out


def unconfirmed(con):
    """Imported films that should be in the feed by now but are not. The feed only lists recent
    entries, so anything watched before its oldest one can't be checked and isn't reported."""
    oldest = con.execute("SELECT MIN(watched_date) FROM entries WHERE origin='rss'").fetchone()[0]
    return [r["id"] for r in con.execute("SELECT id FROM watches WHERE status='sent' AND sent_at<? AND watched_date>=?",
                                         (int(time.time()) - 2 * 86400, oldest or "9999"))]


def make_batch(automatic=False):
    """Freeze the approved rows into a batch, one row per film and day as Letterboxd merges those anyway.
    Automatic uploads skip films without an id: nobody is there to catch a wrong match."""
    extra = "AND COALESCE(tmdb_id, imdb_id) IS NOT NULL AND COALESCE(approved_at, 0) < ?" if automatic else "AND 1 < ?"
    with db.connect() as con:
        rows = con.execute("SELECT * FROM watches WHERE status='approved' " + extra + " ORDER BY watched_at LIMIT ?",
                           (int(time.time()) - GRACE, UPLOAD_ROWS if automatic else MAX_ROWS)).fetchall()
        if not rows:
            return None, []
        batch = con.execute("INSERT INTO batches(created_at) VALUES(?)", (int(time.time()),)).lastrowid
        con.executemany("UPDATE watches SET batch_id=? WHERE id=?", [(batch, r["id"]) for r in rows])
        unique, seen = [], Films()
        for w in with_rewatch(con, rows):
            if not any(u["watched_date"] == w["watched_date"] for u in seen.like(w)):
                unique.append(w)
                seen.add(w)
    return batch, unique
