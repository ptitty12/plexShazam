"""A log of every identification request, for the admin page."""
import os
import sqlite3
import threading
import time

PATH = os.environ.get("HISTORY_DB", "/state/history.db")
_lock = threading.Lock()


def _open():
    db = sqlite3.connect(PATH, timeout=5)
    db.execute("""create table if not exists history(
        id integer primary key, at real not null, matched integer not null, summary text,
        title text, year integer, position_ms integer, confidence real, ambiguous integer,
        transcript text, clip_ms integer, took_ms integer, client text)""")
    if "action" not in [c[1] for c in db.execute("pragma table_info(history)")]:
        db.execute("alter table history add column action text")
    return db


def record(body, client):
    """Store one answer. Never raises: losing a log line must not fail the request."""
    m = body.get("movie") or {}
    try:
        with _lock, _open() as db:
            db.execute("insert into history(at, matched, summary, title, year, position_ms, confidence, ambiguous, "
                       "transcript, clip_ms, took_ms, client, action) values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (time.time(), int(bool(body.get("matched"))), body.get("summary"), m.get("title"), m.get("year"),
                        m.get("now_ms"), m.get("confidence"), int(bool(m.get("ambiguous"))),
                        body.get("transcript"), body.get("clip_ms"), body.get("took_ms"), client,
                        (body.get("summary") or "").partition(". Plex: ")[2] or None))
    except Exception as e:
        print(f"history: could not record ({type(e).__name__}: {e})", flush=True)


def recent(limit=200):
    with _lock, _open() as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("select * from history order by id desc limit ?", (limit,))]
        total, matched = db.execute("select count(*), coalesce(sum(matched), 0) from history").fetchone()
    return {"total": total, "matched": matched, "rows": rows}
