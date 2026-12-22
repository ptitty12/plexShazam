"""HTTP service: audio or transcript in, movie + timestamp out.

  POST /identify   audio (multipart field "audio"/"file", or the raw request body)
  POST /match      {"text": "..."} or form field "text"  (transcript made elsewhere)
  GET  /health     index and model status (no auth)
  GET  /           small test page

Every endpoint except /health and the test page needs the token from the API_TOKEN
environment variable, sent as "Authorization: Bearer <token>" or "X-Api-Key: <token>".
"""
import hmac
import io
import os
import threading
import time
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from .matcher import Index, match

DB_PATH = os.environ.get("SUBS_DB", "/data/subs.db")
API_TOKEN = os.environ.get("API_TOKEN", "")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "base.en")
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


def check_auth(request):
    if not API_TOKEN:
        raise HTTPException(503, "API_TOKEN is not set on the server")
    sent = request.headers.get("x-api-key") or ""
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        sent = auth[7:].strip()
    if not hmac.compare_digest(sent.encode(), API_TOKEN.encode()):
        raise HTTPException(401, "missing or wrong token")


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
    return {"ok": True, "index": stats, "whisper_model": WHISPER_MODEL, "auth_configured": bool(API_TOKEN)}


@app.post("/match")
async def match_text(request: Request):
    received = time.time()
    check_auth(request)
    ctype = request.headers.get("content-type", "")
    if "json" in ctype:
        try:
            payload = await request.json()
        except Exception:
            raise HTTPException(400, "body is not valid JSON")
        payload = payload if isinstance(payload, dict) else {}
    elif "form" in ctype:
        payload = dict(await request.form())
    else:
        payload = {"text": (await request.body()).decode("utf-8", "replace")}
    text = str(payload.get("text") or "")[:5000]
    if not text.strip():
        raise HTTPException(400, 'send the transcript as "text"')
    try:
        clip_ms = int(float(payload.get("clip_seconds") or 0) * 1000) or None
    except (TypeError, ValueError):
        clip_ms = None
    return present(match(index, text=text, clip_ms=clip_ms), received, clip_ms)


@app.post("/identify")
async def identify(request: Request):
    received = time.time()
    check_auth(request)
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_AUDIO_BYTES + 4096:
        raise HTTPException(413, "upload too large")
    if "multipart" in request.headers.get("content-type", ""):
        form = await request.form()
        upload = form.get("audio") or form.get("file")
        if upload is None or isinstance(upload, str):
            raise HTTPException(400, 'send the recording as form field "audio"')
        data = await upload.read()
    else:
        data = await request.body()
    if not data:
        raise HTTPException(400, "empty upload")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(413, "upload too large")
    from starlette.concurrency import run_in_threadpool
    text, words, clip_ms = await run_in_threadpool(transcribe, data)
    result = await run_in_threadpool(match, index, None, words, clip_ms)
    return present(result, received, clip_ms, transcript=text)


@app.get("/")
def page():
    return FileResponse(os.path.join(HERE, "static", "index.html"))
