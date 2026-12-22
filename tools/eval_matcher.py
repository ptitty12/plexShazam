#!/usr/bin/env python3
"""Measure the matcher against the real index by simulating imperfect transcripts.

  python3 tools/eval_matcher.py [--db PATH] [--n 300] [--seconds 12] [--noise 0.25] [--seed 1]

For each trial a random stretch of one movie's subtitles is taken, a share of its words is
dropped or replaced (as speech-to-text would), and the matcher is asked where it is from.
A trial is correct when the right movie comes back within 10 seconds of the true spot.
"""
import argparse
import os
import random
import sqlite3
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from server.matcher import Index, match, tokenize  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--db", default=os.environ.get("SUBS_DB", "/opt/subindex/subs.db"))
ap.add_argument("--n", type=int, default=300)
ap.add_argument("--seconds", type=float, default=12)
ap.add_argument("--noise", type=float, default=0.25)
ap.add_argument("--seed", type=int, default=1)
args = ap.parse_args()

rng = random.Random(args.seed)
index = Index(args.db)
db = sqlite3.connect(f"file:{args.db}?mode=ro&immutable=1", uri=True)
movies = [r[0] for r in db.execute("select id from movies where cue_count > 200")]
filler = ["the", "a", "uh", "so", "and", "it", "was", "going", "there", "right", "like", "then"]

right = wrong = unmatched = skipped = 0
errors, took = [], []
while right + wrong + unmatched < args.n:
    movie = rng.choice(movies)
    cues = db.execute("select start_ms, end_ms, text from cues where movie_id=? order by start_ms", (movie,)).fetchall()
    i = rng.randrange(len(cues))
    t0 = cues[i][0]
    clip = [c for c in cues[i:] if c[0] < t0 + args.seconds * 1000]
    words = [w for c in clip for w in tokenize(c[2])]
    if len(words) < 8:            # a quiet stretch: nothing a transcriber could work with
        skipped += 1
        continue
    noisy = []
    for w in words:
        r = rng.random()
        if r < args.noise / 2:
            continue
        noisy.append(rng.choice(filler) if r < args.noise else w)
    truth = clip[-1][1]
    t = time.time()
    res = match(index, text=" ".join(noisy), clip_ms=int(args.seconds * 1000))
    took.append(time.time() - t)
    title = db.execute("select title from movies where id=?", (movie,)).fetchone()[0]
    if not res["matched"] or res["best"]["ambiguous"]:
        unmatched += 1
    elif res["best"]["title"] == title and abs(res["best"]["position_ms"] - truth) <= 10_000:
        right += 1
        errors.append(abs(res["best"]["position_ms"] - truth))
    else:
        wrong += 1
        print(f"WRONG: wanted {title} @{truth // 1000}s, got {res['best']['title']} @{res['best']['position_ms'] // 1000}s "
              f"conf {res['best']['confidence']} | {' '.join(noisy)[:90]}")

n = right + wrong + unmatched
errors.sort()
took.sort()
print(f"clips {n} ({args.seconds:g}s, noise {args.noise:g}) | correct {right} ({right / n:.1%}) | wrong {wrong} | "
      f"no match {unmatched} | quiet stretches skipped {skipped}")
if errors:
    print(f"timestamp error: median {errors[len(errors) // 2] / 1000:.1f}s, 90th pct {errors[int(len(errors) * .9)] / 1000:.1f}s")
print(f"lookup time: median {took[len(took) // 2] * 1000:.0f} ms, 95th pct {took[int(len(took) * .95)] * 1000:.0f} ms")
