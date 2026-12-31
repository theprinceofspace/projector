"""Small text helpers shared by matching and review handling."""
import html
import re
import unicodedata
from functools import lru_cache


@lru_cache(20000)
def norm(title):
    t = unicodedata.normalize("NFKD", title or "").casefold().replace("&", " and ")
    t = "".join(c for c in t if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^\w\s]", "", t).split())


def same_film(a, b):
    """Ids decide when both sides have one. Otherwise title, with a year of slack
    because Plex and Letterboxd often disagree on festival versus release year."""
    if a["tmdb_id"] and b["tmdb_id"]:
        return a["tmdb_id"] == b["tmdb_id"]
    if norm(a["title"]) != norm(b["title"]):
        return False
    return not a["year"] or not b["year"] or abs(a["year"] - b["year"]) <= 1


class Films:
    """Find every row about the same film without comparing against all of them."""
    def __init__(self, rows=()):
        self.ids, self.titles = {}, {}
        for r in rows:
            self.add(r)

    def add(self, row):
        if row["tmdb_id"]:
            self.ids.setdefault(row["tmdb_id"], []).append(row)
        self.titles.setdefault(norm(row["title"]), []).append(row)

    def like(self, film):
        found = self.ids.get(film["tmdb_id"], []) + self.titles.get(norm(film["title"]), [])
        return list({id(r): r for r in found if same_film(r, film)}.values())


def html_to_text(s):
    s = re.sub(r"\s*\n\s*", " ", s) if "<p>" in s else s
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(p|blockquote)>\s*", "\n\n", s, flags=re.I)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.strip() for line in s.split("\n"))).strip()
