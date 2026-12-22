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
| Resume point in Plex (`action=resume`) | working: the movie becomes the first item in Continue Watching at the matched time |
| Start playback on a player (`action=play`) | built, but unproven: no player has been visible to the server during testing (see *Acting in Plex*) |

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

`position` is where the movie was when the recording ended; `now` adds the time the server spent on the request. The Plex links open the movie's page; they do not start playback at the timestamp. For that, see *Acting in Plex*.

### Acting in Plex

Add `action` to the `/identify` request (a form field, or `?action=` in the URL) to do something with a confident, unambiguous match. Nothing in Plex is touched without it.

| `action` | What happens |
|---|---|
| `resume` | The movie's resume point is set to where the film is now. It moves to the front of Continue Watching, so opening it in any Plex app picks up from there. |
| `play` | The resume point is set as above, then the service asks a Plex player to start the movie at that time. `player=<name>` picks the player; without it, the only visible player is used. The service waits up to 12 seconds for the player to appear, so the Plex app can be opened while the clip is being processed. |

The answer gains a `plex_action` object and the summary says what was done, for example "The Matrix (1999) at 0:28:36. Plex: resume point set, could not start playback (no player visible …)".

How it works (`server/plex.py`), and what was found on 2026-12-22 with server 1.43.6 and Plex for Apple TV 2026.24.0:

- **Resume point** — a "stopped" timeline report (`/:/timeline?state=stopped&time=…`) from the service. Verified: the movie appears first in Continue Watching with that offset, in under a second. The server ignores offsets in the first minute, and an offset in the last minute would mark the movie watched, so the position is kept between the two.
- **Starting playback** — the server only relays remote-control commands (`/player/playback/playMedia` with `X-Plex-Target-Client-Identifier`) to players it lists under `/clients`. During testing that list was empty and the Apple TVs returned 404, with their Plex apps closed. Forum reports say the rewritten 2026 apps dropped "advertise as player", and that 2026.24.0 brought it back on Android TV for a profile that is already signed in; whether the same holds on Apple TV is the open question. The `/admin` page shows which players the server can reach at that moment.
- **Not available** — Plex deep links (`plex://play/?metadataKey=…&server=…`) take no start time, and something on the home network would have to deliver them to the Apple TV. plex.tv lists the Apple TVs as `pubsub-player`, but there is no documented way to command such a player through plex.tv.

The service needs `PLEX_TOKEN` (the server owner's token; set in the environment, never in this repo). It finds the server through plex.tv using the machine id stored in the index, so a changed home IP address is picked up within the hour. Because `/identify` has no login, anyone who knows the address and sends a recognisable clip with `action` can move a resume point or start playback.

### Running it

```
docker build -t plexshazam .
docker run -p 8000:8000 -e ADMIN_PASSWORD=choose-one -e PLEX_TOKEN=... -v /opt/subindex:/data:ro -v plexshazam-state:/state plexshazam
```

Mount the *folder* holding `subs.db`, not the file: the nightly sync replaces the file by rename, and the service notices and reopens it. Settings: `ADMIN_PASSWORD` (for `/admin`), `PLEX_TOKEN` (for Plex actions), `PLEX_PLAYER` (default player name), `PLEX_URL` (skip the plex.tv lookup), `HISTORY_DB` (default `/state/history.db`; keep `/state` on a volume), `SUBS_DB` (default `/data/subs.db`), `WHISPER_MODEL` (build argument and default `base.en`), `MAX_AUDIO_MB` (default 15).

### Tests

```
pip install -r server/requirements.txt pytest httpx
pytest                               # synthetic index, no subtitle data needed
python3 tools/eval_matcher.py        # accuracy against the real index
```

## Next

- Collect more real recordings (the `/admin` history shows what was heard) and tune clip length and the confidence threshold on them.
- Find out whether Plex for Apple TV shows up as a remote-controllable player when its app is open (check `/admin`), and if so prove `action=play` end to end.
- 738 movies only have embedded subtitle tracks and are waiting for the slow `--embedded` pass on the media server; until then they cannot be matched.
