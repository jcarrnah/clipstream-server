# clipstream-server

The companion service for the [ClipStream](https://github.com/jcarrnah) Android TV app. It gives everyone who can
sign in to your Jellyfin server:

- **Live TV** from [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr): categories, channels with what's on
  now and next, the guide, and event channels (game and fight slots) with parsed start times and live/upcoming
  status. Favorite teams sort to the top.
- **A release calendar** that merges Sonarr episodes and Radarr theater, digital and Blu-ray dates.

Nobody needs a Dispatcharr, Sonarr or Radarr account. The app sends the Jellyfin sign-in it already has, and
this service asks Jellyfin who it belongs to. The service account and API keys stay on the server.
Streams play straight from Dispatcharr, so your provider only ever sees your server.

## Setup

**[docs/SETUP.md](docs/SETUP.md)** walks through everything: Dispatcharr (source, guide, channels, the service
account), running this container (Docker Compose or Unraid), the reverse proxy path the app looks for, checking it
works, categories, event channels and the calendar.

Short version: run `ghcr.io/jcarrnah/clipstream-server:latest` (port 8787) with the settings from
[`.env.example`](.env.example), route `/clipstream` on your Jellyfin site to it, and open
`https://<your-jellyfin>/clipstream/api/health`.

## API

All endpoints except `/api/health` and logos need a Jellyfin token: an `Authorization: MediaBrowser Token="..."`
header, an `X-Emby-Token` header, or `?api_key=`.

| Endpoint | |
|---|---|
| `GET /api/health` | Features and status (no auth) |
| `GET /api/livetv/categories` | Categories with channel and live-event counts |
| `GET /api/livetv/channels?category=baseball` | Channels in a category, best first; ended events are dropped |
| `GET /api/library/upgrades` | Movies (TMDB ids) and episodes (TVDB ids) whose recent Sonarr/Radarr imports were only quality upgrades, so the app keeps them out of Recently Added |
| `GET /api/livetv/guide?channels=1,2&hours=6` | Guide programs per channel id; channels without listings get filler (an event slot's event, or hourly blocks with the channel name, `placeholder: true`) |
| `GET /api/livetv/logo/{id}` | Channel logo (cached) |
| `GET /api/calendar?days_back=1&days_ahead=30` | Upcoming episodes and movie releases |
| `GET /api/requests/mine` | The caller's Jellyseerr requests with their status (pending, approved, downloading, partial, available, declined, failed) |
| `GET /api/requests/discover/{trending,movies,tv,upcoming}`, `GET /api/requests/search?q=` | Titles to request, each with what the library already has |
| `GET /api/requests/{movie,tv}/{tmdbId}` | One title; a show lists its seasons and each one's state |
| `POST /api/requests/{movie,tv}/{tmdbId}` | Request it as the caller (`{"seasons": [1, 2]}` for some of a show's seasons) |
| `GET /api/wrapped` | The caller's year in review: `available`, `year`, `opensAt`, `closesAt`, `seen`, `slides` (or `available: false` with `reason` `not_open` / `not_enough`). Admins: `?preview=true`, `?user=<id>` |
| `POST /api/wrapped/seen` | `{"year": 2026, "state": "opened" \| "dismissed"}`: the pop-up was answered (on any device) |

Each year-in-review slide has an `id` and any of `kicker`, `value` + `unit` (the big number), `title`, `caption`,
`items` (`label`, `value`, optional `share` 0-1), `posterId` and `backdropId` (Jellyfin item ids). The server writes
the words; the apps lay out whatever fields are there.

## Leaving soon

On when the watch history (`JELLYFIN_API_KEY` + `HISTORY_DB`) and Sonarr or Radarr are set; `LEAVING_SOON=false` turns it
off. Admins put titles up for a vote; one vote, or watching it for five minutes, keeps a title for a year. Nothing is
deleted by itself: once the time is up an admin deletes it (through Sonarr/Radarr, files included) or keeps it.

| Endpoint | |
|---|---|
| `GET /api/leaving` | Titles up for a vote or kept this round, as far as the caller can see them in Jellyfin |
| `POST /api/leaving/{id}/keep`, `.../undo` | Keep a title; take your own vote back |
| `GET /api/leaving/suggestions` | Admins: not watched in a year, biggest first (no favorites or Watch later titles) |
| `POST /api/leaving` | Admins: `{"itemIds": [...], "days": 14 \| 30 \| 60}` |
| `POST /api/leaving/dismiss` | Admins: `{"itemId": ...}` isn't suggested for a year |
| `POST /api/leaving/{id}/remove`, `.../delete` | Admins: take it off the list; delete it once its time is up |

`DISCORD_LEAVING_WEBHOOK` (optional) posts each round to a channel, edits the list as votes come in, reminds three days
before the end and posts the result. `CLIPSTREAM_WEB_URL` is where it links (default `https://watch.clipp-y.com`).

## Stuck Sonarr imports

`SONARR_AUTO_IMPORT=true` (off by default) finishes downloads that sit in Sonarr's queue only because it couldn't read
the name, like `Kingdom S4 - 04` or a release named with two titles. Every 5 minutes it imports a download that has waited
10 minutes, was grabbed for one episode, holds one video file, names only that show and that episode, and that Sonarr has
no other objection to. Packs, non-upgrades and anything unclear stay in the queue; the log says why. It never deletes.

## Categories

The defaults are in [`app/categories.py`](app/categories.py). A channel appears in every category whose rule
matches: its Dispatcharr group, or a name pattern. That's how MSG lands in both Basketball and Hockey, and ESPN
in News & TV. Each category can list favorite `teams`. To customize, copy the list to a JSON file and set
`CATEGORIES_FILE`.

## Dispatcharr notes

Dispatcharr quirks found along the way:
- One auto-sync rule per provider group, so this service does the multi-category mapping.
- Several rules feeding one group need "next available" numbering; fixed ranges leave channels unnumbered.
- `/proxy/ts/stream/<uuid>` plays without authentication. With `STREAM_PUBLIC_URL` set, apps get signed, expiring
  links to this server, which relays the stream (`app/streams.py`), and `/proxy/` can be closed to the internet.

## Development

```
python -m venv .venv && .venv/Scripts/pip install -r requirements.txt pytest
.venv/Scripts/python -m pytest -q
JELLYFIN_URL=... DISPATCHARR_URL=... .venv/Scripts/python -m uvicorn app.main:app --port 8787
```

License: GPL-3.0, same as the app.
