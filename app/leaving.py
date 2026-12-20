"""Leaving soon: titles the admin puts up for a vote before they're deleted.

- Suggestions (admins): movies and shows in Radarr/Sonarr that arrived a while ago and that nobody has played in a year
  (the watch history, app/history.py, and everyone's watched marks), biggest first. Anyone's favorites and Watch later titles are never suggested.
- A listed title stays up for some days. One vote keeps it, and so does watching it for a few minutes. A kept title
  isn't suggested again for a year.
- When the time runs out nothing happens by itself: the admin deletes it (through Radarr/Sonarr, and Jellyseerr forgets
  it so it can be requested again) or keeps it.
- Discord (optional webhook): one message per round, edited as votes come in, a reminder near the end, and the result.

Titles are tracked by TMDB/TVDB id: a replaced file gets a new Jellyfin id."""
from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
import uuid

import httpx

from .config import Settings
from .history import norm, parse_time
from .reports import webhook_url

log = logging.getLogger("clipstream.leaving")

DAY = 86400
MIN_AGE = 180 * DAY       # suggested only this long after it arrived (a show: and after its newest episode aired)
UNWATCHED = 365 * DAY     # and when nobody played it for this long
PROTECT = 365 * DAY       # a kept (or dismissed) title isn't suggested again for this long
WATCH_SECONDS = 300       # this much real play during the vote counts as a vote
REMIND = 3 * DAY
DAYS = (14, 30, 60)
STEP_SECONDS = 300
SUGGEST_SECONDS = 6 * 3600  # worked out in the background: it reads every user's watched list
MAX_SUGGESTIONS = 40      # of each kind

SCHEMA = """
CREATE TABLE IF NOT EXISTS leaving (
    id TEXT PRIMARY KEY, key TEXT, item_id TEXT, kind TEXT, title TEXT, year INTEGER, size INTEGER, poster TEXT,
    batch TEXT, listed_at REAL, ends_at REAL, state TEXT, kept_by TEXT, kept_by_id TEXT, kept_how TEXT, changed_at REAL);
CREATE INDEX IF NOT EXISTS leaving_key ON leaving (key);
CREATE TABLE IF NOT EXISTS leaving_batches (
    id TEXT PRIMARY KEY, message_id TEXT, reminded INTEGER DEFAULT 0, closed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS leaving_protected (key TEXT PRIMARY KEY, until REAL);
"""
COLUMNS = ("id", "key", "item_id", "kind", "title", "year", "size", "poster", "batch", "listed_at", "ends_at", "state",
           "kept_by", "kept_by_id", "kept_how", "changed_at")
# States: voting -> kept (someone voted or watched) or expired (time's up, the admin decides) -> deleted.
# removed: taken off the list by the admin.


class LeavingError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def item_key(item: dict) -> str | None:
    """"movie:<tmdb>" or "tv:<tvdb>" for a Jellyfin item."""
    ids = {k.lower(): v for k, v in (item.get("ProviderIds") or {}).items()}
    if item.get("Type") == "Movie" and ids.get("tmdb"):
        return f"movie:{ids['tmdb']}"
    if item.get("Type") == "Series" and ids.get("tvdb"):
        return f"tv:{ids['tvdb']}"
    return None


def arr_title(key: str, x: dict) -> dict:
    """What we use of a Radarr movie or Sonarr series."""
    stats = x.get("statistics") or {}
    poster = next((i.get("remoteUrl") for i in x.get("images") or [] if i.get("coverType") == "poster"), None)
    return {"key": key, "arrId": x["id"], "title": x.get("title") or "", "year": x.get("year"), "tmdbId": x.get("tmdbId"),
            "size": x.get("sizeOnDisk") or stats.get("sizeOnDisk") or 0, "added": parse_time(x.get("added")), "aired": parse_time(x.get("previousAiring")),
            "seasons": stats.get("seasonCount"), "poster": poster}


def suggest(titles: dict[str, dict], items: dict[str, dict], last_played: dict[str, float], skip: set[str],
            now: float) -> list[dict]:
    """The suggestions, biggest first. `titles` (Radarr/Sonarr) and `items` (Jellyfin) by key; `last_played` by Jellyfin
    id and by "name:<normalized title>" (files get replaced, and the old id's plays only have the title)."""
    out = []
    for key, t in titles.items():
        item = items.get(key)
        if not item or key in skip or not t["size"]:
            continue
        arrived = max(filter(None, (t["added"], t["aired"])), default=None)
        if arrived is None or now - arrived < MIN_AGE:
            continue
        played = max(filter(None, (last_played.get(item["Id"]), last_played.get("name:" + norm(item.get("Name"))))),
                     default=None)
        if played and now - played < UNWATCHED:
            continue
        out.append({"itemId": item["Id"], "key": key, "type": item["Type"], "title": item.get("Name") or t["title"],
                    "year": item.get("ProductionYear") or t["year"], "sizeBytes": t["size"], "seasons": t["seasons"],
                    "lastWatchedAt": played, "addedAt": t["added"]})
    return sorted(out, key=lambda s: -s["sizeBytes"])


def size_text(size: int | None) -> str:
    gb = (size or 0) / 1024 ** 3
    return f"{gb / 1024:.1f} TB" if gb >= 1024 else f"{gb:.0f} GB" if gb >= 10 else f"{gb:.1f} GB"


def days_left(ends_at: float, now: float) -> int:
    return max(0, math.ceil((ends_at - now) / DAY))


def _plain(text: str) -> str:
    """No markdown or mentions from a title or a username."""
    return "".join("\\" + c if c in "\\*_~`|>[]()#@<" else c for c in text)


def _name(row: dict) -> str:
    return _plain(f"{row['title']} ({row['year']})" if row.get("year") else row["title"])


def _line(row: dict) -> str:
    if row["state"] == "kept":
        how = " (watched it)" if row["kept_how"] == "watch" else ""
        return f"✅ **{_name(row)}** · kept by {_plain(row['kept_by'] or '?')}{how}"
    if row["state"] == "deleted":
        return f"🗑️ **{_name(row)}** · gone"
    if row["state"] == "removed":
        return f"↩️ **{_name(row)}** · staying after all"
    if row["state"] == "expired":
        return f"⌛ **{_name(row)}** · time's up"
    return f"🎬 **{_name(row)}** · {size_text(row['size'])}"


def discord_list(rows: list[dict], web: str | None, kind: str = "list") -> dict:
    """A webhook message for a round: the list with its countdown (Discord keeps <t:...:R> up to date), then posters of
    what's still up. `kind`: "list", "reminder" or "result"."""
    waiting = [r for r in rows if r["state"] == "voting"]
    ends = int(rows[0]["ends_at"])
    title = {"list": "Leaving soon", "reminder": "Last chance to keep these", "result": "Leaving soon: the vote is over"}[kind]
    shown = waiting if kind == "reminder" else rows
    lines, used = [], 0
    for i, r in enumerate(shown):
        line = _line(r)
        if used + len(line) > 3500:
            lines.append(f"and {len(shown) - i} more")
            break
        lines.append(line)
        used += len(line) + 1
    if kind != "result" and waiting:
        lines.insert(0, f"These leave <t:{ends}:R> unless someone wants them. One vote in ClipStream keeps a title for a "
                        "year, and so does watching it.\n")
    open_vote = kind != "result" and bool(waiting)
    embed = {"title": title, "description": "\n".join(lines), "color": 0xE3B341 if open_vote else 0x3FB950}
    if web:
        embed["url"] = web
    posters = [{"title": _name(r)[:256], "description": f"{size_text(r['size'])} · leaves <t:{ends}:R>", "color": 0xE3B341,
                "thumbnail": {"url": r["poster"]}} for r in waiting if r["poster"]][:9] if open_vote else []
    return {"embeds": [embed, *posters], "allowed_mentions": {"parse": []}}


class Leaving:
    def __init__(self, settings: Settings, history, seerr=None):
        self.settings = settings
        self.history = history
        self.seerr = seerr
        self.webhook = webhook_url(settings.discord_leaving_webhook, "DISCORD_LEAVING_WEBHOOK")
        self.db = sqlite3.connect(settings.history_db, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.http = httpx.AsyncClient(timeout=60)
        self._suggestions: tuple[float, list[dict]] | None = None
        self._suggest_lock = asyncio.Lock()
        self._discord_lock = asyncio.Lock()
        self._deleting: set[str] = set()
        self._pending: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None

    def start(self):
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        tasks = [t for t in (self._task, *self._pending) if t]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.http.aclose()
        self.db.close()

    async def _loop(self):
        while True:
            try:
                await self.step(time.time())
                await self._candidates(time.time())
            except asyncio.CancelledError:
                raise
            except Exception as e:  # keep going: Jellyfin restarts, network blips
                log.warning("leaving soon: %s", e)
            await asyncio.sleep(STEP_SECONDS)

    # --- storage -------------------------------------------------------------------------------------------------

    def rows(self, where: str = "1", args: tuple = ()) -> list[dict]:
        found = self.db.execute(f"SELECT {', '.join(COLUMNS)} FROM leaving WHERE {where} ORDER BY ends_at, size DESC", args)
        return [dict(zip(COLUMNS, r)) for r in found]

    def row(self, id_: str) -> dict:
        found = self.rows("id = ?", (id_,))
        if not found:
            raise LeavingError(404, "That title isn't on the list")
        return found[0]

    def _set(self, id_: str, state: str, now: float, by: str | None = None, by_id: str | None = None,
             how: str | None = None):
        self.db.execute("UPDATE leaving SET state = ?, kept_by = ?, kept_by_id = ?, kept_how = ?, changed_at = ? WHERE id = ?",
                        (state, by, by_id, how, now, id_))
        self.db.commit()

    def protect(self, key: str, until: float | None):
        if until is None:
            self.db.execute("DELETE FROM leaving_protected WHERE key = ?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO leaving_protected VALUES (?, ?)", (key, until))
        self.db.commit()

    def _busy(self, now: float) -> set[str]:
        """Keys not to suggest: protected, or on the list already."""
        out = {r[0] for r in self.db.execute("SELECT key FROM leaving_protected WHERE until > ?", (now,))}
        return out | {r["key"] for r in self.rows("state IN ('voting', 'expired')")}

    # --- what viewers see ----------------------------------------------------------------------------------------

    def current(self, now: float, admin: bool = False) -> list[dict]:
        """Titles up for a vote, and the kept ones until their round ends; for admins also those whose time is up."""
        rows = self.rows("state IN ('voting', 'expired') OR (state = 'kept' AND ends_at > ?)", (now,))
        return [r for r in rows if admin or (r["state"] != "expired" and r["ends_at"] > now)]

    @staticmethod
    def shape(r: dict, now: float, user: dict) -> dict:
        state = "expired" if r["state"] == "voting" and r["ends_at"] <= now else r["state"]
        return {"id": r["id"], "itemId": r["item_id"], "type": r["kind"], "title": r["title"], "year": r["year"],
                "sizeBytes": r["size"], "listedAt": r["listed_at"], "endsAt": r["ends_at"],
                "daysLeft": days_left(r["ends_at"], now), "state": state, "keptBy": r["kept_by"], "keptHow": r["kept_how"],
                "mine": bool(user.get("id")) and r["kept_by_id"] == user["id"] and r["kept_how"] == "vote"}

    # --- votes ---------------------------------------------------------------------------------------------------

    async def keep(self, id_: str, user: dict, now: float) -> dict:
        r = self.row(id_)
        if not user.get("id"):
            raise LeavingError(403, "Sign in as a user to vote")
        if id_ in self._deleting or r["state"] in ("deleted", "removed"):
            raise LeavingError(409, "That title isn't up for a vote any more")
        if r["state"] != "kept":
            if (r["state"] == "expired" or r["ends_at"] <= now) and not user.get("admin"):
                raise LeavingError(409, "The vote for that title is over")
            self._set(id_, "kept", now, user.get("name"), user["id"], "vote")
            self.protect(r["key"], now + PROTECT)
            log.info("leaving soon: %s kept by %s", r["title"], user.get("name"))
            self._later(r["batch"])
        return self.row(id_)

    async def undo(self, id_: str, user: dict, now: float) -> dict:
        r = self.row(id_)
        if r["state"] != "kept" or r["kept_how"] != "vote" or not user.get("id") or r["kept_by_id"] != user["id"]:
            raise LeavingError(403, "Only the person who kept it can undo that")
        if r["ends_at"] <= now:
            raise LeavingError(409, "The vote for that title is over")
        self._set(id_, "voting", now)
        self.protect(r["key"], None)
        self._later(r["batch"])
        return self.row(id_)

    # --- the admin's side ----------------------------------------------------------------------------------------

    async def _get(self, path: str, **params):
        r = await self.history.client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def _library(self) -> dict[str, dict]:
        page = await self._get("/Items", Recursive="true", IncludeItemTypes="Movie,Series", EnableImages="false",
                               Fields="ProviderIds", EnableUserData="false")
        return {k: it for it in page.get("Items") or [] if (k := item_key(it))}

    async def _arr(self, kind: str, method: str = "GET", path: str = "", **params):
        s = self.settings
        base, api_key = (s.radarr_url, s.radarr_api_key) if kind == "movie" else (s.sonarr_url, s.sonarr_api_key)
        if not (base and api_key):
            return []
        r = await self.http.request(method, f"{base}/api/v3/{'movie' if kind == 'movie' else 'series'}{path}",
                                    params=params, headers={"X-Api-Key": api_key})
        r.raise_for_status()
        return r.json() if method == "GET" else None

    async def _titles(self) -> dict[str, dict]:
        movies, shows = await asyncio.gather(self._arr("movie"), self._arr("tv"))
        out = {f"movie:{m['tmdbId']}": arr_title(f"movie:{m['tmdbId']}", m) for m in movies if m.get("tmdbId")}
        out.update({f"tv:{x['tvdbId']}": arr_title(f"tv:{x['tvdbId']}", x) for x in shows if x.get("tvdbId")})
        return out

    async def _wanted_ids(self) -> set[str]:
        """Every user's favorites and Watch later titles (Jellyfin's per-user likes). Fails as a whole: suggesting
        somebody's favorite because their list couldn't be read is worse than no suggestions."""
        out: set[str] = set()
        for uid in await self.history.users():
            for flag in ("IsFavorite", "Likes"):
                page = await self._get("/Items", userId=uid, Recursive="true", Filters=flag, EnableImages="false",
                                       IncludeItemTypes="Movie,Series,Season,Episode")
                out |= {it.get("SeriesId") or it["Id"] for it in page.get("Items") or []}
        return out

    def _last_played(self) -> dict[str, float]:
        """When each title was last played by anyone: by Jellyfin id (a show's episodes count for it) and by name."""
        out: dict[str, float] = {}
        db = sqlite3.connect(self.settings.history_db)
        try:
            plays = db.execute("SELECT item_id, max(at), max(title) FROM events GROUP BY item_id").fetchall()
            plays += db.execute("SELECT item_id, max(last_at), NULL FROM segments GROUP BY item_id").fetchall()
            items = {r[0]: r[1:] for r in db.execute("SELECT item_id, name, series_id, series_name, image_id FROM items")}
        finally:
            db.close()
        for item_id, at, title in plays:
            name, series_id, series_name, image_id = items.get(item_id) or (title, None, None, None)
            named = norm(series_name or name)
            for key in (item_id, series_id, image_id, "name:" + named if named else None):
                if key and at:
                    out[key] = max(out.get(key, 0), at)
        return out

    async def _marked_played(self) -> dict[str, float]:
        """When each movie or show was last marked watched, by any user: marks made by hand or by a sync (Trakt) aren't
        in the activity log."""
        out: dict[str, float] = {}
        for uid in await self.history.users():
            page = await self._get("/Items", userId=uid, Recursive="true", IncludeItemTypes="Movie,Episode", IsPlayed="true",
                                   EnableImages="false", EnableTotalRecordCount="false")
            for it in page.get("Items") or []:
                at = parse_time((it.get("UserData") or {}).get("LastPlayedDate"))
                key = it.get("SeriesId") or it["Id"]
                if at:
                    out[key] = max(out.get(key, 0), at)
        return out

    async def _candidates(self, now: float) -> list[dict]:
        async with self._suggest_lock:
            if self._suggestions is None or now - self._suggestions[0] > SUGGEST_SECONDS:
                titles, items, wanted, marked = await asyncio.gather(
                    self._titles(), self._library(), self._wanted_ids(), self._marked_played())
                played = await asyncio.to_thread(self._last_played)
                for key, at in marked.items():
                    played[key] = max(played.get(key, 0), at)
                skip = {k for k, it in items.items() if it["Id"] in wanted}
                self._suggestions = (now, suggest(titles, items, played, skip, now))
            return self._suggestions[1]

    async def suggestions(self, now: float) -> list[dict]:
        busy = self._busy(now)
        free = [s for s in await self._candidates(now) if s["key"] not in busy]
        keep = {s["key"] for kind in ("Movie", "Series") for s in [x for x in free if x["type"] == kind][:MAX_SUGGESTIONS]}
        return [s for s in free if s["key"] in keep]

    async def add(self, item_ids: list[str], days: int, now: float) -> list[dict]:
        """Puts titles on the list as one round (any movie or show Radarr/Sonarr know, not just suggestions)."""
        if days not in DAYS:
            raise LeavingError(400, "days is 14, 30 or 60")
        titles, items = await asyncio.gather(self._titles(), self._library())
        by_id = {it["Id"]: (k, it) for k, it in items.items()}
        listed = {r["key"] for r in self.rows("state IN ('voting', 'expired')")}
        batch, added = uuid.uuid4().hex[:12], []
        for item_id in dict.fromkeys(i.replace("-", "").lower() for i in item_ids):
            key, it = by_id.get(item_id, (None, None))
            t = titles.get(key) if key else None
            if not t or key in listed:
                continue
            id_ = uuid.uuid4().hex[:12]
            self.db.execute(f"INSERT INTO leaving VALUES ({', '.join('?' * len(COLUMNS))})",
                            (id_, key, it["Id"], it["Type"], it.get("Name") or t["title"],
                             it.get("ProductionYear") or t["year"], t["size"], t["poster"], batch, now, now + days * DAY,
                             "voting", None, None, None, now))
            added.append(id_)
        if not added:
            raise LeavingError(409, "Nothing to add: already on the list, or Radarr/Sonarr don't manage it")
        self.db.execute("INSERT INTO leaving_batches (id) VALUES (?)", (batch,))
        self.db.commit()
        log.info("leaving soon: %d title(s) listed for %d days", len(added), days)
        self._later(batch)
        return [self.row(i) for i in added]

    async def remove(self, id_: str, now: float):
        r = self.row(id_)
        if r["state"] not in ("voting", "expired") or id_ in self._deleting:
            raise LeavingError(409, "That title isn't up for a vote any more")
        self._set(id_, "removed", now)
        self._later(r["batch"])

    async def dismiss(self, item_id: str, now: float):
        """Not this one: leaves it out of the suggestions for a year."""
        hit = next((s for s in await self.suggestions(now) if s["itemId"] == item_id), None)
        if not hit:
            raise LeavingError(404, "That title isn't suggested")
        self.protect(hit["key"], now + PROTECT)

    async def delete(self, id_: str, user: dict, now: float) -> dict:
        """Deletes a title whose time is up, files included, through Radarr/Sonarr."""
        r = self.row(id_)
        if r["state"] != "expired":
            raise LeavingError(409, "Only titles whose time is up can be deleted")
        if id_ in self._deleting:
            raise LeavingError(409, "It's being deleted already")
        self._deleting.add(id_)
        try:
            if watcher := await self._watched(r):
                self._kept_by_watching(r, watcher, now)
                raise LeavingError(409, f"{watcher[1]} has been watching it, so it stays")
            kind = r["key"].split(":")[0]
            title = (await self._titles()).get(r["key"])
            if not title:
                raise LeavingError(404, "Radarr/Sonarr don't have that title any more")
            exclusion = "addImportExclusion" if kind == "movie" else "addImportListExclusion"
            await self._arr(kind, "DELETE", f"/{title['arrId']}", **{"deleteFiles": "true", exclusion: "false"})
            self._set(id_, "deleted", now)
            log.info("leaving soon: %s deleted by %s (%s)", r["title"], user.get("name"), size_text(r["size"]))
        finally:
            self._deleting.discard(id_)
        if self._suggestions:
            self._suggestions = (self._suggestions[0], [s for s in self._suggestions[1] if s["key"] != r["key"]])
        self._later(r["batch"])
        return {"ok": True, "requestable": await self._forget_request(kind, title["tmdbId"])}

    async def _forget_request(self, kind: str, tmdb_id: int | None) -> bool:
        """Jellyseerr goes on saying "available" until its own scan; forget the title so it can be requested again."""
        if not self.seerr or not tmdb_id:
            return False
        try:
            found = await self.seerr._call("GET", f"/{kind}/{tmdb_id}")
            if media := (found.get("mediaInfo") or {}).get("id"):
                await self.seerr._call("DELETE", f"/media/{media}")
            return True
        except Exception as e:
            log.warning("leaving soon: Jellyseerr still lists tmdb %s: %s", tmdb_id, e)
            return False

    # --- the clock -----------------------------------------------------------------------------------------------

    async def _watched(self, r: dict) -> tuple[str, str] | None:
        """(user id, name) of someone who played it for a while since it was listed."""
        found = self.db.execute(
            "SELECT s.user_id, sum(s.seconds) AS total FROM segments s LEFT JOIN items i ON i.item_id = s.item_id"
            " WHERE s.started_at >= ? AND (s.item_id = ? OR i.series_id = ? OR i.image_id = ?)"
            " GROUP BY s.user_id HAVING total >= ? ORDER BY total DESC LIMIT 1",
            (r["listed_at"], r["item_id"], r["item_id"], r["item_id"], WATCH_SECONDS)).fetchone()
        if not found:
            return None
        return found[0], (await self.history.users()).get(found[0], "someone")

    def _kept_by_watching(self, r: dict, watcher: tuple[str, str], now: float):
        self._set(r["id"], "kept", now, watcher[1], watcher[0], "watch")
        self.protect(r["key"], now + PROTECT)
        log.info("leaving soon: %s kept, %s watched it", r["title"], watcher[1])
        self._later(r["batch"])

    async def step(self, now: float):
        rows = self.rows("state IN ('voting', 'expired')")
        library = await self._library() if rows else {}
        for r in rows:
            item = library.get(r["key"])
            if item and item["Id"] != r["item_id"]:  # the file was replaced
                self.db.execute("UPDATE leaving SET item_id = ? WHERE id = ?", (item["Id"], r["id"]))
                self.db.commit()
                r["item_id"] = item["Id"]
            watcher = await self._watched(r)
            # Read again: someone may have voted, or the admin deleted it, while Jellyfin answered.
            if watcher and r["id"] not in self._deleting and self.row(r["id"])["state"] in ("voting", "expired"):
                self._kept_by_watching(r, watcher, now)
        self.db.execute("UPDATE leaving SET state = 'expired', changed_at = ? WHERE state = 'voting' AND ends_at <= ?",
                        (now, now))
        self.db.commit()
        for batch, reminded in self.db.execute("SELECT id, reminded FROM leaving_batches WHERE closed = 0").fetchall():
            rows = self.rows("batch = ?", (batch,))
            if not rows:
                continue
            if rows[0]["ends_at"] <= now:
                self._mark(batch, "closed")
                await self._post(rows, "result")
                await self._update(batch)
            elif not reminded and rows[0]["ends_at"] - now <= REMIND:
                self._mark(batch, "reminded")
                if any(r["state"] == "voting" for r in rows):
                    await self._post(rows, "reminder")

    def _mark(self, batch: str, column: str):
        self.db.execute(f"UPDATE leaving_batches SET {column} = 1 WHERE id = ?", (batch,))
        self.db.commit()

    # --- Discord -------------------------------------------------------------------------------------------------

    def _later(self, batch: str):
        """Posts or edits the round's message without making the caller wait for Discord."""
        if self.webhook:
            task = asyncio.create_task(self._update(batch))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

    async def _send(self, method: str, url: str, what: str, **kwargs) -> httpx.Response | None:
        try:
            r = await self.http.request(method, url, **kwargs)
            r.raise_for_status()
            return r
        except httpx.HTTPStatusError as e:  # the address stays out of the log: it's a secret
            log.warning("Discord answered %s to the Leaving soon %s", e.response.status_code, what)
        except httpx.HTTPError as e:
            log.warning("Discord didn't take the Leaving soon %s: %s", what, type(e).__name__)
        return None

    async def _update(self, batch: str):
        if not self.webhook:
            return
        async with self._discord_lock:  # in order, so the newest list is what stays
            payload = discord_list(self.rows("batch = ?", (batch,)), self.settings.web_url)
            found = self.db.execute("SELECT message_id FROM leaving_batches WHERE id = ?", (batch,)).fetchone()
            if found and found[0]:
                await self._send("PATCH", f"{self.webhook}/messages/{found[0]}", "list", json=payload)
            elif r := await self._send("POST", self.webhook, "list", params={"wait": "true"}, json=payload):
                self.db.execute("UPDATE leaving_batches SET message_id = ? WHERE id = ?", (r.json().get("id"), batch))
                self.db.commit()

    async def _post(self, rows: list[dict], kind: str):
        if self.webhook:
            await self._send("POST", self.webhook, kind, json=discord_list(rows, self.settings.web_url, kind))
