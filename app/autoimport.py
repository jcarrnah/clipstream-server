"""Finishes Sonarr imports that wait for someone to click Import, when there's nothing to decide.

Sonarr downloads some releases it then won't import by itself: a name it only matched by the indexer's show id ("The
Rising of the Shield Hero Tate no Yuusha no Nariagari S02E11"), or a file name it reads as a whole season or not at all
("Kingdom S4 - 04"). Sonarr has no setting for that. Every few minutes this looks at the queue and imports a download
only when all of this holds; anything else stays in the queue for a person:

- it was grabbed for exactly one episode, and it holds one video file;
- the release name is made only of that show's own titles, and the season and episode numbers in the release and file
  names are the grabbed episode's;
- Sonarr, asked again with that episode filled in, has no other objection (not an upgrade, a sample, ...).

Nothing is ever deleted or blocklisted here. Off unless SONARR_AUTO_IMPORT=true, since it changes the library."""
from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from collections import defaultdict

import httpx

from .config import Settings

log = logging.getLogger("clipstream.autoimport")
CHECK_SECONDS = 300
SETTLE_SECONDS = 600  # Sonarr gets this long to import it by itself
MAX_TRIES = 2  # per download and server run
STUCK = {"importBlocked", "importPending"}
# What Sonarr says about these files only because it misread the name. Everything else it says is a reason to stop.
MISREAD = ("single episode file contains all episodes in season", "were unexpected considering the")

_SXXEYY = re.compile(r"\bS(\d{1,2})[ ]?E(\d{1,4})(?:v\d)?\b", re.I)  # after _MULTI ruled out ranges
_MULTI = re.compile(r"\bS\d{1,2}[ ]?E\d{1,4}(?:v\d)?(?:[ ]?-[ ]?E?\d{1,3}\b|[ ]?E\d)", re.I)
_DASHED = re.compile(r"[ ]?-[ ]?(\d{1,4})(?:v\d)?(?=[ ]*(?:-|\[|\(|$))")
_RANGE = re.compile(r"-[ ]?\d{1,4}[ ]?[-~][ ]?\d{1,4}(?!\d*p)\b")
_SEASON = re.compile(r"\b(?:S(\d{1,2})|Season (\d{1,2})|(\d{1,2})(?:st|nd|rd|th) Season)$", re.I)
_VIDEO = re.compile(r"\.(mkv|mp4|avi|m4v|ts)\b", re.I)


def _key(text: str) -> str:
    """Letters and digits only, accents dropped: how titles are compared."""
    text = unicodedata.normalize("NFKD", text.replace("&", " and "))
    return "".join(c for c in text.lower() if c.isalnum())


def read_name(name: str) -> tuple[str, int | None, int] | None:
    """(show part, season if named, episode number) of a release or file name; None when it isn't clearly one episode."""
    text = re.sub(r"[._]", " ", _VIDEO.sub("", name))
    text = re.sub(r"^\s*\[[^\]]*\]\s*", "", text).strip()  # [Group]
    if _MULTI.search(text):
        return None
    m = _SXXEYY.search(text)
    if m:
        return text[:m.start()].strip(" -"), int(m[1]), int(m[2])
    if _RANGE.search(text):
        return None
    m = _DASHED.search(text)
    if not m:
        return None
    show, season = text[:m.start()].strip(" -"), None
    s = _SEASON.search(show)
    if s:
        season = int(next(g for g in s.groups() if g))
    return show, season, int(m[1])


def is_show(show: str, titles: list[str]) -> bool:
    """Whether `show` is nothing but this series' own titles, one or several in a row ("English Title Romaji Title"),
    optionally followed by the season or a year."""
    show = re.sub(r"[ ]*\(?\b(19|20)\d\d\)?$", "", show) or show
    keys = {k for k in map(_key, titles) if k}
    for text in (show, _SEASON.sub("", show)):
        rest = _key(text)
        ends = {0}
        for i in range(len(rest)):
            if i in ends:
                ends |= {i + len(k) for k in keys if rest.startswith(k, i)}
        if rest and len(rest) in ends:
            return True
    return False


def names_episode(name: tuple[str, int | None, int], episode: dict) -> bool:
    """Whether the numbers in a name are this episode's, in TVDB's or the release scene's numbering."""
    _, season, number = name
    pairs = [(episode.get("seasonNumber"), episode.get("episodeNumber")),
             (episode.get("sceneSeasonNumber"), episode.get("sceneEpisodeNumber"))]
    if season is not None:
        return any(s == season and e == number for s, e in pairs if e)
    if episode.get("seasonNumber") == 0:
        return False
    # No season in the name: the running number, or a first season's own number.
    if number in {n for n in (episode.get("absoluteEpisodeNumber"), episode.get("sceneAbsoluteEpisodeNumber")) if n}:
        return True
    return any(s == 1 and e == number for s, e in pairs if e)


def why_not(title: str, files: list[dict], series: dict, episode: dict) -> str | None:
    """Why this download needs a person, or None when it's clearly this one episode."""
    if len(files) != 1:
        return f"{len(files)} video files"
    release = read_name(title)
    if release is None:
        return "no single episode number in the release name"
    titles = [series.get("title") or ""] + [a.get("title") or "" for a in series.get("alternateTitles") or []]
    if not is_show(release[0], titles):
        return "the release name isn't only this show's titles"
    if not names_episode(release, episode):
        return "the release name has another episode number"
    # A scrambled file name says nothing; one with a number has to agree.
    file = read_file_number(files[0].get("path") or "")
    if file is not None and not names_episode((release[0], file[0] if file[0] is not None else release[1], file[1]), episode):
        return "the file name has another episode number"
    return None


def read_file_number(path: str) -> tuple[int | None, int] | None:
    name = read_name(re.split(r"[\\/]", path)[-1])
    return (name[1], name[2]) if name else None


def objections(rejections: list[dict]) -> list[str]:
    reasons = [r.get("reason") or "unknown" for r in rejections or []]
    return [r for r in reasons if not any(m in r.lower() for m in MISREAD)]


class AutoImport:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(base_url=settings.sonarr_url, timeout=120,
                                                  headers={"X-Api-Key": settings.sonarr_api_key})
        self._first_seen: dict[str, float] = {}
        self._tries: dict[str, int] = defaultdict(int)
        self._told: dict[str, str] = {}
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        await self.client.aclose()

    async def _run(self) -> None:
        while True:
            try:
                await self.check()
            except Exception as e:
                log.warning("queue check: %s", e)
            await asyncio.sleep(CHECK_SECONDS)

    async def _get(self, path: str, **params):
        r = await self.client.get(f"/api/v3/{path}", params=params)
        r.raise_for_status()
        return r.json()

    async def _post(self, path: str, body):
        r = await self.client.post(f"/api/v3/{path}", json=body)
        r.raise_for_status()
        return r.json()

    async def check(self, now: float | None = None) -> int:
        """One look at the queue; returns how many imports were started."""
        now = time.monotonic() if now is None else now
        queue = await self._get("queue", pageSize=1000, includeEpisode="true")
        downloads: dict[str, list[dict]] = defaultdict(list)
        for r in queue["records"]:
            if r.get("downloadId"):
                downloads[r["downloadId"]].append(r)
        stuck = {d: rs for d, rs in downloads.items()
                 if all(r.get("status") == "completed" and r.get("trackedDownloadState") in STUCK for r in rs)}
        for seen in (self._first_seen, self._tries, self._told):
            for gone in set(seen) - set(stuck):
                del seen[gone]
        started = 0
        for download, records in stuck.items():
            if now - self._first_seen.setdefault(download, now) < SETTLE_SECONDS or self._tries[download] >= MAX_TRIES:
                continue
            try:
                reason = await self._import(download, records)
            except Exception as e:  # one bad download doesn't hold up the others
                self._tries[download] += 1
                reason = f"{type(e).__name__}: {e}"
            if reason is None:
                self._tries[download] += 1
                started += 1
            elif self._told.get(download) != reason:
                self._told[download] = reason
                log.info("left for you: %s (%s)", records[0].get("title"), reason)
        return started

    async def _import(self, download: str, records: list[dict]) -> str | None:
        """Imports it, or says why not."""
        record, episode = records[0], records[0].get("episode")
        if len(records) != 1 or not episode or not record.get("seriesId"):
            return "not grabbed for one episode"
        series = await self._get(f"series/{record['seriesId']}")
        files = await self._get("manualimport", downloadId=download, filterExistingFiles="false")
        reason = why_not(record.get("title") or "", files, series, episode)
        if reason:
            return reason
        file = files[0]
        item = {"path": file["path"], "seriesId": series["id"], "episodeIds": [episode["id"]],
                "quality": file.get("quality"), "languages": file.get("languages") or [],
                "releaseGroup": file.get("releaseGroup") or "", "indexerFlags": file.get("indexerFlags") or 0,
                "downloadId": download}
        # This only evaluates: Sonarr's own checks again, now with the right episode.
        checked = await self._post("manualimport", [{**item, "id": file.get("id") or 1,
                                                     "seasonNumber": episode["seasonNumber"]}])
        if len(checked) != 1 or [e["id"] for e in checked[0].get("episodes") or []] != [episode["id"]]:
            return "Sonarr didn't take the episode"
        against = objections(checked[0].get("rejections"))
        if against:
            return against[0]
        await self._post("command", {"name": "ManualImport", "importMode": "auto",
                                     "files": [{**item, "releaseType": "singleEpisode"}]})
        log.info("importing %s as %s S%02dE%02d", record.get("title"), series.get("title"),
                 episode["seasonNumber"], episode["episodeNumber"])
        return None
