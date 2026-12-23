import asyncio
import json

import httpx
import pytest

from app.autoimport import MAX_TRIES, SETTLE_SECONDS, AutoImport, is_show, names_episode, objections, read_name

SHIELD = {"id": 474, "title": "The Rising of the Shield Hero", "alternateTitles": [
    {"title": "Tate no Yuusha no Nariagari"}, {"title": "Tate no Yuusha no Nariagari S2"}]}
KINGDOM = {"id": 471, "title": "Kingdom (2012)", "alternateTitles": [{"title": "Kingdom"}, {"title": "Kingdom S4"}]}
SHIELD_NAME = ("The.Rising.of.the.Shield.Hero.Tate.no.Yuusha.no.Nariagari.S02E11v3.2021.1080p.WEB-DL.AVC.AAC.2.0."
               "Dual.Audio.-ZR")
KINGDOM_NAME = "Kingdom S4 - 04 - 1080p WEB H.264 -NanDesuKa (B-Global).mkv [00077ca8]"


def ep(season, number, absolute=None, id_=1):
    return {"id": id_, "seasonNumber": season, "episodeNumber": number, "absoluteEpisodeNumber": absolute}


@pytest.mark.parametrize("name, expected", [
    (SHIELD_NAME, ("The Rising of the Shield Hero Tate no Yuusha no Nariagari", 2, 11)),
    (KINGDOM_NAME, ("Kingdom S4", 4, 4)),
    ("[Erai-raws] Black Clover 2nd Season - 12 [1080p CR WEB-DL AVC AAC][MultiSub][35286525]",
     ("Black Clover 2nd Season", 2, 12)),
    ("[Group] Some Show - 182v2 (1080p).mkv", ("Some Show", None, 182)),
    ("Show.S01E01-E03.1080p", None),
    ("Show.S01E01E02.1080p", None),
    ("Show S01E01-02 1080p", None),
    ("[Group] Some Show - 01-12 [1080p]", None),
    ("[Yellow-Flash] Kingdom S3 (2020) (10bit, BD1080p, AAC-AAC Dual Audio)", None),
    ("Show.S03.1080p.WEB-DL", None),
    ("nced01_remux.mkv", None),
])
def test_read_name(name, expected):
    assert read_name(name) == expected


def test_read_name_keeps_a_resolution_out_of_the_range_check():
    assert read_name("Show.S01E05-1080p.WEB")[1:] == (1, 5)
    assert read_name("Show S01E05 1080p WEB")[1:] == (1, 5)


def test_is_show_takes_only_its_own_titles():
    titles = ["The Rising of the Shield Hero", "Tate no Yuusha no Nariagari", "Kingdom"]
    assert is_show("The Rising of the Shield Hero Tate no Yuusha no Nariagari", titles)
    assert is_show("Kingdom S4", titles)
    assert is_show("Kingdom 2012", titles)
    assert not is_show("Kingdom of Heaven", titles)
    assert not is_show("The Last Kingdom", titles)
    assert not is_show("", titles)


def test_numbers_have_to_be_the_grabbed_episode():
    assert names_episode(("x", 2, 12), ep(2, 12, 182))
    assert not names_episode(("x", 1, 12), ep(2, 12, 182))
    assert names_episode(("x", None, 182), ep(2, 12, 182))
    assert not names_episode(("x", None, 12), ep(2, 12, 182))
    assert names_episode(("x", 4, 4), {**ep(5, 1), "sceneSeasonNumber": 4, "sceneEpisodeNumber": 4})


def test_objections_ignores_only_the_misread_name():
    assert objections([{"reason": "Single episode file contains all episodes in seasons. Review file name or manually import"},
                       {"reason": "Episodes 4x01, 4x02 were unexpected considering the Kingdom S4 folder name"}]) == []
    for reason in ("Not a Custom Format upgrade for existing episode file(s).", "Sample",
                   "Episode 4x04 was not found in the grabbed release: Kingdom"):
        assert objections([{"reason": reason}]) == [reason]


class Sonarr:
    def __init__(self, series, title, episode, files=None, rejections=(), records=1):
        self.series, self.commands = series, []
        self.queue = [{"downloadId": "d1", "title": title, "status": "completed", "trackedDownloadState": "importBlocked",
                       "seriesId": series["id"], "episode": {**episode, "id": episode["id"] + i}} for i in range(records)]
        self.files = files if files is not None else [{"id": 9, "path": f"/data/{title}/{title}.mkv", "quality": {"q": 1},
                                                       "languages": [{"id": 8}], "releaseGroup": "ZR"}]
        self.episode, self.rejections = episode, [{"reason": r} for r in rejections]

    def __call__(self, request):
        path = request.url.path.removeprefix("/api/v3/")
        if path == "queue":
            return httpx.Response(200, json={"records": self.queue})
        if path.startswith("series/"):
            return httpx.Response(200, json=self.series)
        if path == "manualimport" and request.method == "GET":
            return httpx.Response(200, json=self.files)
        body = json.loads(request.content)
        if path == "manualimport":
            return httpx.Response(200, json=[{"episodes": [{"id": i} for i in body[0]["episodeIds"]],
                                              "rejections": self.rejections}])
        assert path == "command"
        self.commands.append(body)
        return httpx.Response(201, json={"id": 1})


def run(sonarr, times=(0, SETTLE_SECONDS)):
    async def go():
        async with httpx.AsyncClient(base_url="http://sonarr", transport=httpx.MockTransport(sonarr)) as client:
            auto = AutoImport(None, client)
            for t in times:
                await auto.check(now=t)
    asyncio.run(go())
    return sonarr.commands


def test_imports_what_is_clear():
    commands = run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 11, id_=43139)))
    assert len(commands) == 1
    file = commands[0]["files"][0]
    assert commands[0]["name"] == "ManualImport"
    assert (file["seriesId"], file["episodeIds"], file["downloadId"]) == (474, [43139], "d1")
    assert run(Sonarr(KINGDOM, KINGDOM_NAME, ep(4, 4, 107),
                      rejections=["Single episode file contains all episodes in seasons. Review file name"]))


def test_waits_for_sonarr_and_gives_up():
    assert run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 11)), times=(0, SETTLE_SECONDS - 1)) == []
    many = tuple(SETTLE_SECONDS * i for i in range(10))
    assert len(run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 11)), times=many)) == MAX_TRIES


def test_leaves_the_rest_alone():
    assert run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 12))) == []  # another episode
    assert run(Sonarr(KINGDOM, SHIELD_NAME, ep(2, 11))) == []  # another show
    assert run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 11), rejections=["Not a Custom Format upgrade"])) == []
    assert run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 11), files=[{"path": "/a.mkv"}, {"path": "/b.mkv"}])) == []
    assert run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 11), files=[])) == []
    assert run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 11), records=2)) == []  # a pack
    assert run(Sonarr(SHIELD, SHIELD_NAME, ep(2, 11), files=[{"path": "/x/Show.S02E10.mkv"}])) == []
    importing = Sonarr(SHIELD, SHIELD_NAME, ep(2, 11))
    importing.queue[0]["trackedDownloadState"] = "importing"
    assert run(importing) == []
