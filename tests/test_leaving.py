import asyncio
from types import SimpleNamespace

import pytest

from app.history import SCHEMA as HISTORY_SCHEMA
from app.leaving import DAY, PROTECT, Leaving, LeavingError, days_left, discord_list, item_key, suggest

NOW = 1_800_000_000.0
SAM = {"id": "u1", "name": "sam", "admin": False}
BOSS = {"id": "u2", "name": "boss", "admin": True}


def movie(id_, tmdb, name, **extra):
    return {"Id": id_, "Type": "Movie", "Name": name, "ProductionYear": 2001, "ProviderIds": {"Tmdb": str(tmdb)}, **extra}


def title(key, size, added=NOW - 400 * DAY, arr_id=7):
    return {"key": key, "arrId": arr_id, "title": key, "year": 2001, "tmdbId": 5, "size": size, "added": added, "aired": None,
            "seasons": None, "poster": "https://image/p.jpg"}


class Fake(Leaving):
    """No network: the library, Radarr/Sonarr and Discord are lists."""

    def __init__(self, tmp_path, webhook=None):
        async def users():
            return {"u1": "sam", "u2": "boss"}
        settings = SimpleNamespace(history_db=str(tmp_path / "h.sqlite"), discord_leaving_webhook=webhook, web_url="https://web")
        super().__init__(settings, SimpleNamespace(users=users))
        self.db.executescript(HISTORY_SCHEMA)
        self.items = {"movie:1": movie("a1", 1, "Night Ferry"), "movie:2": movie("a2", 2, "Route Nine")}
        self.arr = {"movie:1": title("movie:1", 50), "movie:2": title("movie:2", 90)}
        self.calls, self.sent = [], []

    async def _library(self):
        return self.items

    async def _titles(self):
        return self.arr

    async def _wanted_ids(self):
        return set()

    async def _marked_played(self):
        return {}

    async def _arr(self, kind, method="GET", path="", **params):
        self.calls.append((kind, method, path, params))

    async def _send(self, method, url, what, **kwargs):
        self.sent.append((method, what, kwargs["json"]))
        return SimpleNamespace(json=lambda: {"id": "m1"})

    def play(self, item_id, seconds, at, user="u1"):
        self.db.execute("INSERT INTO segments (user_id, item_id, started_at, last_at, seconds) VALUES (?, ?, ?, ?, ?)",
                        (user, item_id, at, at + seconds, seconds))
        self.db.commit()


def run(coro):
    return asyncio.run(coro)


def test_keys_and_days():
    assert item_key(movie("a", 603, "x")) == "movie:603"
    assert item_key({"Type": "Series", "ProviderIds": {"Tvdb": "9", "Tmdb": "4"}}) == "tv:9"
    assert item_key({"Type": "Movie", "ProviderIds": {}}) is None
    assert days_left(NOW + 1, NOW) == 1 and days_left(NOW + 3 * DAY, NOW) == 3 and days_left(NOW - 5, NOW) == 0


def test_suggest():
    items = {f"movie:{i}": movie(f"a{i}", i, n) for i, n in enumerate(("Old", "Seen", "New", "Fav", "Replaced", "Stale", "NoFile"))}
    titles = {k: title(k, 10 + i) for i, k in enumerate(items)}
    titles["movie:2"]["added"] = NOW - 10 * DAY
    titles["movie:6"]["size"] = 0
    played = {"a1": NOW - 20 * DAY, "name:replaced": NOW - 30 * DAY, "a5": NOW - 500 * DAY}
    got = suggest(titles, items, played, {"movie:3"}, NOW)
    assert [s["title"] for s in got] == ["Stale", "Old"]  # biggest first
    assert got[0]["lastWatchedAt"] == NOW - 500 * DAY and got[1]["lastWatchedAt"] is None


def test_a_show_with_new_episodes_is_not_suggested():
    show = {"Id": "s", "Type": "Series", "Name": "Show", "ProviderIds": {"Tvdb": "9"}}
    old = title("tv:9", 10)
    assert suggest({"tv:9": {**old, "aired": NOW - 900 * DAY}}, {"tv:9": show}, {}, set(), NOW)
    assert not suggest({"tv:9": {**old, "aired": NOW - 60 * DAY}}, {"tv:9": show}, {}, set(), NOW)


def test_vote_undo_and_protection(tmp_path):
    async def go():
        lv = Fake(tmp_path)
        assert [s["itemId"] for s in await lv.suggestions(NOW)] == ["a2", "a1"]
        one, two = await lv.add(["a1", "a2"], 30, NOW)
        assert await lv.suggestions(NOW) == []
        with pytest.raises(LeavingError):
            await lv.add(["a1"], 30, NOW)  # already listed
        kept = await lv.keep(one["id"], SAM, NOW + DAY)
        assert kept["state"] == "kept" and kept["kept_by"] == "sam"
        assert lv.shape(kept, NOW, SAM)["mine"] and not lv.shape(kept, NOW, BOSS)["mine"]
        with pytest.raises(LeavingError):
            await lv.undo(one["id"], BOSS, NOW + DAY)
        assert (await lv.undo(one["id"], SAM, NOW + DAY))["state"] == "voting"
        await lv.keep(one["id"], SAM, NOW + DAY)
        await lv.remove(two["id"], NOW + DAY)
        assert [s["itemId"] for s in await lv.suggestions(NOW + DAY)] == ["a2"]  # a1 is safe for a year
        later = NOW + DAY + PROTECT + 1
        assert {s["itemId"] for s in await lv.suggestions(later)} == {"a1", "a2"}
        await lv.dismiss("a2", later)
        assert [s["itemId"] for s in await lv.suggestions(later)] == ["a1"]
        await lv.stop()
    run(go())


def test_time_up_then_delete(tmp_path):
    async def go():
        lv = Fake(tmp_path)
        one, two = await lv.add(["a1", "a2"], 14, NOW)
        with pytest.raises(LeavingError):
            await lv.delete(one["id"], BOSS, NOW + DAY)  # the vote is still on
        end = NOW + 14 * DAY + 1
        await lv.step(end)
        assert lv.current(end) == [] and len(lv.current(end, admin=True)) == 2
        assert lv.calls == []  # nothing is deleted by itself
        with pytest.raises(LeavingError):
            await lv.keep(one["id"], SAM, end)  # too late for viewers
        assert (await lv.keep(two["id"], BOSS, end))["state"] == "kept"  # "keep anyway"
        await lv.delete(one["id"], BOSS, end)
        assert lv.calls == [("movie", "DELETE", "/7", {"deleteFiles": "true", "addImportExclusion": "false"})]
        assert lv.row(one["id"])["state"] == "deleted"
        with pytest.raises(LeavingError):
            await lv.delete(one["id"], BOSS, end)
        await lv.stop()
    run(go())


def test_watching_keeps_it(tmp_path):
    async def go():
        lv = Fake(tmp_path)
        one, two = await lv.add(["a1", "a2"], 14, NOW)
        lv.play("a1", 60, NOW + DAY)            # just a look
        lv.play("a2", 4000, NOW - DAY)          # before it was listed
        await lv.step(NOW + DAY)
        assert {r["state"] for r in lv.rows()} == {"voting"}
        lv.play("a1", 400, NOW + 2 * DAY)
        await lv.step(NOW + 3 * DAY)
        assert lv.row(one["id"])["kept_by"] == "sam" and lv.row(one["id"])["kept_how"] == "watch"
        # Watched after the time was up: the delete finds out and refuses.
        end = NOW + 14 * DAY + 1
        await lv.step(end)
        lv.play("a2", 400, end + 1, "u2")
        with pytest.raises(LeavingError):
            await lv.delete(two["id"], BOSS, end + 500)
        assert lv.calls == [] and lv.row(two["id"])["state"] == "kept"
        await lv.stop()
    run(go())


def test_replaced_file_keeps_its_vote(tmp_path):
    async def go():
        lv = Fake(tmp_path)
        (one,) = await lv.add(["a1"], 14, NOW)
        lv.items = {"movie:1": movie("new", 1, "Night Ferry")}
        await lv.step(NOW + DAY)
        assert lv.row(one["id"])["item_id"] == "new"
        await lv.stop()
    run(go())


def test_discord_messages(tmp_path):
    async def go():
        lv = Fake(tmp_path, "https://discord.com/api/webhooks/123456/abcdefghijklmnopqrstuvwxyz")
        one, _ = await lv.add(["a1", "a2"], 14, NOW)
        await asyncio.sleep(0.01)
        await lv.keep(one["id"], SAM, NOW + DAY)
        await asyncio.sleep(0.01)
        assert [s[:2] for s in lv.sent] == [("POST", "list"), ("PATCH", "list")]
        assert "kept by sam" in lv.sent[1][2]["embeds"][0]["description"]
        await lv.step(NOW + 12 * DAY)
        await lv.step(NOW + 12 * DAY + 600)  # once
        assert [s[1] for s in lv.sent[2:]] == ["reminder"]
        assert "Night Ferry" not in str(lv.sent[2][2])
        await lv.step(NOW + 15 * DAY)
        assert [s[1] for s in lv.sent[3:]] == ["result", "list"]
        await lv.stop()
    run(go())


def test_discord_limits_and_markdown():
    row = {"title": "A*B @everyone " + "x" * 80, "year": 2001, "size": 5 * 1024 ** 3, "poster": "https://p", "state": "voting",
           "ends_at": NOW, "kept_by": None, "kept_how": None}
    msg = discord_list([row] * 60, None)
    assert len(msg["embeds"]) == 10
    assert sum(len(e.get("title", "")) + len(e.get("description", "")) for e in msg["embeds"]) < 6000
    assert "and " in msg["embeds"][0]["description"].splitlines()[-1]
    assert "A\\*B \\@everyone" in msg["embeds"][1]["title"] and msg["allowed_mentions"] == {"parse": []}
