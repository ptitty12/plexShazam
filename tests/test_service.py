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
def client(db_path, monkeypatch, tmp_path):
    """The service with transcription replaced by a canned transcript (set client.heard)."""
    monkeypatch.setenv("SUBS_DB", db_path)
    monkeypatch.setenv("HISTORY_DB", str(tmp_path / "history.db"))
    monkeypatch.setenv("ADMIN_PASSWORD", "open-sesame")
    sys.modules.pop("server.app", None)
    from fastapi.testclient import TestClient
    import server.app as app_module
    from server.matcher import tokenize
    monkeypatch.setattr(app_module.history, "PATH", str(tmp_path / "history.db"))
    c = TestClient(app_module.app)
    c.heard = ""

    def fake_transcribe(data):
        if not data.startswith(b"AUDIO"):
            return real_transcribe(data)
        return c.heard, [(w, 1000 + i * 300) for i, w in enumerate(tokenize(c.heard))], 10_000

    real_transcribe = app_module.transcribe
    monkeypatch.setattr(app_module, "transcribe", fake_transcribe)
    return c


def test_health_reports_index(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["index"]["movies"] == 2


def test_identify_needs_no_token_and_returns_movie_and_plex_link(client):
    client.heard = " ".join(HARBOR[0:2])
    r = client.post("/identify", files={"audio": ("clip.m4a", b"AUDIO")})
    body = r.json()
    assert r.status_code == 200 and body["matched"]
    assert body["movie"]["title"] == "Harbor Lights" and body["movie"]["position"].startswith("0:10:")
    assert body["movie"]["plex"]["rating_key"] == "501" and "machine123" in body["movie"]["plex"]["app_url"]
    assert body["summary"].startswith("Harbor Lights (2001) at 0:10:")
    assert body["transcript"] == client.heard


def test_identify_accepts_raw_body(client):
    client.heard = " ".join(ORCHARD[3:5])
    assert client.post("/identify", content=b"AUDIO").json()["movie"]["title"] == "The Orchard"


def test_identify_with_nothing_recognisable(client):
    client.heard = ""
    body = client.post("/identify", content=b"AUDIO").json()
    assert not body["matched"] and body["summary"] == "No speech heard"


def test_identify_rejects_non_audio_and_empty(client):
    assert client.post("/identify", content=b"this is not audio").status_code == 400
    assert client.post("/identify", content=b"").status_code == 400


def test_typed_dialogue_is_not_accepted(client):
    assert client.post("/match", json={"text": HARBOR[0]}).status_code == 404
    assert client.post("/identify", data={"text": HARBOR[0]}).status_code == 400
    page = client.get("/").text
    assert "textarea" not in page and "token" not in page.lower()


def test_admin_needs_the_password(client):
    assert client.get("/admin").status_code == 401
    assert "basic" in client.get("/admin").headers["www-authenticate"].lower()
    assert client.get("/admin", auth=("me", "")).status_code == 401
    assert client.get("/admin", auth=("me", "open-sesame")).status_code == 200


def test_admin_shows_history_newest_first_and_escapes(client):
    client.heard = " ".join(HARBOR[0:2])
    client.post("/identify", content=b"AUDIO")
    client.heard = "<script>alert(1)</script> nothing that is in any movie at all"
    client.post("/identify", content=b"AUDIO")
    page = client.get("/admin", auth=("any", "open-sesame")).text
    assert "2 requests, 1 matched." in page
    assert "Harbor Lights (2001)" in page and "lighthouse keeper" in page
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page
    assert page.index("&lt;script&gt;") < page.index("lighthouse keeper")


def test_history_failure_does_not_break_identify(client, monkeypatch):
    import server.history as h
    monkeypatch.setattr(h, "PATH", "/nonexistent-dir/history.db")
    client.heard = " ".join(HARBOR[0:2])
    assert client.post("/identify", content=b"AUDIO").json()["matched"]


def test_no_plex_action_unless_asked(client, monkeypatch):
    import server.app as app_module
    monkeypatch.setattr(app_module.plex, "act", lambda *a: pytest.fail("Plex must not be touched"))
    client.heard = " ".join(HARBOR[0:2])
    body = client.post("/identify", files={"audio": ("clip.m4a", b"AUDIO")}).json()
    assert body["matched"] and "plex_action" not in body


def test_play_action_passes_movie_and_player_and_reports(client, monkeypatch):
    import server.app as app_module
    calls = []

    def fake_act(action, machine, key, position_ms, player):
        calls.append((action, machine, key, position_ms, player))
        return {"requested": action, "resume": {"ok": True, "position_ms": position_ms},
                "playback": {"ok": False, "detail": "no player visible"}}

    monkeypatch.setattr(app_module.plex, "act", fake_act)
    client.heard = " ".join(HARBOR[0:2])
    body = client.post("/identify", files={"audio": ("clip.m4a", b"AUDIO")}, data={"action": "play", "player": "Den"}).json()
    action, machine, key, position_ms, player = calls[0]
    assert (action, machine, key, player) == ("play", "machine123", "501", "Den")
    assert 600_000 < position_ms < 620_000
    assert body["summary"].endswith("Plex: resume point set, could not start playback (no player visible)")
    assert "resume point set" in client.get("/admin", auth=("a", "open-sesame")).text


def test_action_in_url_for_raw_uploads_and_bad_action(client, monkeypatch):
    import server.app as app_module
    monkeypatch.setattr(app_module.plex, "act", lambda action, *a: {"requested": action, "resume": {"ok": True, "position_ms": 1}})
    client.heard = " ".join(HARBOR[0:2])
    assert client.post("/identify?action=resume", content=b"AUDIO").json()["summary"].endswith("Plex: resume point set")
    assert client.post("/identify?action=delete", content=b"AUDIO").status_code == 400


def test_plex_is_left_alone_without_a_confident_match(client, monkeypatch):
    import server.app as app_module
    monkeypatch.setattr(app_module.plex, "act", lambda *a: pytest.fail("Plex must not be touched"))
    client.heard = "nothing here is in any movie whatsoever my friend"
    body = client.post("/identify?action=play", content=b"AUDIO").json()
    assert body["plex_action"]["skipped"] and "nothing done" in body["summary"]


def test_plex_module_reports_missing_setup(monkeypatch):
    from server import plex
    monkeypatch.setattr(plex, "TOKEN", "")
    assert plex.act("resume", "m", "1", 100_000)["error"]
    monkeypatch.setattr(plex, "TOKEN", "x")
    assert plex.act("resume", "m", None, 100_000)["error"]
    assert plex._pick([{"name": "Den", "id": "a", "capabilities": "playback"}, {"name": "Loft", "id": "b", "capabilities": "playback"}], "loft")["id"] == "b"
    assert plex._pick([{"name": "Den", "id": "a", "capabilities": "playback"}, {"name": "Loft", "id": "b", "capabilities": "playback"}], "") is None
    assert plex._pick([{"name": "Den", "id": "a", "capabilities": "playback"}], "")["id"] == "a"
