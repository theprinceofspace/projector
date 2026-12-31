import csv
import io
import json
import time
import zipfile

import httpx
import pytest
from fastapi.testclient import TestClient

from app import clients, db, main, sync
from app.letterboxd_files import read_export, render
from tests.fakes import NOW, World, d, film, item, play


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setenv("PROJECTOR_SCHEDULER", "0")
    monkeypatch.setattr(sync.time, "sleep", lambda _: None)
    w = World()
    monkeypatch.setattr(httpx, "request", w.request)
    main.failures.clear()
    db.init()
    db.put(tautulli_url="http://tautulli:8181", tautulli_key="SECRET", tautulli_user="1", plex_url="http://plex:32400",
           plex_token="T", letterboxd_user="jeff", timezone="America/New_York", start_date=d(60))
    return w


@pytest.fixture
def web(world):
    with TestClient(main.app) as c:
        c.post("/login", data={"password": "correct horse"})
        yield c


def rows(status=None):
    with db.connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM watches WHERE ? IS NULL OR status=? ORDER BY id", (status, status))]


def all_ids():
    return ",".join(str(r["id"]) for r in rows("pending"))


def pushes():
    with db.connect() as con:
        return {(r["title"], r["kind"]): dict(r) for r in con.execute("SELECT * FROM pushes")}


def test_only_finished_plays_enter_once(world):
    world.plays = [play(1, "Heat", 1995, 10, 3), play(2, "Half Seen", 2020, 11, 3, percent=40),
                   play(3, "Playing Now", 2020, 12, 0, state="playing"), play(4, "Too Old", 2020, 13, 90)]
    world.films = [film(10, 1, "Heat", 1995, 949, rating=9)]
    sync.run(); sync.run()
    assert [(r["title"], r["tmdb_id"], r["rating10"]) for r in rows()] == [("Heat", "949", 9)]


def test_deleted_film_gets_ids_from_plex_online(world):
    world.plays = [play(1, "Gone", 2001, 10, 3)]
    sync.run()
    assert rows()[0]["tmdb_id"] == "777"


def test_reused_rating_key_does_not_mislabel(world):
    world.plays = [play(1, "Gone", 2001, 10, 3)]
    world.films = [film(10, 99, "Different Film", 2015, 5)]
    sync.run()
    assert rows()[0]["tmdb_id"] == "777" and rows()[0]["rating_key"] is None


def test_already_logged_leaves_queue(world):
    world.plays = [play(1, "Heat", 1995, 10, 3)]
    world.films = [film(10, 1, "Heat", 1995, 949)]
    world.feed = [item(5, "Heat", 1995, 949, d(3), 4.5)]
    sync.run()
    assert rows()[0]["status"] == "synced"


def test_full_check_in(world, web):
    world.plays = [play(1, "Heat", 1995, 10, 9), play(2, "P2's Film", 2019, 11, 5), play(3, 'Say "Hi", Bob', 2020, 12, 4)]
    world.films = [film(10, 1, "Heat", 1995, 949), film(11, 2, "P2's Film", 2019, 50), film(12, 3, 'Say "Hi", Bob', 2020, 51)]
    sync.run()
    def now():
        return {r['title'][:4]: r['status'] for r in rows()}
    heat, p2, bob = sorted(rows(), key=lambda r: r["watched_at"])
    assert "P2&#39;s Film" in web.get("/").text
    web.post(f"/watch/{heat['id']}", data={"action": "save", "rating10": "9"})
    web.post(f"/watch/{p2['id']}", data={"action": "exclude"})
    assert now() == {"Heat": "pending", "P2's": "pending", "Say ": "pending"}  # nothing happens until you send it
    assert "2 going to Letterboxd, 1 left out" in web.post("/process", data={"ids": all_ids()}).text
    assert now() == {"Heat": "approved", "P2's": "skipped", "Say ": "approved"}
    body = web.post("/export.csv").text
    assert "P2" not in body and '"Say \\"Hi\\", Bob"' in body and body.splitlines()[1].endswith("false,9")
    # Approved after the download: must not be marked as imported.
    web.post(f"/watch/{p2['id']}", data={"action": "undo"})
    web.post("/process", data={"ids": all_ids()})
    web.post("/imported")
    assert now() == {"Heat": "sent", "P2's": "approved", "Say ": "sent"}
    world.feed = [item(5, "Heat", 1995, 949, heat["watched_date"], 4.5)]
    sync.run()
    assert now() == {"Heat": "synced", "P2's": "approved", "Say ": "sent"}
    assert world.films[0]["userRating"] == 9.0  # the rating picked in the queue came back to Plex


def test_skipped_plays_do_not_make_a_rewatch(world):
    world.plays = [play(1, "Heat", 1995, 10, 20), play(2, "Heat", 1995, 10, 5)]
    world.films = [film(10, 1, "Heat", 1995, 949)]
    sync.run()
    late, early = sorted(rows(), key=lambda r: -r["watched_at"])

    def flag(status):
        with db.connect() as con:
            con.execute("UPDATE watches SET status=? WHERE id=?", (status, early["id"]))
            return sync.with_rewatch(con, con.execute("SELECT * FROM watches WHERE id=?", (late["id"],)))[0]["is_rewatch"]
    assert flag("skipped") is False and flag("approved") is True


def test_existing_entries_wait_for_backfill_and_new_ones_do_not(world, web):
    world.films = [film(10, 1, "Heat", 1995, 949), film(11, 2, "Alien", 1979, 348)]
    world.feed = [item(5, "Heat", 1995, 949, d(100), 4.5, "<p>Old take &amp; all.</p>")]
    sync.run()
    assert pushes() == {} and not world.reviews
    world.feed.append(item(6, "Alien", 1979, 348, d(1), 5.0, "<p>Perfect.</p><p>Still.</p>", spoilers=True))
    sync.run()
    assert world.films[1]["userRating"] == 10.0 and "userRating" not in world.films[0]
    assert [r["message"] for r in world.reviews.values()] == ["Perfect.\n\nStill."]
    assert world.sent("community")[-1][3]["variables"]["input"]["hasSpoilers"] is True
    with db.connect() as con:
        con.execute("UPDATE entries SET baseline=0")
    sync.run()
    assert world.films[0]["userRating"] == 9.0 and len(world.reviews) == 2


def test_plex_changes_are_not_stomped_and_edits_flow(world):
    world.films = [film(10, 1, "Heat", 1995, 949)]
    sync.run()
    world.feed = [item(5, "Heat", 1995, 949, d(1), 4.0, "<p>First.</p>")]
    sync.run()
    world.films[0]["userRating"] = 3.0
    n = len(world.sent("community"))
    sync.run()
    assert world.films[0]["userRating"] == 3.0 and len(world.sent("community")) == n
    world.feed = [item(5, "Heat", 1995, 949, d(1), 4.5, "<p>Second.</p>")]
    sync.run()
    assert world.films[0]["userRating"] == 9.0
    assert world.sent("community")[-1][3]["operationName"] == "updateReview"


def test_a_review_written_in_plex_is_kept(world):
    world.films = [film(10, 1, "Heat", 1995, 949)]
    world.reviews[f"{1:024x}"] = {"id": "mine", "message": "Written in Plex"}
    sync.run()
    world.feed = [item(5, "Heat", 1995, 949, d(1), 4.0, "<p>From Letterboxd.</p>")]
    sync.run()
    assert world.reviews[f"{1:024x}"]["message"] == "Written in Plex"
    assert pushes()[("Heat", "review")]["status"] == "kept"


def test_one_service_down_does_not_stop_the_rest_or_leak(world, web):
    world.films = [film(10, 1, "Heat", 1995, 949)]
    world.plays = [play(1, "Heat", 1995, 10, 3)]
    world.down = {"letterboxd.com", "community"}
    sync.run()
    assert len(rows()) == 1 and "Could not reach Letterboxd" in web.get("/").text
    world.down = {"tautulli"}
    world.feed = [item(5, "Heat", 1995, 949, d(3), 4.0)]
    sync.run()
    text = web.get("/").text + web.get("/settings").text
    assert "Could not reach Tautulli" in text and "SECRET" not in text


def test_failed_review_retries_then_gives_up(world):
    world.films = [film(10, 1, "Heat", 1995, 949)]
    sync.run()
    world.feed = [item(5, "Heat", 1995, 949, d(1), 4.0, "<p>Review.</p>")]
    world.down = {"community"}
    for _ in range(8):
        sync.run()
    p = pushes()[("Heat", "review")]
    assert p["status"] == "error" and p["attempts"] == sync.MAX_ATTEMPTS and world.films[0]["userRating"] == 8.0


def test_letterboxd_export(world):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("watched.csv", "Date,Name,Year,Letterboxd URI\n2020-01-01,Heat,1995,u\n2020-01-01,Alien,1979,u\n")
        z.writestr("diary.csv", "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n2020-01-01,Heat,1995,u,4.5,,,2020-01-01\n")
    entries = read_export(buf.getvalue())
    assert {(e["title"], e["watched_date"], e["rating10"]) for e in entries} == {
        ("Heat", None, None), ("Alien", None, None), ("Heat", "2020-01-01", 9)}
    sync.store_entries(entries, "zip", True)
    world.plays = [play(1, "Alien", 1979, 10, 3), play(2, "Heat", 1995, 11, 3), play(3, "New", 2025, 12, 3)]
    sync.run()
    with db.connect() as con:
        got = {r["title"]: r["is_rewatch"] for r in sync.with_rewatch(con, con.execute("SELECT * FROM watches"))}
    assert got == {"Alien": True, "Heat": True, "New": False}
    with pytest.raises(ValueError):
        read_export(b"nope")


def test_csv_round_trips():
    out = render([{"tmdb_id": "1", "imdb_id": None, "title": 'A "B", C', "year": 2000, "watched_date": "2026-01-02",
                   "is_rewatch": True, "rating10": None}])
    got = next(csv.DictReader(io.StringIO(out), escapechar="\\", doublequote=False))
    assert got["Title"] == 'A "B", C' and got["Rewatch"] == "true" and got["Rating10"] == ""


def test_reminders(world, monkeypatch):
    sent = []
    monkeypatch.setattr(clients, "notify", lambda s, *a: sent.append(a))
    db.put(notify_url="https://ntfy.sh/x", timezone="UTC")
    noon = NOW - NOW % 86400 + 12 * 3600
    sync.remind(noon - 14 * 86400)  # first run only starts the clock
    sync.remind(noon)
    assert not sent  # nothing waiting, no noise
    world.plays = [play(1, "Heat", 1995, 10, 3)]
    sync.run()
    sync.remind(noon); sync.remind(noon + 86400)
    assert len(sent) == 1 and "1 to review" in sent[0][1]
    sync.remind(noon + 14 * 86400)
    assert len(sent) == 2
    world.down = {"tautulli"}
    sync.run()
    db.put(ok_tautulli=int(noon - 4 * 86400))
    sync.remind(noon + 1); sync.remind(noon + 2)
    assert len(sent) == 3 and "needs a look" in sent[2][0]


def test_auth(world):
    with TestClient(main.app, follow_redirects=False) as c:
        assert c.get("/").headers["location"] == "/login"
        assert c.post("/sync").status_code == 401
        assert c.post("/login", data={"password": "short"}).status_code == 400
        assert c.post("/login", data={"password": "correct horse"}).status_code == 303
        c.cookies.clear()
        assert c.post("/login", data={"password": "wrong password"}).status_code == 400
        for _ in range(10):
            c.post("/login", data={"password": "wrong password"})
        assert "Too many" in c.post("/login", data={"password": "correct horse"}).text


def test_settings_keep_secrets_and_clean_username(world, web):
    form = {k: v for k, v in db.all_settings().items() if k in db.DEFAULTS and k not in db.SECRETS}
    web.post("/settings", data=form | {"letterboxd_user": "https://letterboxd.com/Jeff/", "tautulli_key": "", "plex_token": ""})
    s = db.all_settings()
    assert (s["letterboxd_user"], s["tautulli_key"], s["plex_token"]) == ("jeff", "SECRET", "T")
    assert "http:// or https://" in web.post("/settings", data=form | {"plex_url": "file:///etc/passwd"}).text
    assert web.get("/activity").status_code == 200


def test_process_only_takes_what_was_listed_and_can_be_undone(world, web):
    world.plays = [play(1, "A", 2000, 1, 3), play(2, "B", 2000, 2, 3), play(3, "C", 2000, 3, 3)]
    sync.run()
    a, b, c = rows()
    web.post("/bulk", data={"action": "exclude", "ids": f"{a['id']},{c['id']}"})
    web.post("/bulk", data={"action": "include", "ids": str(c["id"])})
    web.post("/process", data={"ids": f"{a['id']},{b['id']}"})  # C arrived after the page loaded
    assert [r["status"] for r in rows()] == ["skipped", "approved", "pending"]
    assert "Undo that" in web.get("/?undo=1").text
    web.post("/bulk/undo")
    assert [(r["status"], r["excluded"]) for r in rows()] == [("pending", 1), ("pending", 0), ("pending", 0)]


def test_big_first_run(world, web):
    """1,500 plays against a 2,000 entry diary has to stay quick, and the filters have to add up."""
    db.put(start_date=d(2000))
    world.plays = [play(i, f"Film {i}", 2000, i, 1 + i, player="iPad" if i % 3 else "TV") for i in range(1, 1501)]
    world.films = [film(i, i, f"Film {i}", 2000, 10000 + i) for i in range(1, 1501)]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        # 1 to 300 logged on the day, 301 to 500 marked watched with no date, plus unrelated films.
        z.writestr("diary.csv", "Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n" + "".join(
            f"Film {i},2000,u,,,,{d(1 + i)}\n" for i in range(1, 301)))
        z.writestr("watched.csv", "Name,Year\n" + "".join(f"Film {i},2000\n" for i in range(301, 501)) + "".join(
            f"Other {i},1990\n" for i in range(1500)))
    started = time.time()
    sync.run()
    assert "upload your Letterboxd export" in web.get("/").text
    web.post("/letterboxd-export", files={"file": ("x.zip", buf.getvalue())})
    text = web.get("/?seen=logged").text
    assert len(rows("synced")) == 300 and "These 200" in text and "Page 1 of 2" in text
    for q in ("device=TV+on+Roku", "seen=logged"):
        ids = web.get("/?" + q).text.split('name="ids" value="')[1].split('"')[0]
        web.post("/bulk", data={"action": "exclude", "ids": ids})
    web.post("/process", data={"ids": all_ids()})
    assert len(rows("approved")) == len([i for i in range(501, 1501) if i % 3])
    assert time.time() - started < 20
    with db.connect() as con:
        con.execute("UPDATE watches SET approved_at=0")
    assert len(sync.make_batch(automatic=True)[1]) == sync.UPLOAD_ROWS


def test_rewatch_is_worked_out_after_all_decisions(world, web):
    """Approving newest first must not fix the newer play as a first watch."""
    world.plays = [play(1, "Heat", 1995, 10, 20), play(2, "Heat", 1995, 10, 5)]
    world.films = [film(10, 1, "Heat", 1995, 949)]
    sync.run()
    for w in sorted(rows(), key=lambda r: -r["watched_at"]):
        web.post(f"/watch/{w['id']}", data={"action": "save", "rewatch_was": ""})
    web.post("/process", data={"ids": all_ids()})
    assert [r["is_rewatch"] for r in sync.make_batch()[1]] == [False, True]


def test_uploader_flow(world, web):
    world.plays = [play(1, "Heat", 1995, 10, 9), play(2, "Alien", 1979, 11, 5), play(3, "No Id", 2020, 12, 4, guid="local://3")]
    world.films = [film(10, 1, "Heat", 1995, 949), film(11, 2, "Alien", 1979, 348)]
    sync.run()
    folder = db.DATA_DIR / "uploader"
    key = json.loads((folder / "config.json").read_text())["key"]
    assert key not in web.get("/settings").text and "Has not checked in yet" in web.get("/settings").text
    assert "http://projector/*" in json.loads((folder / "manifest.json").read_text())["host_permissions"]
    main.write_uploader()  # a restart keeps the key the browser already has
    assert json.loads((folder / "config.json").read_text())["key"] == key
    auth = {"Authorization": f"Bearer {key}"}
    with TestClient(main.app) as ext:  # no login cookie, like the extension
        assert ext.get("/api/uploader/next").status_code == 401
        assert ext.get("/api/uploader/next", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert ext.get("/settings", headers=auth, follow_redirects=False).headers["location"] == "/login"
        web.post("/process", data={"ids": all_ids()})
        assert ext.get("/api/uploader/next", headers=auth).json()["count"] == 0  # still inside the undo window
        with db.connect() as con:
            con.execute("UPDATE watches SET approved_at=approved_at-601 WHERE title<>'Alien'")
        wrong = ext.get("/api/uploader/next?signed_in_as=Someone", headers=auth).json()
        assert wrong["count"] == 0 and "signed in as Someone" in web.get("/").text
        job = ext.get("/api/uploader/next?signed_in_as=Jeff", headers=auth).json()
        assert "signed in as Someone" not in web.get("/").text
        assert job["count"] == 1 and "Heat" in job["csv"] and "No Id" not in job["csv"]
        ext.post("/api/uploader/result", headers=auth, json={"ok": False, "message": "Sign in please", "batch": job["batch"]})
        assert "Sign in please" in web.get("/").text and rows("sent") == []
        ext.post("/api/uploader/result", headers=auth, json={"ok": True, "saved": 1, "count": 1, "batch": job["batch"]})
    assert [r["title"] for r in rows("synced")] == ["Heat"]
    assert "Sign in please" not in web.get("/").text


def test_own_devices_skip_the_queue(world):
    db.put(my_players="iPad on iOS")
    world.plays = [play(1, "Heat", 1995, 10, 9, player="iPad", platform="iOS"), play(2, "Alien", 1979, 11, 5)]
    sync.run()
    assert {r["title"]: r["status"] for r in rows()} == {"Heat": "approved", "Alien": "pending"}


def test_upgrade_from_first_version(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "SCHEMA", db.SCHEMA.split(", approved_at INTEGER,")[0] + db.SCHEMA.split("leave it out")[1])
    db.init()
    with db.connect() as con:
        assert {"approved_at", "excluded"} <= {c["name"] for c in con.execute("PRAGMA table_info(watches)")}


def test_partly_saved_upload_is_checked_against_the_feed(world, web):
    world.plays = [play(1, "Heat", 1995, 10, 9), play(2, "Alien", 1979, 11, 5)]
    world.films = [film(10, 1, "Heat", 1995, 949), film(11, 2, "Alien", 1979, 348)]
    world.feed = [item(5, "Heat", 1995, 949, d(9))]
    sync.run()
    with db.connect() as con:
        con.execute("UPDATE watches SET status='sent', sent_at=1 WHERE title='Alien'")
        assert len(sync.unconfirmed(con)) == 1
        con.execute("UPDATE watches SET watched_date='2001-01-01' WHERE title='Alien'")
        assert sync.unconfirmed(con) == []  # older than the feed reaches, so nothing to report


def test_passwords_from_settings(world, web):
    show = lambda: web.post("/browser-password/show").json()["password"]
    first = show()
    assert len(first) >= 16 and first not in web.get("/settings").text
    f = main.browser_password_file()
    assert f.stat().st_mode & 0o777 == 0o600 and (f.parent / "init" / "apply-password.sh").stat().st_mode & 0o100
    main.prepare_browser_login()
    assert show() == first  # a restart keeps it
    for bad in ("short", "has a space in it", "line\nbreak-123"):
        web.post("/browser-password", data={"password": bad})
    assert show() == first
    web.post("/browser-password", data={"password": "N3w-pa$$word"})
    assert show() == "N3w-pa$$word" and f.read_text() == "N3w-pa$$word"

    with TestClient(main.app) as other:
        assert other.post("/browser-password/show").status_code == 401
        other.post("/login", data={"password": "correct horse"})
        assert "nothing changed" in web.post("/password", data={"current": "wrong", "password": "another one"}).text
        assert "Password changed" in web.post("/password", data={"current": "correct horse", "password": "battery staple"}).text
        assert "Enter your password" in other.get("/").text  # signed out elsewhere, still in here
        assert other.post("/login", data={"password": "correct horse"}).status_code == 400
        assert other.post("/login", data={"password": "battery staple"}).status_code == 200


def test_pushover(world, monkeypatch):
    db.put(pushover_user="U", pushover_token="P", public_url="http://nas:7979")
    seen = []
    monkeypatch.setattr(httpx, "request", lambda m, u, **k: seen.append((u, k)) or httpx.Response(200))
    clients.notify(db.all_settings(), "Title", "Body")
    assert seen[0][0].startswith("https://api.pushover.net") and seen[0][1]["data"]["url"] == "http://nas:7979"
