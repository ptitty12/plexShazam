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
| Transcript → movie + timestamp matcher | not started |
| Audio upload + transcription endpoint | not started |
| iPhone Shortcut | not started |
| Plex playback / resume-point actions | not started |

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

## Planned matcher

Speech-to-text output never matches subtitles word for word, so matching is two-stage:

1. For each transcribed segment, full-text search for its distinctive words to get candidate subtitle lines across all movies.
2. Each candidate votes for a pair of (movie, subtitle time − clip time). True matches agree on one movie and one offset; false hits scatter.
