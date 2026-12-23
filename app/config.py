"""Settings, all from environment variables (see .env.example)."""
import os
from dataclasses import dataclass, field


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name, default)
    return value.strip().rstrip("/") if isinstance(value, str) else value


@dataclass(frozen=True)
class Settings:
    # Jellyfin: every request is authorized by asking Jellyfin who the caller's token belongs to.
    jellyfin_url: str = field(default_factory=lambda: _env("JELLYFIN_URL", "http://jellyfin:8096"))

    # Dispatcharr: a service account reads channels and the guide. `public_url` is what TVs use to play streams.
    dispatcharr_url: str | None = field(default_factory=lambda: _env("DISPATCHARR_URL"))
    dispatcharr_public_url: str | None = field(default_factory=lambda: _env("DISPATCHARR_PUBLIC_URL") or _env("DISPATCHARR_URL"))
    dispatcharr_username: str | None = field(default_factory=lambda: _env("DISPATCHARR_USERNAME"))
    # Signed stream links (app/streams.py): this server's address for players, on a DNS-only hostname (not through
    # Cloudflare), e.g. https://live.example.com. Unset: players get Dispatcharr's own links as before.
    stream_public_url: str | None = field(default_factory=lambda: _env("STREAM_PUBLIC_URL"))
    # Optional; by default the signing key comes from DISPATCHARR_PASSWORD.
    stream_secret: str | None = field(default_factory=lambda: os.environ.get("STREAM_SECRET"))
    dispatcharr_password: str | None = field(default_factory=lambda: os.environ.get("DISPATCHARR_PASSWORD"))
    # Channel upkeep after each refresh (app/lineup.py): backup streams from the other IPTV accounts, duplicates
    # hidden, pinned channel numbers kept in order. This changes channels, so the Dispatcharr user needs the Admin
    # level. DISPATCHARR_BACKUP_STREAMS is the older name.
    dispatcharr_manage_channels: bool = field(
        default_factory=lambda: (_env("DISPATCHARR_MANAGE_CHANNELS") or _env("DISPATCHARR_BACKUP_STREAMS") or "").lower()
        in ("1", "true", "yes"))

    # Calendar sources (optional; each one that's configured is merged in).
    sonarr_url: str | None = field(default_factory=lambda: _env("SONARR_URL"))
    sonarr_api_key: str | None = field(default_factory=lambda: _env("SONARR_API_KEY"))
    radarr_url: str | None = field(default_factory=lambda: _env("RADARR_URL"))
    radarr_api_key: str | None = field(default_factory=lambda: _env("RADARR_API_KEY"))

    # Finish Sonarr imports that only wait for a click (app/autoimport.py). Changes the library, so it's opt-in.
    sonarr_auto_import: bool = field(
        default_factory=lambda: (_env("SONARR_AUTO_IMPORT") or "").lower() in ("1", "true", "yes"))

    # Requests (optional): Jellyseerr / Seerr, acting as each signed-in Jellyfin user with the admin API key.
    seerr_url: str | None = field(default_factory=lambda: _env("SEERR_URL") or _env("JELLYSEERR_URL"))
    seerr_api_key: str | None = field(default_factory=lambda: _env("SEERR_API_KEY") or _env("JELLYSEERR_API_KEY"))

    # Problem reports from the apps (app/reports.py): a Discord webhook to post them to, who to ping there (e.g.
    # "<@123456789012345678>"), Jellyfin's public address for links, and an optional file that keeps them across
    # restarts (on a mapped volume).
    discord_report_webhook: str | None = field(default_factory=lambda: _env("DISCORD_REPORT_WEBHOOK"))
    discord_report_mention: str | None = field(default_factory=lambda: _env("DISCORD_REPORT_MENTION"))
    jellyfin_public_url: str | None = field(default_factory=lambda: _env("JELLYFIN_PUBLIC_URL"))
    reports_file: str | None = field(default_factory=lambda: _env("REPORTS_FILE"))

    # Watch history and the year in review (app/history.py, app/wrapped.py): a Jellyfin API key (Dashboard > API Keys)
    # to read the activity log and the active sessions, and a database file on a mapped volume (e.g.
    # /config/history.sqlite) that keeps every play past Jellyfin's own log and file replacements.
    jellyfin_api_key: str | None = field(default_factory=lambda: os.environ.get("JELLYFIN_API_KEY"))
    history_db: str | None = field(default_factory=lambda: _env("HISTORY_DB"))
    # The year in review opens on this day (MM-DD, local time) and closes when the year ends. WRAPPED_PREVIEW=true
    # opens it for everyone now (testing); admins can always open it with ?preview=true.
    wrapped_opens: str = field(default_factory=lambda: _env("WRAPPED_OPENS", "12-01"))
    wrapped_preview: bool = field(default_factory=lambda: (_env("WRAPPED_PREVIEW") or "").lower() in ("1", "true", "yes"))

    # Leaving soon (app/leaving.py): on with the watch history plus Sonarr or Radarr; LEAVING_SOON=false turns it off.
    # The Discord webhook (optional) gets the list, and CLIPSTREAM_WEB_URL is where its title links to.
    leaving_soon: bool = field(default_factory=lambda: (_env("LEAVING_SOON") or "true").lower() in ("1", "true", "yes"))
    discord_leaving_webhook: str | None = field(default_factory=lambda: _env("DISCORD_LEAVING_WEBHOOK"))
    web_url: str | None = field(default_factory=lambda: _env("CLIPSTREAM_WEB_URL", "https://watch.clipp-y.com"))

    # Where listings without an explicit zone (e.g. "7pm Devils at Rangers") are assumed to be.
    local_timezone: str = field(default_factory=lambda: _env("LOCAL_TIMEZONE", "America/New_York"))

    # Optional JSON file overriding the built-in category rules (see app/categories.py).
    categories_file: str | None = field(default_factory=lambda: _env("CATEGORIES_FILE"))

    # Event slots show from this long before the real start until this long after the final (app/scores.py: ESPN's
    # scoreboards for the major leagues; others use the provider's times). SCOREBOARD=false uses provider times only.
    event_pregame_minutes: int = field(default_factory=lambda: int(_env("EVENT_PREGAME_MINUTES", "30")))
    event_postgame_minutes: int = field(default_factory=lambda: int(_env("EVENT_POSTGAME_MINUTES", "30")))
    scoreboard: bool = field(default_factory=lambda: (_env("SCOREBOARD") or "true").lower() not in ("0", "false", "no"))

    channel_refresh_seconds: int = field(default_factory=lambda: int(_env("CHANNEL_REFRESH_SECONDS", "120")))
    guide_refresh_seconds: int = field(default_factory=lambda: int(_env("GUIDE_REFRESH_SECONDS", "300")))
    guide_hours_ahead: int = field(default_factory=lambda: int(_env("GUIDE_HOURS_AHEAD", "24")))

    @property
    def livetv_enabled(self) -> bool:
        return bool(self.dispatcharr_url and self.dispatcharr_username and self.dispatcharr_password)

    @property
    def auto_import_enabled(self) -> bool:
        return bool(self.sonarr_auto_import and self.sonarr_url and self.sonarr_api_key)

    @property
    def requests_enabled(self) -> bool:
        return bool(self.seerr_url and self.seerr_api_key)

    @property
    def history_enabled(self) -> bool:
        return bool(self.jellyfin_api_key and self.history_db)

    @property
    def leaving_enabled(self) -> bool:
        return self.leaving_soon and self.history_enabled and self.calendar_enabled

    @property
    def calendar_enabled(self) -> bool:
        return bool((self.sonarr_url and self.sonarr_api_key) or (self.radarr_url and self.radarr_api_key))


settings = Settings()
