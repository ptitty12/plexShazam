"""Match a speech transcript against the subtitle index.

Stage 1 (recall): short word n-grams from the transcript are run as FTS5 phrase queries.
Every hit is a subtitle line somewhere in the library; hits are grouped by movie and by
time, because a real match puts several hits within a few seconds of each other in one
movie while chance hits scatter.

Stage 2 (precision): for the best few (movie, time window) groups the subtitle lines
around the window are loaded and aligned word by word with the transcript. The share of
transcript words that align is the confidence, and the alignment gives the timestamp.
"""
import difflib
import math
import os
import re
import sqlite3
import threading
import unicodedata

WORD = re.compile(r"[0-9a-z]+")
NGRAM_SIZES = (3, 2)
MAX_HITS_PER_QUERY = 400       # an n-gram found in more lines than this is too common to help
RARE_DOC_FREQ = 300            # single words rarer than this are searched on their own
MAX_QUERY_WORDS = 120
CANDIDATES = 8                 # groups that go through stage 2
DEFAULT_CLIP_MS = 20_000
MIN_CONFIDENT = 0.45           # aligned share of the transcript needed to call it a match
MIN_ALIGNED_WORDS = 4
MIN_EVIDENCE = 18.0            # summed rarity of the aligned words; a few everyday words are not enough
AMBIGUOUS_MARGIN = 0.08        # a different movie scoring this close makes the answer a toss-up
STRAY_GAP_MS = 5_000
WORD_MS = 350                  # typical time per spoken word, used when the transcript has no timing


def tokenize(text):
    """Same splitting as the index's FTS5 tokenizer (unicode61, diacritics removed)."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return WORD.findall(text)


class Index:
    """Read-only handle on subs.db that follows the file when the nightly sync replaces it."""

    def __init__(self, path):
        self.path = path
        self._local = threading.local()
        self._df = {}
        self._df_stamp = None

    def _stamp(self):
        st = os.stat(self.path)
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def conn(self):
        stamp = self._stamp()
        held = getattr(self._local, "held", None)
        if held and held[0] == stamp:
            return held[1]
        if held:
            held[1].close()
        # The file is only ever replaced by rename, never written in place, so it is safe
        # to open it as immutable (no lock or WAL files needed on a read-only mount).
        db = sqlite3.connect(f"file:{self.path}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        db.execute("create virtual table temp.vocab using fts5vocab(main, cues_fts, row)")
        self._local.held = (stamp, db)
        if self._df_stamp != stamp:
            self._df, self._df_stamp = {}, stamp
        return db

    def doc_freq(self, db, word):
        if word not in self._df:
            row = db.execute("select doc from temp.vocab where term=?", (word,)).fetchone()
            self._df[word] = row[0] if row else 0
        return self._df[word]

    def stats(self):
        db = self.conn()
        movies, cues = db.execute("select count(*), sum(cue_count) from movies where cue_count > 0").fetchone()
        meta = dict(db.execute("select k, v from meta"))
        return {"movies": movies, "cues": cues or 0, "built_at": meta.get("built_at")}


def _weights(index, db, words):
    total = max(db.execute("select count(*) from cues_fts_docsize").fetchone()[0], 1)
    out = []
    for w in words:
        df = index.doc_freq(db, w)
        out.append(math.log(total / df) if df else 0.0)   # words the index never saw carry no weight
    return out


def _candidates(index, db, words, weights, window_ms):
    """Stage 1. Returns [(score, movie_id, window_start_ms, window_end_ms)], best first."""
    queries = {}                                   # fts phrase -> transcript positions it covers
    for n in NGRAM_SIZES:
        for i in range(len(words) - n + 1):
            gram = words[i:i + n]
            if all(weights[i + k] > 0 for k in range(n)):
                queries.setdefault('"' + " ".join(gram) + '"', set()).update(range(i, i + n))
    for i, w in enumerate(words):
        if 0 < index.doc_freq(db, w) <= RARE_DOC_FREQ:
            queries.setdefault('"' + w + '"', set()).add(i)

    hits = {}                                      # cue id -> transcript positions found in it
    for phrase, positions in queries.items():
        rows = db.execute("select rowid from cues_fts where cues_fts match ? limit ?",
                          (phrase, MAX_HITS_PER_QUERY + 1)).fetchall()
        if len(rows) > MAX_HITS_PER_QUERY:
            continue
        for (rowid,) in rows:
            hits.setdefault(rowid, set()).update(positions)
    if not hits:
        return []

    by_movie = {}
    ids = list(hits)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        for cid, movie_id, start in db.execute(
                f"select id, movie_id, start_ms from cues where id in ({','.join('?' * len(chunk))})", chunk):
            by_movie.setdefault(movie_id, []).append((start, hits[cid]))

    out = []
    for movie_id, cues in by_movie.items():
        cues.sort(key=lambda c: c[0])
        best, lo = (0.0, 0, 0), 0
        for hi in range(len(cues)):
            while cues[hi][0] - cues[lo][0] > window_ms:
                lo += 1
            covered = set().union(*(c[1] for c in cues[lo:hi + 1]))
            score = sum(weights[p] for p in covered)
            if score > best[0]:
                best = (score, cues[lo][0], cues[hi][0])
        out.append((best[0], movie_id, best[1], best[2]))
    out.sort(reverse=True)
    return out[:CANDIDATES]


def _align(db, movie_id, start_ms, end_ms, words, weights, word_times, clip_ms, window_ms):
    """Stage 2. Align the transcript with the subtitle words around one candidate window."""
    sub_words, sub_times = [], []
    for s, e, text in db.execute(
            "select start_ms, end_ms, text from cues where movie_id=? and start_ms between ? and ? order by start_ms",
            (movie_id, start_ms - window_ms, end_ms + window_ms)):
        toks = tokenize(text)
        for k, t in enumerate(toks):
            sub_words.append(t)
            sub_times.append(s + (e - s) * (k + 0.5) / len(toks))     # spread a line's words over its duration
    blocks = difflib.SequenceMatcher(None, words, sub_words, autojunk=False).get_matching_blocks()
    pairs = [(b.a + k, b.b + k) for b in blocks for k in range(b.size)]
    if not pairs:
        return None

    # Keep the densest run: stray one-word agreements far from the rest are chance.
    times = sorted(sub_times[j] for _, j in pairs)
    mid = times[len(times) // 2]
    reach = window_ms / 2
    pairs = [(i, j) for i, j in pairs if abs(sub_times[j] - mid) <= reach]
    # A lone word hanging several seconds off either end is usually a common word
    # that found a partner by accident; it would drag the timestamp with it.
    while len(pairs) > 2 and sub_times[pairs[-1][1]] - sub_times[pairs[-2][1]] > STRAY_GAP_MS:
        pairs.pop()
    while len(pairs) > 2 and sub_times[pairs[1][1]] - sub_times[pairs[0][1]] > STRAY_GAP_MS:
        pairs.pop(0)

    total = sum(weights) or 1.0
    confidence = sum(weights[i] for i, _ in pairs) / total
    first_i, first_j = pairs[0]
    last_i, last_j = pairs[-1]
    if word_times:
        # movie time at clip start = subtitle time - time of the same word inside the clip
        offsets = sorted(sub_times[j] - word_times[i] for i, j in pairs)
        clip_start = offsets[len(offsets) // 2]
        clip_end = clip_start + (clip_ms or word_times[-1])
    else:
        # no word timing: assume an even speaking rate across the matched span
        clip_start = sub_times[first_j] - first_i * WORD_MS
        clip_end = sub_times[last_j] + min(len(words) - 1 - last_i, 8) * WORD_MS
    return {
        "confidence": round(confidence, 3),
        "evidence": round(sum({words[i]: weights[i] for i, _ in pairs}.values()), 1),   # repeats count once
        "aligned_words": len(pairs),
        "clip_start_ms": max(int(clip_start), 0),
        "position_ms": max(int(clip_end), 0),
        "matched_text": " ".join(sub_words[first_j:last_j + 1]),
    }


def match(index, text=None, words=None, clip_ms=None):
    """Find where a transcript occurs.

    text     -- the transcript as plain text, or
    words    -- [(word, time_ms_from_clip_start)] when the transcriber gives word timing
    clip_ms  -- length of the recording, if known
    Returns {"matched": bool, "best": {...} | None, "alternatives": [...], "query_words": n}.
    """
    word_times = None
    if words:
        toks, word_times = [], []
        for w, t in words:
            for tok in tokenize(w):
                toks.append(tok)
                word_times.append(t)
    else:
        toks = tokenize(text or "")
    toks = toks[-MAX_QUERY_WORDS:]
    if word_times:
        word_times = word_times[-MAX_QUERY_WORDS:]
    result = {"matched": False, "best": None, "alternatives": [], "query_words": len(toks)}
    if len(toks) < MIN_ALIGNED_WORDS:
        return result

    db = index.conn()
    weights = _weights(index, db, toks)
    window_ms = (clip_ms or DEFAULT_CLIP_MS) + 10_000
    scored = []
    for _, movie_id, start, end in _candidates(index, db, toks, weights, window_ms):
        a = _align(db, movie_id, start, end, toks, weights, word_times, clip_ms, window_ms)
        if a:
            a["movie_id"] = movie_id
            scored.append(a)
    if not scored:
        return result
    scored.sort(key=lambda a: (a["confidence"], a["aligned_words"]), reverse=True)

    out = []
    for a in scored[:5]:
        m = db.execute("select title, year, runtime_min, tmdb_id, imdb_id, plex_rating_key, plex_duration_ms "
                       "from movies where id=?", (a.pop("movie_id"),)).fetchone()
        runtime = (m[2] or 0) * 60_000
        duration = m[6] if m[6] and m[6] >= runtime / 2 else runtime   # Plex sometimes reports an extra's length
        if duration:
            a["position_ms"] = min(a["position_ms"], duration)
        a.update(title=m[0], year=m[1], tmdb_id=m[3], imdb_id=m[4], plex_rating_key=m[5], duration_ms=duration or None)
        out.append(a)
    best = out[0]
    runner_up = next((a["confidence"] for a in out[1:] if a["title"] != best["title"]), 0.0)
    best["margin"] = round(best["confidence"] - runner_up, 3)
    best["ambiguous"] = best["margin"] < AMBIGUOUS_MARGIN
    result["matched"] = (best["confidence"] >= MIN_CONFIDENT and best["aligned_words"] >= MIN_ALIGNED_WORDS
                         and best["evidence"] >= MIN_EVIDENCE)
    result["best"], result["alternatives"] = best, out[1:]
    return result
