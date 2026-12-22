"""Tests against a small synthetic index (no real subtitle data needed).

  pip install -r server/requirements.txt pytest httpx && pytest
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

SCHEMA = """
create table meta(k text primary key, v text);
create table movies(
  id integer primary key, tmdb_id integer, imdb_id text, title text, year integer, runtime_min integer,
  path text, plex_rating_key text, plex_duration_ms integer,
  sub_source text, sub_path text, sub_mtime real, sub_hi integer, cue_count integer, status text, updated_at text);
create table cues(id integer primary key, movie_id integer not null, idx integer not null,
  start_ms integer not null, end_ms integer not null, text text not null);
create index cues_movie on cues(movie_id, start_ms);
create virtual table cues_fts using fts5(text, content='cues', content_rowid='id', tokenize="unicode61 remove_diacritics 2");
create trigger cues_ai after insert on cues begin insert into cues_fts(rowid, text) values (new.id, new.text); end;
"""
HARBOR = [
    "The lighthouse keeper never answered the radio that winter.",
    "We rowed out past the breakwater with a lantern and a thermos.",
    "Margaret counted eleven gulls on the railing before the fog came in.",
    "Somebody had painted the door a ridiculous shade of orange.",
    "He kept a ledger of every ship that failed to return.",
    "The kettle whistled and nobody moved to take it off the stove.",
]
ORCHARD = [
    "Grandfather grafted the pear trees the spring before the flood.",
    "You cannot hurry cider, the old woman told the inspector.",
    "The tractor coughed twice and died beside the irrigation ditch.",
    "Somebody had painted the barn a sensible shade of green.",
    "They buried the time capsule under the crooked apple tree.",
    "Wasps had hollowed out every windfall in the lower field.",
]


@pytest.fixture(scope="session")
def db_path(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("idx") / "subs.db")
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    db.execute("insert into meta values('plex_machine_id', 'machine123')")
    db.execute("insert into meta values('built_at', '2026-01-01 00:00:00')")
    for mid, title, lines, key in ((1, "Harbor Lights", HARBOR, "501"), (2, "The Orchard", ORCHARD, None)):
        db.execute("insert into movies(id, title, year, runtime_min, plex_rating_key, plex_duration_ms, cue_count, status) "
                   "values(?,?,?,?,?,?,?,'ok')", (mid, title, 2001, 100, key, 6_000_000, len(lines) + 300))
        for i, line in enumerate(lines):                      # one line every 4 s starting at 10 minutes
            start = 600_000 + i * 4000
            db.execute("insert into cues(movie_id, idx, start_ms, end_ms, text) values(?,?,?,?,?)", (mid, i, start, start + 3000, line))
        for i in range(300):                                  # filler so common words are common
            db.execute("insert into cues(movie_id, idx, start_ms, end_ms, text) values(?,?,?,?,?)",
                       (mid, 100 + i, 1_000_000 + i * 3000, 1_002_000 + i * 3000, "I know what you want and that is the way it is"))
    db.commit()
    db.close()
    return path


@pytest.fixture(scope="session")
def index(db_path):
    from server.matcher import Index
    return Index(db_path)


def test_exact_lines_match_with_timestamp(index):
    from server.matcher import match
    r = match(index, text=" ".join(HARBOR[2:4]), clip_ms=8000)
    assert r["matched"] and r["best"]["title"] == "Harbor Lights"
    assert abs(r["best"]["position_ms"] - 615_000) < 3000          # end of the 4th line
    assert not r["best"]["ambiguous"]


def test_misheard_words_still_match(index):
    from server.matcher import match
    r = match(index, text="you can not hurry cider the old woman told inspector the tractor coffed twice and died beside the irrigation", clip_ms=8000)
    assert r["matched"] and r["best"]["title"] == "The Orchard"


def test_word_timing_gives_clip_end(index):
    from server.matcher import match, tokenize
    toks = tokenize(HARBOR[4])                                      # spoken 2 s into a 10 s clip
    r = match(index, words=[(w, 2000 + i * 300) for i, w in enumerate(toks)], clip_ms=10_000)
    assert r["matched"]
    assert abs(r["best"]["position_ms"] - (616_000 - 2000 + 10_000)) < 2500


def test_common_words_and_nonsense_do_not_match(index):
    from server.matcher import match
    assert not match(index, text="I know what you want")["matched"]
    assert not match(index, text="quantum marmalade defenestrates seventeen purple accordions")["matched"]
    assert not match(index, text="")["matched"]


def test_index_follows_replaced_file(db_path, tmp_path):
    import shutil
    from server.matcher import Index
    live = str(tmp_path / "subs.db")
    shutil.copy(db_path, live)
    ix = Index(live)
    assert ix.stats()["movies"] == 2
    new = live + ".new"
    shutil.copy(db_path, new)
    db = sqlite3.connect(new)
    db.execute("delete from movies where id=2")
    db.commit()
    db.close()
    os.replace(new, live)                                           # what rsync does
    assert ix.stats()["movies"] == 1


@pytest.fixture()
def client(db_path, monkeypatch):
    monkeypatch.setenv("SUBS_DB", db_path)
    monkeypatch.setenv("API_TOKEN", "secret-token")
    sys.modules.pop("server.app", None)
    from fastapi.testclient import TestClient
    import server.app as app_module
    return TestClient(app_module.app)


def test_health_is_open_and_reports_index(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["index"]["movies"] == 2


def test_match_requires_token(client):
    assert client.post("/match", json={"text": HARBOR[0]}).status_code == 401
    assert client.post("/match", json={"text": HARBOR[0]}, headers={"X-Api-Key": "wrong"}).status_code == 401
    assert client.post("/identify", content=b"x").status_code == 401


def test_match_endpoint_returns_movie_and_plex_link(client):
    r = client.post("/match", json={"text": " ".join(HARBOR[0:2])}, headers={"Authorization": "Bearer secret-token"})
    body = r.json()
    assert r.status_code == 200 and body["matched"]
    assert body["movie"]["title"] == "Harbor Lights" and body["movie"]["position"].startswith("0:10:")
    assert body["movie"]["plex"]["rating_key"] == "501" and "machine123" in body["movie"]["plex"]["app_url"]
    assert body["summary"].startswith("Harbor Lights (2001) at 0:10:")


def test_match_endpoint_accepts_plain_text_and_rejects_empty(client):
    h = {"X-Api-Key": "secret-token"}
    assert client.post("/match", content=" ".join(ORCHARD[3:5]), headers=h).json()["movie"]["title"] == "The Orchard"
    assert client.post("/match", json={"text": "  "}, headers=h).status_code == 400


def test_identify_rejects_non_audio(client):
    r = client.post("/identify", content=b"this is not audio", headers={"X-Api-Key": "secret-token"})
    assert r.status_code == 400
