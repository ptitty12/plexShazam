# plexShazam

Identify which movie is playing, and where in it, from a few seconds of audio — then jump to that spot in Plex.

## Goal

1. **Prove out recognition (current focus).** An iPhone Shortcut records a few seconds of audio and sends it to a VPS. The audio is transcribed, the text is matched against an index of the library's subtitles, and the service answers with the movie and the timestamp.
2. **Then act on the match**, in descending order of preference:
   1. The Shortcut switches the Apple TV to the Plex client and starts the movie at that timestamp.
   2. The Plex client is set to that movie and timestamp when the user switches over to it.
   3. The movie's resume point is set so it appears under Continue Watching at that timestamp.

## How it fits together

```
media server                         VPS                           iPhone
------------                         ---                           ------
subtitle files + embedded tracks     subs.db (SQLite + FTS5)       Shortcut records audio
        |                                 ^        |                     |
  indexer/build_index.py  --rsync-->  index    matcher  <--- transcript / audio
                                                   |
                                         movie + timestamp (+ Plex ids)
```

- **Indexing** runs on the media server because it has to read the media files. It is disk-bound, not CPU-bound.
- **Matching** runs on the VPS so nothing heavy runs next to Plex.

## Status

| Piece | State |
|---|---|
| Subtitle index builder (`indexer/build_index.py`) | working |
| Nightly refresh + push to the VPS (`sync/nightly_sync.sh`) | working |
| Transcript → movie + timestamp matcher (`server/matcher.py`) | working |
| Audio upload + transcription endpoint (`server/app.py`) | working, live at https://plazam.ptaylor.dev |
| Browser test page (`/`) | working |
| Request history (`/admin`) | working |
| Recognition from a phone | proven: first real recording matched on 2026-12-22 (milestone `v0.1.0`) |
| iPhone Shortcut | recipe in `docs/shortcut.md` |
| Plex playback / resume-point actions | not started (the service returns Plex ids and links only) |

## The index

One SQLite file, `subs.db` (not in this repo — it is generated, and it contains subtitle text).

| Table | Contents |
|---|---|
| `movies` | Radarr id, TMDB id, IMDb id, title, year, runtime, file path, Plex `ratingKey`, subtitle source and status |
| `cues` | movie id, cue number, start ms, end ms, cleaned dialogue text |
| `cues_fts` | FTS5 full-text index over `cues.text` |
| `meta` | Plex server machine id, build time |

Dialogue is cleaned before indexing: markup, sound descriptions in brackets, music markers and speaker labels are stripped.

## Building the index

Requirements on the media server: Python 3.9+, SQLite with FTS5, Radarr, Plex, and Bazarr (used as the source of truth for which subtitle belongs to which movie, and for its `ffmpeg`).

```
python3 indexer/build_index.py              # separate subtitle files only (minutes)
python3 indexer/build_index.py --embedded   # also extract embedded English text tracks (hours)
python3 indexer/build_index.py --limit 5    # stop after 5 newly indexed movies
```

The build is incremental: a movie is skipped when its subtitle source and modification time are unchanged. API keys are read from the applications' own config files at run time; none are stored here.

## Keeping the VPS in sync

`sync/nightly_sync.sh` runs nightly on the media server: it refreshes the index, takes a consistent snapshot, sanity-checks it, and rsyncs it to the VPS (rsync renames into place, so readers never see a partial file). It then compares the cue count on both sides. Copy `sync/sync.env.example` to `sync/sync.env` and set the destination. The VPS account it logs in as should be unprivileged and own only the index folder.

Known gaps: picture-based subtitle tracks (PGS/VobSub) are skipped because they would need OCR, and movies with no English subtitles cannot be matched.

## The matcher

Speech-to-text output never matches subtitles word for word, so matching is two-stage (`server/matcher.py`):

1. **Recall.** Two- and three-word runs from the transcript, plus any rare single words, are looked up in the full-text index. Runs found in more than a few hundred subtitle lines are ignored as too common. Hits are grouped by movie and by time: a real match puts several hits within seconds of each other in one movie, chance hits scatter.
2. **Precision.** For the best few groups, the subtitle lines around that spot are aligned word by word with the transcript. The share of the transcript that aligns, weighted by how rare each word is, is the confidence. The alignment also gives the timestamp: with word timing from the transcriber it is the median of (subtitle time − time in clip); without, it is taken from the last aligned word.

A result is reported as a match when at least 45% of the transcript aligns and the aligned words are distinctive enough; it is flagged `ambiguous` when a different movie scores almost as well (sequels and remakes share lines).

`tools/eval_matcher.py` measures this on the real index by cutting random stretches of subtitles, corrupting a share of the words and asking where they came from. On the current index (1,586 movies with text, 2.2 M lines):

| Simulated clip | Right movie within 10 s | Wrong answer | No answer | Median lookup |
|---|---|---|---|---|
| 12 s, a quarter of the words dropped or replaced | 97.0% | 0.5% | 2.5% | 170 ms |
| 8 s, 40% of the words dropped or replaced | 91.0% | 1.0% | 8.0% | 125 ms |

These are simulated transcripts, not recordings of a TV across a room. The first real recording from a phone (2026-12-22, a 16-second clip) was matched to the right movie with 91% confidence in 3.2 seconds; that is one clip, not a measurement.

## The service

`server/app.py` (FastAPI). Transcription is `faster-whisper` with the `base.en` model on CPU, baked into the Docker image.

| Endpoint | Purpose |
|---|---|
| `POST /identify` | Audio in (multipart field `audio`, or the raw request body; anything ffmpeg can read, up to 60 s). Transcribes, matches, answers. |
| `GET /health` | Index size and build time. |
| `GET /` | Test page: record 10 seconds in the browser. |
| `GET /admin` | History of past requests: time, result, timestamp, confidence, what was heard, caller address. Password protected. |

There is no login or token: anyone who knows the address can send audio. Audio is the only input; typed dialogue is not accepted. Transcriptions run one at a time, so heavy use by someone else would slow answers down rather than overload the machine.

`/admin` asks for a password (the browser's sign-in box; any user name). The password is the `ADMIN_PASSWORD` environment variable and is not stored in this repo; the page is unavailable if it is not set. Recordings themselves are not kept, only the transcript and the answer.

From a phone or a terminal:

```
curl -F audio=@clip.m4a https://plazam.ptaylor.dev/identify
```

The answer:

```json
{
  "matched": true,
  "summary": "The Matrix (1999) at 0:28:36",
  "transcript": "...what was heard...",
  "movie": {
    "title": "The Matrix", "year": 1999,
    "position_ms": 1714026, "position": "0:28:34",
    "now_ms": 1716166, "now": "0:28:36",
    "confidence": 0.857, "ambiguous": false,
    "plex": {"rating_key": "1913", "machine_id": "...", "app_url": "plex://preplay/?...", "web_url": "https://app.plex.tv/..."}
  },
  "alternatives": []
}
```

`position` is where the movie was when the recording ended; `now` adds the time the server spent on the request. The Plex links open the movie's page; they do not start playback at the timestamp.

### Running it

```
docker build -t plexshazam .
docker run -p 8000:8000 -e ADMIN_PASSWORD=choose-one -v /opt/subindex:/data:ro -v plexshazam-state:/state plexshazam
```

Mount the *folder* holding `subs.db`, not the file: the nightly sync replaces the file by rename, and the service notices and reopens it. Settings: `ADMIN_PASSWORD` (for `/admin`), `HISTORY_DB` (default `/state/history.db`; keep `/state` on a volume), `SUBS_DB` (default `/data/subs.db`), `WHISPER_MODEL` (build argument and default `base.en`), `MAX_AUDIO_MB` (default 15).

### Tests

```
pip install -r server/requirements.txt pytest httpx
pytest                               # synthetic index, no subtitle data needed
python3 tools/eval_matcher.py        # accuracy against the real index
```

## Next

- Collect more real recordings (the `/admin` history shows what was heard) and tune clip length and the confidence threshold on them.
- Act on the match: start playback or set the resume point through the Plex API. This needs a Plex token and a route from the VPS to the Plex server, neither of which the service has today.
- 738 movies only have embedded subtitle tracks and are waiting for the slow `--embedded` pass on the media server; until then they cannot be matched.
