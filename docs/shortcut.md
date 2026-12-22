# iPhone Shortcut

This recipe has not been run on a phone yet; treat the action names as a guide.

You need the service address and the access token (`API_TOKEN`).

1. **Record Audio** — Audio Quality: Normal. Start Recording: Immediately. Finish Recording: After Time, 10 seconds.
2. **Get Contents of URL**
   - URL: `https://<service address>/identify`
   - Method: POST
   - Headers: `X-Api-Key` = the token
   - Request Body: Form, with one field named `audio`, type File, value *Recorded Audio*
3. **Get Dictionary Value** — Get Value for `summary` in *Contents of URL*.
4. **Show Result** (or **Speak Text**) — the summary, for example "The Matrix (1999) at 0:28:36".

Optional: after step 2, get the value for `movie.plex.app_url` and pass it to **Open URLs** to open that movie in the Plex app. That link opens the movie's page; it does not seek to the timestamp.

Tips

- Ten seconds with clear dialogue is usually enough. Music, action scenes and silence give the transcriber nothing to work with; the answer is then "No confident match" or "No speech heard".
- `matched` is false when the service is not sure, and `movie.ambiguous` is true when two movies fit almost equally well. Check both before acting on the result automatically.
- To transcribe on the phone instead, send the text to `/match` as JSON: `{"text": "...", "clip_seconds": 10}`.
