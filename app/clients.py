"""Everything that talks to the network: Tautulli, Plex, Letterboxd RSS, notifications.

Tokens travel in URLs or headers, so httpx errors are never shown as-is: they can
contain the full URL. Every failure is reworded into a ServiceError.
"""
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx
from defusedxml import ElementTree

from .text import html_to_text

CLIENT_ID = "projector-self-hosted"
PLEX_HEADERS = {"Accept": "application/json", "X-Plex-Product": "Projector",
                "X-Plex-Client-Identifier": CLIENT_ID}


class ServiceError(Exception):
    pass


def request(service, method, url, **kw):
    try:
        r = httpx.request(method, url, timeout=kw.pop("timeout", 30), follow_redirects=True, **kw)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise ServiceError(f"Could not reach {service} ({type(e).__name__})") from None
    if r.status_code in (401, 403):
        hint = "blocked the request" if service == "Letterboxd" else "rejected the key or token"
        raise ServiceError(f"{service} {hint} (HTTP {r.status_code})")
    if r.status_code >= 400:
        raise ServiceError(f"{service} answered HTTP {r.status_code}")
    return r


def as_json(service, r):
    try:
        return r.json()
    except ValueError:
        raise ServiceError(f"{service} sent something unexpected. Is the address right?") from None


def parse_ids(guids):
    """['tmdb://1', ...] or [{'id': 'tmdb://1'}, ...] -> {'tmdb': '1', 'imdb': 'tt..'}"""
    out = {}
    for g in guids or []:
        g = g.get("id") if isinstance(g, dict) else g
        scheme, sep, value = str(g or "").partition("://")
        if sep and value:
            out.setdefault(scheme.lower(), value.split("?")[0])
    return out


def plex_id(guid):
    """plex://movie/5d77... -> 5d77... (the id Plex uses for the film everywhere)"""
    m = re.match(r"plex://movie/([0-9a-f]+)", guid or "")
    return m.group(1) if m else None


class Tautulli:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key

    def call(self, cmd, **params):
        body = as_json("Tautulli", request("Tautulli", "GET", f"{self.url}/api/v2",
                                           params={"apikey": self.key, "cmd": cmd, **params}))
        # Tautulli reports errors as HTTP 200 with result=error.
        resp = body.get("response") if isinstance(body, dict) else None
        if not isinstance(resp, dict) or resp.get("result") != "success":
            raise ServiceError(f"Tautulli: {(resp or {}).get('message') or 'unknown error'}")
        return resp.get("data")

    def users(self):
        return [{"id": str(u["user_id"]), "name": u.get("friendly_name") or u.get("username") or "?"}
                for u in self.call("get_users") or [] if u.get("user_id") and u.get("is_active", 1)]

    def movies(self, user_id, since_ts):
        """Movie plays, newest first, back to since_ts. grouping=1 joins paused and resumed sessions."""
        start, size = 0, 250
        while True:
            data = self.call("get_history", media_type="movie", grouping=1, user_id=user_id,
                             start=start, length=size, order_column="date", order_dir="desc")
            if not isinstance(data, dict):
                raise ServiceError("Tautulli sent an unexpected history format")
            rows = data.get("data") or []
            yield from (r for r in rows if r.get("media_type") == "movie")
            start += len(rows)
            # A week of slack: a grouped play sorts by its start, not its finish.
            if not rows or start >= (data.get("recordsFiltered") or 0) \
                    or all((r.get("date") or 0) < since_ts - 7 * 86400 for r in rows):
                return

    def ids(self, rating_key):
        try:
            data = self.call("get_metadata", rating_key=rating_key)
        except ServiceError:
            return {}
        return parse_ids(data.get("guids")) if isinstance(data, dict) else {}


class Plex:
    def __init__(self, url, token):
        self.url, self.headers = url.rstrip("/"), PLEX_HEADERS | {"X-Plex-Token": token}

    def _get(self, path, **params):
        body = as_json("Plex", request("Plex", "GET", self.url + path, params=params, headers=self.headers))
        return body.get("MediaContainer") or {}

    def name(self):
        return self._get("/").get("friendlyName") or "Plex"

    def movies(self):
        """Every film in every movie library, with its ids and your rating."""
        out = []
        for section in self._get("/library/sections").get("Directory") or []:
            if section.get("type") != "movie":
                continue
            start = 0
            while True:
                page = self._get(f"/library/sections/{section['key']}/all", type=1, includeGuids=1, **{
                    "X-Plex-Container-Start": start, "X-Plex-Container-Size": 1000})
                items = page.get("Metadata") or []
                for m in items:
                    ids = parse_ids(m.get("Guid"))
                    out.append({"rating_key": str(m["ratingKey"]), "guid": m.get("guid"), "title": m.get("title") or "",
                                "year": m.get("year"), "tmdb_id": ids.get("tmdb"), "imdb_id": ids.get("imdb"),
                                "thumb": m.get("thumb"), "views": m.get("viewCount") or 0,
                                "rating10": round(m["userRating"]) if m.get("userRating") else None})
                start += len(items)
                if not items or start >= (page.get("totalSize") or 0):
                    break
        return out

    def rate(self, rating_key, rating10):
        request("Plex", "PUT", f"{self.url}/:/rate", headers=self.headers, params={
            "key": rating_key, "identifier": "com.plexapp.plugins.library", "rating": rating10})

    def mark_watched(self, rating_key):
        request("Plex", "GET", f"{self.url}/:/scrobble", headers=self.headers, params={
            "key": rating_key, "identifier": "com.plexapp.plugins.library"})

    def poster(self, thumb):
        r = request("Plex", "GET", f"{self.url}/photo/:/transcode", headers=self.headers, params={
            "url": thumb, "width": 160, "height": 240, "minSize": 1})
        return r.content, r.headers.get("content-type", "image/jpeg")

    def online_ids(self, guid):
        """Ids for a film you have since deleted. Plex's online catalog still knows it."""
        pid = plex_id(guid)
        if not pid:
            return {}
        try:
            r = request("Plex", "GET", f"https://metadata.provider.plex.tv/library/metadata/{pid}", headers=self.headers)
            items = (as_json("Plex", r).get("MediaContainer") or {}).get("Metadata") or [{}]
            return parse_ids(items[0].get("Guid"))
        except ServiceError:
            return {}

    # --- Reviews live on Plex's community service, not your server. It is undocumented
    #     (it is what Plex's own web app calls), so failures here never stop other syncing.
    def _community(self, operation, query, variables):
        r = request("Plex reviews", "POST", "https://community.plex.tv/api", headers=self.headers,
                    json={"operationName": operation, "query": query, "variables": variables})
        body = as_json("Plex reviews", r)
        if body.get("errors"):
            raise ServiceError(f"Plex reviews: {str(body['errors'][0].get('message') or 'error')[:200]}")
        return body.get("data") or {}

    def own_review(self, pid):
        data = self._community("GetReview", """query GetReview($metadataID: ID!) {
  metadataReviewV2(metadata: {id: $metadataID}, ignoreFutureMetadata: true) {
    __typename
    ... on Activity { id }
    ... on ActivityReview { reviewRating: rating message hasSpoilers }
    ... on ActivityWatchReview { reviewRating: rating message hasSpoilers }
  } }""", {"metadataID": pid})
        got = data.get("metadataReviewV2")
        return got if got and (got.get("message") or "").strip() else None

    def save_review(self, pid, message, rating10, spoilers, review_id=None):
        op = "updateReview" if review_id else "createReview"
        sig, arg = ("$id: ID!, $input: UpdateReviewInput!", "id: $id, input: $input") if review_id \
            else ("$input: CreateReviewInput!", "input: $input")
        variables = {"input": {"metadata": pid, "message": message, "hasSpoilers": bool(spoilers), "rating": rating10}}
        if review_id:
            variables["id"] = review_id
        saved = self._community(op, f"mutation {op}({sig}) {{ {op}({arg}) {{ id status }} }}", variables).get(op)
        if not saved or not saved.get("id"):
            raise ServiceError("Plex did not confirm the review was saved")
        return saved["id"]


# --- Plex sign-in (the same PIN flow Plex documents for third-party apps) -----------------
def plex_pin():
    pin = as_json("Plex", request("Plex", "POST", "https://plex.tv/api/v2/pins", headers=PLEX_HEADERS, data={"strong": "true"}))
    return pin["id"], f"https://app.plex.tv/auth#?clientID={CLIENT_ID}&code={quote(pin['code'])}&context%5Bdevice%5D%5Bproduct%5D=Projector"


def plex_pin_token(pin_id):
    return as_json("Plex", request("Plex", "GET", f"https://plex.tv/api/v2/pins/{int(pin_id)}", headers=PLEX_HEADERS)).get("authToken")


# --- Letterboxd ---------------------------------------------------------------------------
def letterboxd_feed(username):
    """Your public RSS feed: about the 50 latest entries, with ratings and full review text."""
    r = request("Letterboxd", "GET", f"https://letterboxd.com/{quote(username, safe='')}/rss/",
                headers={"User-Agent": "Projector/1.0 (self-hosted personal RSS reader)"})
    return parse_feed(r.content)


def parse_feed(xml):
    try:
        root = ElementTree.fromstring(xml)
    except Exception:
        raise ServiceError("Letterboxd did not return a readable feed") from None
    out = []
    for item in root.iter("item"):
        f = {child.tag.rsplit("}", 1)[-1]: (child.text or "").strip() for child in item}
        number = re.search(r"letterboxd-(watch|review)-(\d+)", f.get("guid", ""))
        if not f.get("filmTitle") or not number:
            continue  # lists share the feed
        review, spoilers = None, 0
        if number.group(1) == "review":
            review = html_to_text(f.get("description", ""))
            review, n = re.subn(r"^This review may contain spoilers\.\s*", "", review)
            spoilers = int(n > 0)
        try:
            published = int(parsedate_to_datetime(f["pubDate"]).timestamp())
        except (KeyError, ValueError, TypeError):
            published = 0
        try:
            watched = datetime.strptime(f.get("watchedDate", ""), "%Y-%m-%d").date().isoformat()
        except ValueError:
            watched = None
        rating = f.get("memberRating")
        # Keyed by number alone: adding a review turns "watch-123" into "review-123".
        out.append({"entry_key": f"lb:{number.group(2)}", "title": f["filmTitle"],
                    "year": int(f["filmYear"]) if f.get("filmYear", "").isdigit() else None,
                    "tmdb_id": f.get("movieId") or None, "watched_date": watched,
                    "rating10": round(float(rating) * 2) if rating else None,
                    "review": review or None, "spoilers": spoilers, "published": published, "url": f.get("link")})
    return out


def can_notify(s):
    return bool(s["notify_url"] or (s["pushover_user"] and s["pushover_token"]))


def notify(s, title, message):
    link = s["public_url"]
    if s["pushover_user"] and s["pushover_token"]:
        request("Pushover", "POST", "https://api.pushover.net/1/messages.json", data={
            "user": s["pushover_user"], "token": s["pushover_token"], "title": title, "message": message}
            | ({"url": link, "url_title": "Open Projector"} if link else {}))
    url = s["notify_url"]
    if re.match(r"https://(\w+\.)?discord(app)?\.com/api/webhooks/", url):
        request("Discord", "POST", url, json={"content": f"**{title}**\n{message}\n{link}".strip()})
    elif url:  # ntfy, or anything that accepts a plain POST
        request("Notification", "POST", url, content=message.encode(),
                headers={"Title": title} | ({"Click": link} if link else {}))
