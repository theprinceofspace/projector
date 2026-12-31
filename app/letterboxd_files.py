"""Letterboxd's two official file formats: the import CSV we write, the account export we read."""
import csv
import io
import zipfile

from .text import html_to_text, norm

COLUMNS = ["tmdbID", "imdbID", "Title", "Year", "WatchedDate", "Rewatch", "Rating10"]
MAX_ROWS = 5000            # comfortably under Letterboxd's 1 MB limit; the rest go next time
MAX_MEMBER = 50_000_000


def render(rows):
    """Letterboxd wants quotes escaped with a backslash, not doubled."""
    buf = io.StringIO()
    w = csv.writer(buf, doublequote=False, escapechar="\\", lineterminator="\n")
    w.writerow(COLUMNS)
    for r in rows:
        w.writerow([r["tmdb_id"] or "", r["imdb_id"] or "", r["title"], r["year"] or "",
                    r["watched_date"], "true" if r["is_rewatch"] else "false", r["rating10"] or ""])
    return buf.getvalue()


def read_export(data):
    """Turn a Letterboxd account export (ZIP) into diary entries."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("That is not a ZIP file. Upload the export exactly as Letterboxd gave it to you.") from None

    def rows(name):
        if name not in z.namelist():
            return []
        if z.getinfo(name).file_size > MAX_MEMBER:
            raise ValueError(f"{name} is unreasonably large")
        return list(csv.DictReader(io.StringIO(z.read(name).decode("utf-8-sig"))))

    if "diary.csv" not in z.namelist() and "watched.csv" not in z.namelist():
        raise ValueError("No diary.csv in there. Is this a Letterboxd export?")
    out = {}
    # Least to most specific, so later files add detail to the same entry.
    for name in ("watched.csv", "ratings.csv", "diary.csv", "reviews.csv"):
        for r in rows(name):
            title, year = r.get("Name") or "", r.get("Year") or ""
            if not title:
                continue
            date = (r.get("Watched Date") or None) if name in ("diary.csv", "reviews.csv") else None
            key = f"zip:{norm(title)}|{year}|{date or ''}"
            e = out.setdefault(key, {"entry_key": key, "title": title, "year": int(year) if year.isdigit() else None,
                                     "tmdb_id": None, "watched_date": date, "rating10": None, "review": None,
                                     "spoilers": 0, "published": 0, "url": r.get("Letterboxd URI")})
            if r.get("Rating"):
                e["rating10"] = round(float(r["Rating"]) * 2)
            if r.get("Review"):
                e["review"] = html_to_text(r["Review"])
    return list(out.values())
