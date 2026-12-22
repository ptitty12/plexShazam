# iPhone Shortcut

Action names can differ slightly between iOS versions; treat them as a guide.

1. **Record Audio** — Audio Quality: Normal. Start Recording: Immediately. Finish Recording: After Time, 10 seconds.
2. **Get Contents of URL**
   - URL: `https://plazam.ptaylor.dev/identify`
   - Method: POST
   - Request Body: Form, with one field named `audio`, type File, value *Recorded Audio*
   - No headers are needed.
3. **Get Dictionary Value** — Get Value for `summary` in *Contents of URL*.
4. **Show Result** (or **Speak Text**) — the summary, for example "The Matrix (1999) at 0:28:36".

## Continue the movie in Plex

To also line the movie up in Plex, add a second form field in step 2: `action` = `play` (type Text). Optionally a third, `player` = the player's name as Plex shows it, for example `Apple TV`.

- The resume point is always set, so the movie is the first item in Continue Watching at the right time.
- If the Plex app on the TV is open and the server can reach it, the movie also starts there. To give it the best chance, put an **Open App** action for Plex on the Apple TV (from the Apple TV Remote actions) *before* **Record Audio**, so the app is up by the time the answer arrives. Starting playback this way has not been seen working yet; the summary says what happened either way.

Use `action` = `resume` to set the resume point only.

Optional: after step 2, get the value for `movie.plex.app_url` and pass it to **Open URLs** to open that movie in the Plex app. That link opens the movie's page; it does not seek to the timestamp.

The same request from a terminal:

```
curl -F audio=@clip.m4a https://plazam.ptaylor.dev/identify
```

Tips

- Ten seconds with clear dialogue is usually enough. Music, action scenes and silence give the transcriber nothing to work with; the answer is then "No confident match" or "No speech heard".
- `matched` is false when the service is not sure, and `movie.ambiguous` is true when two movies fit almost equally well. Check both before acting on the result automatically.
