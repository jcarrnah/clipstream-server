"""ClipStream server: Live TV (from Dispatcharr) and a release calendar (from Sonarr/Radarr) for the ClipStream app,
behind Jellyfin sign-in."""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from . import __version__, categories
from .auth import current_user
from .autoimport import AutoImport
from .calendar import Calendar
from .requests import RequestError, Seerr
from .upgrades import Upgrades
from .config import settings
from .dispatcharr import Dispatcharr
from .livetv import LiveTv
from .stalls import PlaybackStalls, Stalls
from .reports import Reports
from .history import History
from .leaving import Leaving, LeavingError
from .wrapped import Wrapped
from .auth import _token
from . import streams

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("clipstream")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.jellyfin = httpx.AsyncClient(base_url=settings.jellyfin_url, timeout=20)
    # Live TV relay (signed links): a long read timeout, since a stream can pause while Dispatcharr fails over.
    app.state.relay = httpx.AsyncClient(timeout=httpx.Timeout(10, read=60), limits=httpx.Limits(max_connections=200))
    app.state.livetv = None
    app.state.stalls = None
    app.state.playback_stalls = PlaybackStalls()
    app.state.calendar = Calendar(settings) if settings.calendar_enabled else None
    app.state.upgrades = Upgrades(settings) if settings.calendar_enabled else None
    if app.state.upgrades:
        app.state.upgrades.start()
    app.state.auto_import = AutoImport(settings) if settings.auto_import_enabled else None
    if app.state.auto_import:
        app.state.auto_import.start()
    app.state.seerr = Seerr(settings) if settings.requests_enabled else None
    app.state.reports = Reports(settings.discord_report_webhook, settings.discord_report_mention,
                                settings.jellyfin_public_url, settings.reports_file)
    app.state.history = None
    app.state.wrapped = None
    if settings.history_enabled:
        app.state.history = History(settings.history_db, settings.jellyfin_url, settings.jellyfin_api_key)
        app.state.history.start()
        app.state.wrapped = Wrapped(app.state.history, settings.local_timezone, settings.wrapped_opens,
                                    settings.wrapped_preview)
    app.state.leaving = None
    if settings.leaving_enabled:
        app.state.leaving = Leaving(settings, app.state.history, app.state.seerr)
        app.state.leaving.start()
    dispatcharr = None
    if settings.livetv_enabled:
        dispatcharr = Dispatcharr(settings.dispatcharr_url, settings.dispatcharr_username, settings.dispatcharr_password)
        app.state.livetv = LiveTv(settings, dispatcharr, categories.load(settings.categories_file))
        app.state.stalls = Stalls(dispatcharr)
        await app.state.livetv.start()
    log.info("ready: livetv=%s calendar=%s requests=%s history=%s", settings.livetv_enabled, settings.calendar_enabled,
             settings.requests_enabled, settings.history_enabled)
    yield
    if app.state.leaving:
        await app.state.leaving.stop()
    if app.state.history:
        await app.state.history.stop()
    if app.state.auto_import:
        await app.state.auto_import.stop()
    if app.state.upgrades:
        await app.state.upgrades.stop()
    if app.state.seerr:
        await app.state.seerr.close()
    if app.state.livetv:
        await app.state.livetv.stop()
    if dispatcharr:
        await dispatcharr.close()
    await app.state.reports.close()
    await app.state.relay.aclose()
    await app.state.jellyfin.aclose()


app = FastAPI(title="ClipStream server", version=__version__, lifespan=lifespan)
# The web version of ClipStream runs on another origin. Every endpoint is authorized by the Jellyfin token in a header
# (no cookies), so any origin may call it: a page can only use a token it already has.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"],
                   allow_headers=["Authorization", "X-Emby-Token", "Content-Type"])


@app.middleware("http")
async def strip_prefix(request, call_next):
    """The app looks for this server at <Jellyfin address>/clipstream. Accept that prefix whether or not the
    reverse proxy strips it."""
    path = request.scope["path"]
    if path == PREFIX or path.startswith(PREFIX + "/"):
        request.scope["path"] = path[len(PREFIX):] or "/"
    return await call_next(request)


PREFIX = "/clipstream"


def _livetv() -> LiveTv:
    if app.state.livetv is None:
        raise HTTPException(404, "Live TV isn't set up on this server")
    return app.state.livetv


@app.get("/api/health")
async def health():
    """Unauthenticated, so the app can discover the server and which features it has."""
    lt = app.state.livetv
    cal = app.state.calendar
    if cal is not None and not cal.status:
        await cal.upcoming(1, 30)  # fill in each source's status on the first check
    return {
        "name": "clipstream-server", "version": __version__,
        "features": {"livetv": lt is not None, "calendar": cal is not None, "upgrades": app.state.upgrades is not None,
                     "requests": app.state.seerr is not None, "reports": True,
                     "playbackStalls": True, "wrapped": app.state.wrapped is not None,
                     "leaving": app.state.leaving is not None,
                     "autoImport": app.state.auto_import is not None},
        "history": app.state.history.counts() if app.state.history else None,
        "livetv": {"channels": len(lt.channels), "channelsAt": lt.channels_at, "guideAt": lt.guide_at,
                   "lineup": lt.lineup.status if lt.lineup else None} if lt else None,
        "calendar": cal.status if cal else None,
    }


@app.get("/api/me")
async def me(user: dict = Depends(current_user)):
    return user


@app.get("/api/livetv/categories")
async def livetv_categories(user: dict = Depends(current_user)):
    return _livetv().category_list()


@app.get("/api/livetv/channels")
async def livetv_channels(category: str | None = None, user: dict = Depends(current_user)):
    return _livetv().channels_in(category)


@app.get("/api/livetv/guide")
async def livetv_guide(
    channels: str | None = Query(default=None, description="Comma-separated channel ids; all when omitted"),
    hours: int = Query(default=6, ge=1, le=48),
    user: dict = Depends(current_user),
):
    ids = {int(x) for x in channels.split(",") if x.strip().isdigit()} if channels else None
    now = datetime.now(timezone.utc)
    return _livetv().guide(ids, now - timedelta(minutes=30), now + timedelta(hours=hours))


@app.post("/api/livetv/stalls")
async def livetv_stall(report: dict = Body(...), user: dict = Depends(current_user)):
    """The app reports a Live TV stall: buffering mid-stream (how long), or a stream that failed."""
    livetv = _livetv()
    channel = next((c for c in livetv.channels if c.get("id") == report.get("channelId")), None)
    provider_name = (channel.get("effective_name") or channel.get("name")) if channel else None
    app.state.stalls.add(report, user, provider_name)
    return {"ok": True}


@app.get("/api/livetv/stalls")
async def livetv_stalls(limit: int = Query(default=50, ge=1, le=500), user: dict = Depends(current_user)):
    """Recent stalls, newest first, each with Dispatcharr's events for that channel around it."""
    _livetv()
    return await app.state.stalls.recent(limit)


@app.post("/api/reports")
async def report_problem(request: Request, body: dict = Body(...), user: dict = Depends(current_user)):
    """A viewer reports a problem with an item, in their own words (body: itemId, kind, message, positionSeconds, app,
    device, playback). The item's file facts are looked up with the viewer's own sign-in."""
    reports: Reports = app.state.reports
    if not reports.allowed(user.get("id") or user.get("name") or "?"):
        raise HTTPException(429, "That's a lot of reports in an hour: try again later")
    item = None
    item_id = str(body.get("itemId") or "")
    token = _token(request.headers.get("authorization"), request.headers.get("x-emby-token"), None)
    if item_id.replace("-", "").isalnum() and token and user.get("id"):
        r = await app.state.jellyfin.get(f"/Users/{user['id']}/Items/{item_id}",
                                         headers={"Authorization": f'MediaBrowser Token="{token}"'})
        if r.is_success:
            item = r.json()
    report = await reports.add(reports.build(body, user, item))
    return {"ok": True, "id": report["id"], "notified": report.get("notified", False)}


@app.get("/api/reports")
async def list_reports(limit: int = Query(default=50, ge=1, le=500), user: dict = Depends(current_user)):
    """Recent problem reports, newest first (admins only)."""
    if not user.get("admin"):
        raise HTTPException(403, "Only admins can read reports")
    return app.state.reports.recent(limit)


@app.post("/api/playback/stalls")
async def playback_stall(report: dict = Body(...), user: dict = Depends(current_user)):
    """The app reports a movie or episode that sat buffering (kind "buffering", after it had started) or never started
    (kind "start"): how long, where, how it was playing (playMethod, quality, bitrate), and whether the viewer was
    offered a lower quality."""
    app.state.playback_stalls.add(report, user)
    return {"ok": True}


@app.get("/api/playback/stalls")
async def playback_stalls(limit: int = Query(default=50, ge=1, le=500), user: dict = Depends(current_user)):
    """Recent playback stalls, newest first (admins only: they name viewers and what they watched)."""
    if not user.get("admin"):
        raise HTTPException(403, "Only admins can read playback stalls")
    return app.state.playback_stalls.recent(limit)


def _wrapped() -> Wrapped:
    if app.state.wrapped is None:
        raise HTTPException(404, "Watch history isn't set up on this server")
    return app.state.wrapped


@app.get("/api/wrapped")
async def wrapped(preview: bool = False, user_id: str | None = Query(default=None, alias="user"),
                  user: dict = Depends(current_user)):
    """The caller's year in review: {available, year, opensAt, closesAt, seen, updatedAt, slides} (or available false
    with reason "not_open" / "not_enough"). Admins can open it before it opens (preview=true) and as anyone (user=)."""
    w = _wrapped()
    if (preview or user_id) and not user.get("admin"):
        raise HTTPException(403, "Only admins can preview the year in review")
    uid = user_id or user.get("id")
    if not uid:
        return {"available": False, "reason": "not_enough"}
    return await w.for_user(uid, preview=preview or bool(user_id))


@app.post("/api/wrapped/seen")
async def wrapped_seen(body: dict = Body(...), user: dict = Depends(current_user)):
    """The app showed the pop-up: state "opened" (viewed it) or "dismissed" (Not now). Either one stops the pop-up on
    every device; the review stays reachable from Settings."""
    w = _wrapped()
    state = body.get("state")
    if state not in ("opened", "dismissed") or not user.get("id"):
        raise HTTPException(400, "state is opened or dismissed")
    w.mark_seen(user["id"], int(body.get("year") or datetime.now().year), state)
    return {"ok": True}


def _leaving(admin: dict | None = None) -> Leaving:
    """Leaving soon; given a caller, only if they're an admin."""
    if app.state.leaving is None:
        raise HTTPException(404, "Leaving soon isn't set up on this server")
    if admin is not None and not admin.get("admin"):
        raise HTTPException(403, "Only admins can change the Leaving soon list")
    return app.state.leaving


async def _leaving_call(call):
    try:
        return await call
    except LeavingError as e:
        raise HTTPException(e.status, str(e))
    except httpx.HTTPError as e:
        log.warning("leaving soon: %s", e)
        raise HTTPException(502, "Jellyfin, Sonarr or Radarr didn't answer")


@app.get("/api/leaving")
async def leaving_list(request: Request, user: dict = Depends(current_user)):
    """Titles up for a vote (and those kept this round): only ones the caller can see in Jellyfin. Admins also get the
    ones whose time is up (state "expired")."""
    leaving = _leaving()
    now = time.time()
    rows = leaving.current(now, bool(user.get("admin")))
    if rows and user.get("id"):
        token = _token(request.headers.get("authorization"), request.headers.get("x-emby-token"),
                       request.query_params.get("api_key"))
        r = await app.state.jellyfin.get("/Items", params={"userId": user["id"], "Ids": ",".join(x["item_id"] for x in rows)},
                                         headers={"Authorization": f'MediaBrowser Token="{token}"'})
        if not r.is_success:
            raise HTTPException(502, "Jellyfin didn't answer")
        visible = {i["Id"] for i in r.json().get("Items") or []}
        rows = [x for x in rows if x["item_id"] in visible]
    return {"admin": bool(user.get("admin")), "items": [leaving.shape(x, now, user) for x in rows]}


@app.post("/api/leaving")
async def leaving_add(body: dict = Body(...), user: dict = Depends(current_user)):
    """Admins: put titles up for a vote ({"itemIds": [...], "days": 14 | 30 | 60})."""
    leaving = _leaving(user)
    now = time.time()
    rows = await _leaving_call(leaving.add([str(i) for i in body.get("itemIds") or []], body.get("days") or 30, now))
    return {"items": [leaving.shape(x, now, user) for x in rows]}


@app.get("/api/leaving/suggestions")
async def leaving_suggestions(user: dict = Depends(current_user)):
    """Admins: titles nobody has watched in a year, biggest first."""
    return {"items": await _leaving_call(_leaving(user).suggestions(time.time()))}


@app.post("/api/leaving/dismiss")
async def leaving_dismiss(body: dict = Body(...), user: dict = Depends(current_user)):
    """Admins: don't suggest this title for a year ({"itemId": ...})."""
    await _leaving_call(_leaving(user).dismiss(str(body.get("itemId") or ""), time.time()))
    return {"ok": True}


@app.post("/api/leaving/{id_}/{action}")
async def leaving_act(id_: str, action: str, request: Request, user: dict = Depends(current_user)):
    """keep (whoever can see the title; admins also after the time is up) and undo (whoever kept it). Admins: remove
    (off the list) and delete (files and all, once its time is up)."""
    now = time.time()
    if action in ("keep", "undo"):
        leaving = _leaving()
        if user.get("id") and id_ not in {i["id"] for i in (await leaving_list(request, user))["items"]}:
            raise HTTPException(404, "That title isn't up for a vote")
        return leaving.shape(await _leaving_call(getattr(leaving, action)(id_, user, now)), now, user)
    leaving = _leaving(user)
    if action == "remove":
        await _leaving_call(leaving.remove(id_, now))
        return {"ok": True}
    if action == "delete":
        if not user.get("id"):
            raise HTTPException(403, "Sign in as an admin user to delete (not with an API key)")
        return await _leaving_call(leaving.delete(id_, user, now))
    raise HTTPException(404)


@app.get("/api/livetv/stream/{uuid}")
async def livetv_stream(uuid: str, request: Request, exp: str | None = None, sig: str | None = None):
    """A channel's stream, for links handed out in the channel list. The signature stands in for the Jellyfin sign-in
    (players can't send headers), and it expires."""
    _livetv()
    secret = streams.secret_from(settings.dispatcharr_password, settings.stream_secret)
    if not settings.stream_public_url or not streams.valid(secret, uuid, exp, sig):
        raise HTTPException(403, "This Live TV link has expired; reopen the channel")
    return await streams.relay(request, app.state.relay, settings.dispatcharr_url, uuid)


@app.get("/api/livetv/logo/{logo_id}")
async def livetv_logo(logo_id: int):
    # Unauthenticated: image loaders don't carry the sign-in, and logos aren't sensitive.
    hit = await _livetv().logo(logo_id)
    if not hit:
        raise HTTPException(404)
    body, content_type = hit
    return Response(body, media_type=content_type, headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/calendar")
async def calendar(
    days_back: int = Query(default=1, ge=0, le=30),
    days_ahead: int = Query(default=30, ge=1, le=120),
    user: dict = Depends(current_user),
):
    if app.state.calendar is None:
        raise HTTPException(404, "The calendar isn't set up on this server")
    return await app.state.calendar.upcoming(days_back, days_ahead)


@app.get("/api/library/upgrades")
async def library_upgrades(user: dict = Depends(current_user)):
    """Movies (TMDB ids) and episodes (TVDB ids, or series:season:episode) whose recent imports only upgraded a file
    that was already there, so the app can keep them out of Recently Added."""
    if app.state.upgrades is None:
        raise HTTPException(404, "Sonarr/Radarr aren't set up on this server")
    return await app.state.upgrades.get()


async def _seerr(user: dict) -> tuple[Seerr, int]:
    """Jellyseerr and the caller's account there."""
    seerr: Seerr | None = app.state.seerr
    if seerr is None:
        raise HTTPException(404, "Requests aren't set up on this server")
    try:
        return seerr, await seerr.user_id(user.get("id"))
    except RequestError as e:
        raise HTTPException(e.status if e.status in (403, 404) else 502, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Jellyseerr didn't answer: {e}")


async def _relay(call):
    try:
        return await call
    except RequestError as e:
        raise HTTPException(e.status if 400 <= e.status < 500 else 502, str(e))
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Jellyseerr didn't answer: {e}")


@app.get("/api/requests/mine")
async def requests_mine(user: dict = Depends(current_user)):
    """The caller's requests, newest first, each with requestStatus (pending, approved, downloading, partial,
    available, declined, failed)."""
    seerr, uid = await _seerr(user)
    return await _relay(seerr.my_requests(uid))


@app.get("/api/requests/discover/{kind}")
async def requests_discover(kind: str, user: dict = Depends(current_user)):
    if kind not in ("trending", "movies", "tv", "upcoming"):
        raise HTTPException(404)
    seerr, uid = await _seerr(user)
    return await _relay(seerr.discover(uid, kind))


@app.get("/api/requests/search")
async def requests_search(q: str = Query(min_length=1), user: dict = Depends(current_user)):
    seerr, uid = await _seerr(user)
    return await _relay(seerr.search(uid, q))


@app.get("/api/requests/{media_type}/{tmdb_id}")
async def requests_title(media_type: str, tmdb_id: int, user: dict = Depends(current_user)):
    """One title; a show lists its seasons with each one's status, so the app can offer what's left."""
    if media_type not in ("movie", "tv"):
        raise HTTPException(404)
    seerr, uid = await _seerr(user)
    return await _relay(seerr.title(uid, media_type, tmdb_id))


@app.post("/api/requests/{media_type}/{tmdb_id}")
async def requests_create(media_type: str, tmdb_id: int, seasons: list[int] | None = Body(default=None, embed=True),
                          user: dict = Depends(current_user)):
    """Request a movie, or a show's `seasons` (all of them when left out), as the caller."""
    if media_type not in ("movie", "tv"):
        raise HTTPException(404)
    seerr, uid = await _seerr(user)
    return await _relay(seerr.request(uid, media_type, tmdb_id, seasons))
