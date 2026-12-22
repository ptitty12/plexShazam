"""HTTP service: audio or transcript in, movie + timestamp out.

  POST /identify   audio (multipart field "audio"/"file", or the raw request body)
                   optional: action=resume|play and player=<name>, as form fields or in the URL
  GET  /health     index and model status
  GET  /           small test page
  GET  /admin      history of past requests (password from ADMIN_PASSWORD, any user name)

Identification needs no login: anyone who knows the address can use it. Audio is the only
way in; the service does not accept typed dialogue.
"""
import base64
import hmac
import html
import io
import os
import threading
import time
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import history, plex
from .matcher import Index, match

DB_PATH = os.environ.get("SUBS_DB", "/data/subs.db")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "base.en")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
MAX_AUDIO_BYTES = int(os.environ.get("MAX_AUDIO_MB", "15")) * 1024 * 1024
MAX_AUDIO_SECONDS = 60
HERE = os.path.dirname(os.path.abspath(__file__))

app = FastAPI(title="plexShazam", docs_url=None, redoc_url=None, openapi_url=None)
index = Index(DB_PATH)
_model = None
_model_lock = threading.Lock()


def model():
    global _model
    with _model_lock:
        if _model is None:
            from faster_whisper import WhisperModel
            _model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8",
                                  cpu_threads=int(os.environ.get("WHISPER_THREADS", "2")))
        return _model


def clock(ms):
    s = int(ms // 1000)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def present(result, received_at, clip_ms=None, transcript=None):
    """Shape the matcher's result for clients; adds Plex links and a 'now' position."""
    machine = dict(index.conn().execute("select k, v from meta")).get("plex_machine_id")

    def movie(a):
        out = {
            "title": a["title"], "year": a["year"],
            "position_ms": a["position_ms"], "position": clock(a["position_ms"]),
            "confidence": a["confidence"], "aligned_words": a["aligned_words"],
            "duration_ms": a["duration_ms"], "tmdb_id": a["tmdb_id"], "imdb_id": a["imdb_id"],
            "matched_text": a["matched_text"],
        }
        if a.get("plex_rating_key") and machine:
            key = quote(f"/library/metadata/{a['plex_rating_key']}", safe="")
            out["plex"] = {
                "rating_key": a["plex_rating_key"], "machine_id": machine,
                "app_url": f"plex://preplay/?metadataKey={key}&server={machine}",
                "web_url": f"https://app.plex.tv/desktop/#!/server/{machine}/details?key={key}",
            }
        return out

    body = {"matched": result["matched"], "query_words": result["query_words"]}
    if transcript is not None:
        body["transcript"] = transcript
    if clip_ms:
        body["clip_ms"] = clip_ms
    if result["best"]:
        best = movie(result["best"])
        best["ambiguous"] = result["best"]["ambiguous"]
        # position_ms is where the movie was when the recording ended; the movie kept
        # playing while the clip was uploaded and processed.
        elapsed = int((time.time() - received_at) * 1000)
        now = best["position_ms"] + elapsed
        if best["duration_ms"]:
            now = min(now, best["duration_ms"])
        best["now_ms"], best["now"] = now, clock(now)
        body["movie"] = best
        body["alternatives"] = [movie(a) for a in result["alternatives"]]
        if result["matched"]:
            body["summary"] = f"{best['title']} ({best['year']}) at {best['now']}"
        else:
            body["summary"] = "No confident match"
    else:
        body["summary"] = "No match" if result["query_words"] else "No speech heard"
    body["took_ms"] = int((time.time() - received_at) * 1000)
    return body


def transcribe(data):
    import av
    try:
        with av.open(io.BytesIO(data)) as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                raise HTTPException(400, "no audio track in the upload")
            seconds = float(container.duration / av.time_base) if container.duration else None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "could not read the upload as audio")
    if seconds and seconds > MAX_AUDIO_SECONDS:
        raise HTTPException(413, f"clip is {seconds:.0f}s; the limit is {MAX_AUDIO_SECONDS}s")
    m = model()
    with _model_lock:                       # one transcription at a time: the box has two cores
        segments, info = m.transcribe(io.BytesIO(data), language="en", beam_size=5, word_timestamps=True,
                                      condition_on_previous_text=False, vad_filter=False)
        words, text = [], []
        for seg in segments:
            text.append(seg.text.strip())
            for w in seg.words or []:
                words.append((w.word, int(w.start * 1000)))
    return " ".join(text), words, int(info.duration * 1000)


@app.get("/health")
def health():
    try:
        stats = index.stats()
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"index unavailable: {type(e).__name__}"}, status_code=503)
    return {"ok": True, "index": stats, "whisper_model": WHISPER_MODEL}


def plex_action(action, player, body, received_at):
    """Set the resume point / start playback for a confident match."""
    movie = body.get("movie") or {}
    if not body["matched"]:
        return {"requested": action, "skipped": "no confident match"}
    if movie.get("ambiguous"):
        return {"requested": action, "skipped": "two movies fit almost equally well"}
    ids = movie.get("plex") or {}
    # where the movie is by now: the position at the end of the clip plus everything since
    now_ms = movie["position_ms"] + int((time.time() - received_at) * 1000)
    return plex.act(action, ids.get("machine_id"), ids.get("rating_key"), now_ms, player)


def plex_summary(result):
    if result.get("skipped") or result.get("error"):
        return f". Plex: nothing done ({result.get('skipped') or result.get('error')})"
    parts = []
    play = result.get("playback")
    if play and play["ok"]:
        parts.append(f"playing on {play['player']}")
    resume = result.get("resume") or {}
    if resume.get("ok"):
        parts.append("resume point set" if not (play and play["ok"]) else "resume point set too")
    else:
        parts.append(f"resume point failed ({resume.get('detail')})")
    if play and not play["ok"]:
        parts.append(f"could not start playback ({play['detail']})")
    return ". Plex: " + ", ".join(parts)


@app.post("/identify")
async def identify(request: Request):
    received = time.time()
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_AUDIO_BYTES + 4096:
        raise HTTPException(413, "upload too large")
    if "multipart" in request.headers.get("content-type", ""):
        form = await request.form()
        upload = form.get("audio") or form.get("file")
        if upload is None or isinstance(upload, str):
            raise HTTPException(400, 'send the recording as form field "audio"')
        data = await upload.read()
        options = {k: v for k, v in form.items() if isinstance(v, str)}
    else:
        data = await request.body()
        options = {}
    if not data:
        raise HTTPException(400, "empty upload")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(413, "upload too large")
    action = str(options.get("action") or request.query_params.get("action") or "").strip().lower()
    player = str(options.get("player") or request.query_params.get("player") or "").strip()[:100]
    if action not in ("", "resume", "play"):
        raise HTTPException(400, 'action must be "resume" or "play"')
    from starlette.concurrency import run_in_threadpool
    text, words, clip_ms = await run_in_threadpool(transcribe, data)
    result = await run_in_threadpool(match, index, None, words, clip_ms)
    body = present(result, received, clip_ms, transcript=text)
    if action:
        body["plex_action"] = await run_in_threadpool(plex_action, action, player, body, received)
        body["summary"] += plex_summary(body["plex_action"])
        body["took_ms"] = int((time.time() - received) * 1000)
    await run_in_threadpool(history.record, body, request.client.host if request.client else None)
    return body


def check_admin(request):
    if not ADMIN_PASSWORD:
        raise HTTPException(503, "ADMIN_PASSWORD is not set on the server")
    sent = ""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("basic "):
        try:
            sent = base64.b64decode(auth[6:]).decode("utf-8", "replace").partition(":")[2]
        except Exception:
            sent = ""
    if not hmac.compare_digest(sent.encode(), ADMIN_PASSWORD.encode()):
        if sent:
            time.sleep(1)                   # slow down guessing
        raise HTTPException(401, "password required", headers={"WWW-Authenticate": 'Basic realm="plexShazam admin"'})


ADMIN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex"><title>plexShazam history</title>
<style>
  :root { color-scheme: light dark; --bg:#f6f5f2; --fg:#1c1b19; --mut:#6b6862; --card:#fff; --line:#dcd9d2; --ok:#2f7d4f; --no:#a8452f; }
  @media (prefers-color-scheme: dark) { :root { --bg:#161513; --fg:#ecebe7; --mut:#9a968e; --card:#201f1c; --line:#35332e; --ok:#6cc08d; --no:#e58a6e; } }
  body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.45 system-ui, sans-serif; }
  main { max-width:70rem; margin:0 auto; padding:1.5rem 1rem 3rem; }
  h1 { font-size:1.4rem; margin:0 0 .2rem; } p { color:var(--mut); margin:0 0 1.2rem; }
  .wrap { overflow-x:auto; border:1px solid var(--line); border-radius:.6rem; background:var(--card); }
  table { border-collapse:collapse; width:100%; min-width:46rem; }
  th, td { text-align:left; padding:.5rem .7rem; border-bottom:1px solid var(--line); vertical-align:top; }
  th { font-size:.78rem; text-transform:uppercase; letter-spacing:.04em; color:var(--mut); white-space:nowrap; }
  tr:last-child td { border-bottom:0; }
  td.n { white-space:nowrap; font-variant-numeric:tabular-nums; }
  td.heard { color:var(--mut); min-width:16rem; overflow-wrap:anywhere; }
  .ok { color:var(--ok); font-weight:600; } .no { color:var(--no); font-weight:600; }
</style></head><body><main>
<h1>plexShazam history</h1>
<p>__SUMMARY__</p>
<p>__PLEX__</p>
<div class="wrap"><table>
<thead><tr><th>When</th><th>Result</th><th>At</th><th>Confidence</th><th>Plex</th><th>Heard</th><th>Clip</th><th>Took</th><th>From</th></tr></thead>
<tbody>__ROWS__</tbody></table></div>
</main>
<script>document.querySelectorAll("time").forEach(t => t.textContent = new Date(t.dateTime).toLocaleString());</script>
</body></html>"""


@app.get("/admin")
def admin(request: Request):
    check_admin(request)
    data = history.recent(200)
    e = html.escape
    rows = []
    for r in data["rows"]:
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["at"]))
        if r["matched"]:
            result = f'<span class="ok">{e(r["title"] or "")} ({r["year"]})</span>' + (" · toss-up" if r["ambiguous"] else "")
            at = clock(r["position_ms"] or 0)
        else:
            result = f'<span class="no">{e(r["summary"] or "No match")}</span>'
            if r["title"]:
                result += f'<br><small>closest: {e(r["title"])} ({r["year"]})</small>'
            at = ""
        conf = f'{r["confidence"] * 100:.0f}%' if r["confidence"] is not None else ""
        clip = f'{r["clip_ms"] / 1000:.0f} s' if r["clip_ms"] else ""
        rows.append(f'<tr><td class="n"><time datetime="{iso}">{iso}</time></td><td>{result}</td><td class="n">{at}</td>'
                    f'<td class="n">{conf}</td><td>{e(r.get("action") or "")}</td><td class="heard">{e(r["transcript"] or "")}</td><td class="n">{clip}</td>'
                    f'<td class="n">{(r["took_ms"] or 0) / 1000:.1f} s</td><td class="n">{e(r["client"] or "")}</td></tr>')
    if not rows:
        rows.append('<tr><td colspan="9">Nothing yet. Requests appear here as they come in.</td></tr>')
    shown = len(data["rows"])
    summary = f'{data["total"]} requests, {data["matched"]} matched.' + (f" Showing the latest {shown}." if data["total"] > shown else "")
    machine = dict(index.conn().execute("select k, v from meta")).get("plex_machine_id")
    st = plex.status(machine)
    if not st["configured"]:
        plex_line = "Plex: not configured (no PLEX_TOKEN)."
    elif not st["reachable"]:
        plex_line = f"Plex: server not reachable ({e(st['detail'])})."
    else:
        names = ", ".join(e(f"{p['name']} ({p['product']})") for p in st["players"]) or "none"
        plex_line = (f"Plex: server reachable{' through the relay' if st['relay'] else ''}. "
                     f"Players that can be started remotely right now: {names}.")
    return HTMLResponse(ADMIN_PAGE.replace("__SUMMARY__", summary).replace("__PLEX__", plex_line).replace("__ROWS__", "".join(rows)),
                        headers={"Cache-Control": "no-store"})


@app.get("/")
def page():
    return FileResponse(os.path.join(HERE, "static", "index.html"))
