"""Stand-ins for Tautulli, Plex and Letterboxd, answering at the HTTP level."""
import json
import time
from datetime import datetime, timedelta, timezone

import httpx

NOW = int(time.time())
DAY = 86400


def d(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()


def play(ref, title, year, rk, days_ago, percent=97, player="Living Room", platform="Roku", **kw):
    t = NOW - days_ago * DAY
    return {"reference_id": ref, "row_id": ref, "media_type": "movie", "title": title, "year": year, "rating_key": rk,
            "guid": f"plex://movie/{ref:024x}", "percent_complete": percent, "date": t - 7000, "stopped": t,
            "player": player, "platform": platform, "state": None, **kw}


def film(rk, ref, title, year, tmdb, rating=None, views=1):
    m = {"ratingKey": str(rk), "guid": f"plex://movie/{ref:024x}", "title": title, "year": year, "viewCount": views,
         "thumb": f"/t/{rk}", "Guid": [{"id": f"tmdb://{tmdb}"}, {"id": f"imdb://tt{tmdb}"}]}
    return m | ({"userRating": rating} if rating else {})


def item(n, title, year, tmdb, watched, rating=None, review=None, spoilers=False):
    kind = "review" if review else "watch"
    body = '<p><img src="https://x/y.jpg"/></p> ' + ("<p><em>This review may contain spoilers.</em></p> " if spoilers else "") + \
        (review or "<p>Watched on Monday.</p>")
    return f"""<item><title>{title}</title><link>https://letterboxd.com/jeff/film/x/</link>
<guid isPermaLink="false">letterboxd-{kind}-{n}</guid><pubDate>Sat, 26 Dec 2026 10:00:00 +1300</pubDate>
<letterboxd:watchedDate>{watched}</letterboxd:watchedDate><letterboxd:rewatch>No</letterboxd:rewatch>
<letterboxd:filmTitle>{title}</letterboxd:filmTitle><letterboxd:filmYear>{year}</letterboxd:filmYear>
{f"<letterboxd:memberRating>{rating}</letterboxd:memberRating>" if rating else ""}
<tmdb:movieId>{tmdb}</tmdb:movieId><description><![CDATA[{body}]]></description></item>"""


class World:
    def __init__(self):
        self.plays, self.films, self.feed = [], [], []
        self.reviews, self.calls, self.down = {}, [], set()

    def request(self, method, url, params=None, json=None, **kw):
        params = params or {}
        self.calls.append((method, url, params, json))
        req = httpx.Request(method, url, params=params)

        def ok(body, **h):
            if isinstance(body, (dict, list)):
                return httpx.Response(200, json=body, request=req, headers=h)
            return httpx.Response(200, content=body, request=req, headers=h)
        for name in self.down:
            if name in url:
                raise httpx.ConnectError(f"refused {url}?apikey=SECRET")
        if "tautulli" in url:
            cmd = params["cmd"]
            if params["apikey"] != "SECRET":
                return ok({"response": {"result": "error", "message": "Invalid apikey"}})
            if cmd == "get_users":
                data = [{"user_id": 1, "friendly_name": "Jeff"}, {"user_id": 2, "friendly_name": "Guest"}]
            elif cmd == "get_history":
                rows = sorted(self.plays, key=lambda r: -r["date"])
                data = {"recordsFiltered": len(rows), "data": rows[params["start"]:params["start"] + params["length"]]}
            else:
                data = {}
            return ok({"response": {"result": "success", "data": data}})
        if "letterboxd.com" in url:
            return ok(('<?xml version="1.0"?><rss xmlns:letterboxd="https://letterboxd.com" xmlns:tmdb="https://themoviedb.org"><channel>'
                       + "".join(self.feed) + "</channel></rss>").encode())
        if "community.plex.tv" in url:
            v = json["variables"]
            if json["operationName"] == "GetReview":
                return ok({"data": {"metadataReviewV2": self.reviews.get(v["metadataID"])}})
            i = v["input"]
            self.reviews[i["metadata"]] = {"id": "r-" + i["metadata"][-3:], "message": i["message"], "rating": i["rating"]}
            return ok({"data": {json["operationName"]: {"id": "r-" + i["metadata"][-3:], "status": "PUBLISHED"}}})
        if "metadata.provider.plex.tv" in url:
            return ok({"MediaContainer": {"Metadata": [{"Guid": [{"id": "tmdb://777"}]}]}})
        if "/library/sections/1/all" in url:
            return ok({"MediaContainer": {"totalSize": len(self.films), "Metadata": self.films[params["X-Plex-Container-Start"]:]}})
        if url.endswith("/library/sections"):
            return ok({"MediaContainer": {"Directory": [{"key": "1", "type": "movie"}, {"key": "2", "type": "show"}]}})
        if "/:/rate" in url:
            next(f for f in self.films if f["ratingKey"] == params["key"])["userRating"] = float(params["rating"])
            return ok(b"")
        if "/:/scrobble" in url:
            return ok(b"")
        return httpx.Response(404, request=req)

    def sent(self, part):
        return [c for c in self.calls if part in c[1]]
