#!/usr/bin/env python3
"""Build/refresh the movie subtitle index (SQLite) from Bazarr's view of the library.

  build_index.py              index external English subtitle files (fast)
  build_index.py --embedded   also extract embedded English text tracks (slow, reads whole files)
  build_index.py --limit N    stop after N newly indexed movies (testing)

Incremental: a movie is skipped when its chosen subtitle source + mtime are unchanged.
Embedded extraction runs ffmpeg inside the capped `bazarr` container (1 CPU, low IO weight).
"""
import json, os, re, sqlite3, subprocess, sys, time, urllib.request
import xml.etree.ElementTree as ET

APPDATA = "/mnt/user/appdata"
DB = f"{APPDATA}/subindex/subs.db"
HOST_PREFIX, CT_PREFIX, PLEX_PREFIX = "/mnt/user/data", "/data", "/media"
TEXT_CODECS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
EMBEDDED = "--embedded" in sys.argv
LIMIT = int(sys.argv[sys.argv.index("--limit") + 1]) if "--limit" in sys.argv else None


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def xml_key(path):
    return re.search(r"<ApiKey>([^<]+)", open(path).read()).group(1)


def get(url, headers=None, raw=False):
    r = urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=120).read()
    return r if raw else json.loads(r)


# ---------- subtitle parsing ----------
TS = re.compile(r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})\s*-->\s*(\d+):(\d\d):(\d\d)[,.](\d{1,3})")
TAGS = re.compile(r"<[^>]+>|\{\\[^}]*\}|\{[^}]*\}")
NONSPEECH = re.compile(r"\[[^\]]*\]|\([^)]*\)|[♪♫#]+")
SPEAKER = re.compile(r"^\s*-?\s*[A-Z][A-Z0-9 .'&-]{1,24}:\s*")


def ms(h, m, s, f):
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(f.ljust(3, "0"))


def decode(b):
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return b.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            pass
    return b.decode("latin-1", "replace")


def clean(lines):
    out = []
    for ln in lines:
        ln = NONSPEECH.sub(" ", TAGS.sub("", ln))
        ln = SPEAKER.sub("", ln).strip(" -\t")
        if ln:
            out.append(ln)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def parse_srt(text):
    cues, cur, buf = [], None, []
    for ln in text.replace("\r", "").split("\n") + [""]:
        m = TS.search(ln)
        if m:
            if cur and buf and buf[-1].strip().isdigit():
                buf.pop()  # next cue's index line
            if cur:
                cues.append((cur[0], cur[1], clean(buf)))
            g = m.groups()
            cur, buf = (ms(*g[:4]), ms(*g[4:])), []
        elif cur is not None:
            buf.append(ln)
    if cur:
        cues.append((cur[0], cur[1], clean(buf)))
    seen, res = set(), []
    for s, e, t in sorted(cues):
        if t and (s, t) not in seen:
            seen.add((s, t))
            res.append((s, e, t))
    return res


# ---------- sources ----------
def pick_external(subs):
    c = [s for s in subs if s.get("code2") == "en" and s.get("path") and not s.get("forced")]
    c.sort(key=lambda s: (bool(s.get("hi")), not s["path"].lower().endswith(".srt"), -(s.get("file_size") or 0)))
    return c[0] if c else None


def docker_ff(args, timeout):
    return subprocess.run(["docker", "exec", "bazarr"] + args, capture_output=True, timeout=timeout)


def embedded_track(ct_path):
    """(stream_index, codec) of the best English text track, or (None, reason)."""
    p = docker_ff(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
                   "stream=index,codec_name:stream_tags=language,title:stream_disposition=forced,hearing_impaired",
                   "-of", "json", ct_path], 300)
    try:
        streams = json.loads(p.stdout or b"{}").get("streams", [])
    except ValueError:
        return None, "ffprobe failed"
    eng = [s for s in streams if (s.get("tags", {}).get("language") or "").lower() in ("eng", "en", "english")]
    text = [s for s in eng if s.get("codec_name") in TEXT_CODECS and not s.get("disposition", {}).get("forced")
            and "forced" not in (s.get("tags", {}).get("title") or "").lower()]
    if not text:
        return None, "image-only:" + ",".join(sorted({s.get("codec_name", "?") for s in eng})) if eng else "no eng track"
    text.sort(key=lambda s: (s.get("disposition", {}).get("hearing_impaired", 0),
                             "sdh" in (s.get("tags", {}).get("title") or "").lower(), s["index"]))
    return text[0]["index"], text[0]["codec_name"]


def extract(ct_path, stream_index=None):
    args = ["ffmpeg", "-v", "error", "-nostdin", "-i", ct_path]
    if stream_index is not None:
        args += ["-map", f"0:{stream_index}"]
    p = docker_ff(args + ["-f", "srt", "-"], 3600)
    return decode(p.stdout) if p.stdout else ""


# ---------- main ----------
def main():
    bk = re.search(r"^auth:.*?apikey: (\S+)", open(f"{APPDATA}/bazarr/config/config.yaml").read(), re.S | re.M).group(1)
    rk = xml_key(f"{APPDATA}/binhex-radarr/config.xml")
    movies = get("http://localhost:6767/api/movies?start=0&length=100000", {"X-API-KEY": bk})["data"]
    radarr = {m["id"]: m for m in get("http://localhost:7878/api/v3/movie", {"X-Api-Key": rk})}

    prefs = open(f"{APPDATA}/binhex-plexpass/Plex Media Server/Preferences.xml").read()
    tok = re.search(r'PlexOnlineToken="([^"]+)"', prefs).group(1)
    machine = re.search(r'ProcessedMachineIdentifier="([^"]+)"', prefs).group(1)
    plex = {}
    for sec in ET.fromstring(get(f"http://localhost:32400/library/sections?X-Plex-Token={tok}", raw=True)):
        if sec.get("type") != "movie":
            continue
        for v in ET.fromstring(get(f"http://localhost:32400/library/sections/{sec.get('key')}/all?X-Plex-Token={tok}", raw=True)):
            for part in v.iter("Part"):
                plex[part.get("file")] = (v.get("ratingKey"), int(v.get("duration") or 0))

    db = sqlite3.connect(DB)
    db.executescript("""
    pragma journal_mode=wal;
    create table if not exists meta(k text primary key, v text);
    create table if not exists movies(
      id integer primary key, tmdb_id integer, imdb_id text, title text, year integer, runtime_min integer,
      path text, plex_rating_key text, plex_duration_ms integer,
      sub_source text, sub_path text, sub_mtime real, sub_hi integer, cue_count integer, status text, updated_at text);
    create table if not exists cues(
      id integer primary key, movie_id integer not null, idx integer not null,
      start_ms integer not null, end_ms integer not null, text text not null);
    create index if not exists cues_movie on cues(movie_id, start_ms);
    create virtual table if not exists cues_fts using fts5(text, content='cues', content_rowid='id',
      tokenize="unicode61 remove_diacritics 2");
    create trigger if not exists cues_ai after insert on cues begin
      insert into cues_fts(rowid, text) values (new.id, new.text); end;
    create trigger if not exists cues_ad after delete on cues begin
      insert into cues_fts(cues_fts, rowid, text) values ('delete', old.id, old.text); end;
    """)
    db.execute("insert or replace into meta values('plex_machine_id', ?)", (machine,))
    prev = {r[0]: r[1:] for r in db.execute("select id, sub_source, sub_path, sub_mtime, status from movies")}

    done = 0
    stats = {}
    for m in sorted(movies, key=lambda m: m["title"]):
        mid, ct_path = m["radarrId"], m["path"]
        host_path = HOST_PREFIX + ct_path[len(CT_PREFIX):]
        r = radarr.get(mid, {})
        rk_, dur = plex.get(PLEX_PREFIX + ct_path[len(CT_PREFIX) + len("/media"):], (None, 0))
        ext = pick_external(m.get("subtitles", []))
        if ext:
            source, sub_path = "external", HOST_PREFIX + ext["path"][len(CT_PREFIX):]
            ref = sub_path
        elif any(s.get("code2") == "en" for s in m.get("subtitles", [])):
            source, sub_path, ref = "embedded", None, host_path
        else:
            source, sub_path, ref = "none", None, None
        try:
            mtime = os.path.getmtime(ref) if ref else None
        except OSError:
            mtime = None
        base = (r.get("tmdbId"), m.get("imdbId"), m["title"], int(m["year"] or 0) or None, r.get("runtime"),
                host_path, rk_, dur)
        p = prev.get(mid)
        unchanged = p and p[0] == source and p[1] == sub_path and p[2] == mtime and p[3] not in (None, "pending")
        if unchanged or source == "none" or (source == "embedded" and not EMBEDDED):
            status = p[3] if unchanged else ("no-subs" if source == "none" else "pending")
            if unchanged:
                db.execute("update movies set tmdb_id=?,imdb_id=?,title=?,year=?,runtime_min=?,path=?,"
                           "plex_rating_key=?,plex_duration_ms=? where id=?", base + (mid,))
            else:
                db.execute("delete from cues where movie_id=?", (mid,))
                db.execute("insert or replace into movies values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                           (mid,) + base + (source, sub_path, mtime, None, 0, status))
            stats[status] = stats.get(status, 0) + 1
            continue

        hi, cues, status = None, [], "ok"
        try:
            if source == "external":
                hi = int(bool(ext.get("hi")))
                if sub_path.lower().endswith(".srt"):
                    cues = parse_srt(decode(open(sub_path, "rb").read()))
                else:
                    cues = parse_srt(extract(ext["path"]))
            else:
                idx, codec = embedded_track(ct_path)
                if idx is None:
                    status = codec
                else:
                    t0 = time.time()
                    cues = parse_srt(extract(ct_path, idx))
                    log(f"embedded {m['title']} ({m['year']}): {len(cues)} cues in {time.time()-t0:.0f}s")
            if status == "ok" and len(cues) < 20:
                status = f"too-few-cues:{len(cues)}"
        except Exception as e:  # keep going; record why
            status, cues = f"error:{type(e).__name__}:{e}"[:200], []
        db.execute("delete from cues where movie_id=?", (mid,))
        db.execute("insert or replace into movies values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))",
                   (mid,) + base + (source, sub_path, mtime, hi, len(cues), status))
        db.executemany("insert into cues(movie_id, idx, start_ms, end_ms, text) values(?,?,?,?,?)",
                       [(mid, i, s, e, t) for i, (s, e, t) in enumerate(cues)])
        db.commit()
        key = status.split(":")[0]
        stats[key] = stats.get(key, 0) + 1
        done += 1
        if LIMIT and done >= LIMIT:
            break

    live = {m["radarrId"] for m in movies}
    gone = [i for i in prev if i not in live]
    for i in gone:
        db.execute("delete from cues where movie_id=?", (i,))
        db.execute("delete from movies where id=?", (i,))
    db.execute("insert or replace into meta values('built_at', datetime('now'))")
    db.commit()
    log("run:", stats, "| newly indexed:", done, "| removed:", len(gone))
    log("totals:", dict(db.execute("select status, count(*) from movies group by 1").fetchall()),
        "| cues:", db.execute("select count(*) from cues").fetchone()[0])


if __name__ == "__main__":
    main()
