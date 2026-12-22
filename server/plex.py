"""Act on a match in Plex: set the resume point, and start playback on a player if one answers.

Needs PLEX_TOKEN. The server address is looked up at plex.tv from the token and the server's
machine id (stored in the index), so it keeps working when the home IP changes; PLEX_URL
overrides the lookup.

What is known to work, and what is not (tested 2026-12-22 against server 1.43.6):
  * Resume point: a "stopped" timeline report with a time makes the movie the first item in
    Continue Watching at that time. Works from anywhere, no player needed.
  * Playback: the server relays remote-control commands only to players it lists under
    /clients. The 2026 Apple TV app has not always advertised itself as a player, so this
    step reports "no player visible" when the app is closed or not advertising.
"""
import os
import threading
import time
from urllib.parse import quote, urlparse

import requests

TOKEN = os.environ.get("PLEX_TOKEN", "")
FIXED_URL = os.environ.get("PLEX_URL", "").rstrip("/")
DEFAULT_PLAYER = os.environ.get("PLEX_PLAYER", "")
CLIENT_ID = "plexshazam-service"
HEADERS = {"X-Plex-Client-Identifier": CLIENT_ID, "X-Plex-Product": "plexShazam", "X-Plex-Device-Name": "plexShazam",
           "Accept": "application/json"}
PLAYER_WAIT_S = 12            # how long to wait for the player to show up after its app is opened
MIN_RESUME_MS = 61_000        # the server ignores resume points in the first minute

_http = requests.Session()     # keeps the connection to the server open between calls
_lock = threading.Lock()
_server = {"at": 0, "machine": None, "url": None, "local": None}
_command_id = 0


class PlexError(Exception):
    pass


def configured():
    return bool(TOKEN)


def _get(url, timeout=8, **kw):
    headers = dict(HEADERS, **kw.pop("headers", {}))
    headers["X-Plex-Token"] = TOKEN
    return _http.request(kw.pop("method", "GET"), url, headers=headers, timeout=timeout, **kw)


def server(machine_id):
    """Base URL of the Plex server with this machine id, plus its LAN address for players."""
    with _lock:
        if _server["url"] and _server["machine"] == machine_id and time.time() - _server["at"] < 3600:
            return _server["url"], _server["local"]
    if FIXED_URL:
        url, local = FIXED_URL, FIXED_URL
    else:
        try:
            r = _get("https://plex.tv/api/v2/resources?includeHttps=1&includeRelay=1", timeout=10)
            r.raise_for_status()
            found = next((d for d in r.json() if d.get("clientIdentifier") == machine_id), None)
        except Exception as e:
            raise PlexError(f"could not look up the server at plex.tv ({type(e).__name__})")
        if not found:
            raise PlexError("this Plex account does not have the server the index was built from")
        conns = found.get("connections", [])
        # direct connections first, the relay last; among them, the first one that answers
        order = sorted((c for c in conns if not c.get("local")), key=lambda c: bool(c.get("relay")))
        url = None
        for c in order:
            try:
                if _get(c["uri"] + "/identity", timeout=5).status_code == 200:
                    url = c["uri"]
                    break
            except requests.RequestException:
                continue
        if not url:
            raise PlexError("the Plex server did not answer on any of its addresses")
        local = next((c["uri"] for c in conns if c.get("local") and not c["address"].startswith("172.")), url)
    with _lock:
        _server.update(at=time.time(), machine=machine_id, url=url, local=local)
    return url, local


def forget_server():
    with _lock:
        _server["url"] = None


def set_resume(machine_id, rating_key, position_ms):
    """Make the movie show under Continue Watching at position_ms. Returns the stored position."""
    url, _ = server(machine_id)
    try:
        meta = _get(f"{url}/library/metadata/{rating_key}").json()["MediaContainer"]["Metadata"][0]
    except Exception as e:
        forget_server()
        raise PlexError(f"could not read the movie from Plex ({type(e).__name__})")
    duration = int(meta.get("duration") or 0)
    position_ms = max(int(position_ms), MIN_RESUME_MS)
    if duration:
        position_ms = min(position_ms, duration - 60_000)     # too close to the end would mark it watched
    key = quote(f"/library/metadata/{rating_key}", safe="")
    r = _get(f"{url}/:/timeline?ratingKey={rating_key}&key={key}&state=stopped&time={position_ms}"
             f"&duration={duration}&identifier=com.plexapp.plugins.library")
    if r.status_code != 200:
        raise PlexError(f"Plex refused the resume point (HTTP {r.status_code})")
    stored = _get(f"{url}/library/metadata/{rating_key}").json()["MediaContainer"]["Metadata"][0].get("viewOffset")
    if stored is None or abs(int(stored) - position_ms) > 2000:
        raise PlexError("Plex accepted the request but did not store the resume point")
    return int(stored)


def players(machine_id):
    """Players the server can relay commands to right now."""
    url, _ = server(machine_id)
    try:
        items = _get(f"{url}/clients").json()["MediaContainer"].get("Server", [])
    except Exception as e:
        forget_server()
        raise PlexError(f"could not list players ({type(e).__name__})")
    return [{"name": c.get("name"), "id": c.get("machineIdentifier"), "product": c.get("product"),
             "device": c.get("deviceClass") or c.get("device"), "capabilities": c.get("protocolCapabilities") or ""}
            for c in items]


def _pick(found, wanted):
    wanted = (wanted or DEFAULT_PLAYER).strip().lower()
    usable = [p for p in found if "playback" in p["capabilities"] or not p["capabilities"]]
    if wanted:
        return next((p for p in usable if wanted in ((p["name"] or "").lower(), (p["id"] or "").lower())), None)
    return usable[0] if len(usable) == 1 else None


def play(machine_id, rating_key, position_ms, player=None, wait_s=PLAYER_WAIT_S):
    """Start the movie at position_ms on a player. Returns the player's name."""
    global _command_id
    url, local = server(machine_id)
    deadline = time.time() + wait_s
    while True:
        found = players(machine_id)
        target = _pick(found, player)
        if target or time.time() >= deadline:
            break
        time.sleep(1.5)
    if not target:
        names = ", ".join(p["name"] or "?" for p in found)
        if not found:
            raise PlexError("no player visible to the Plex server (is the Plex app open on the TV?)")
        raise PlexError(f"could not choose a player; visible: {names}" if not (player or DEFAULT_PLAYER)
                        else f"player not visible; visible: {names}")

    uri = quote(f"server://{machine_id}/com.plexapp.plugins.library/library/metadata/{rating_key}", safe="")
    q = _get(f"{url}/playQueues?type=video&uri={uri}&continuous=0&repeat=0&shuffle=0&own=1&includeChapters=1", method="POST")
    if q.status_code != 200:
        raise PlexError(f"Plex would not create a play queue (HTTP {q.status_code})")
    queue_id = q.json()["MediaContainer"]["playQueueID"]

    at = urlparse(local)
    with _lock:
        _command_id += 1
        command = _command_id
    params = {
        "providerIdentifier": "com.plexapp.plugins.library", "machineIdentifier": machine_id,
        "protocol": at.scheme, "address": at.hostname, "port": at.port or 32400, "token": TOKEN,
        "key": f"/library/metadata/{rating_key}", "offset": int(position_ms), "type": "video",
        "containerKey": f"/playQueues/{queue_id}?window=100&own=1", "commandID": command,
    }
    r = _get(f"{url}/player/playback/playMedia", params=params, timeout=15,
             headers={"X-Plex-Target-Client-Identifier": target["id"]})
    if r.status_code != 200:
        raise PlexError(f"{target['name']} did not accept the play command (HTTP {r.status_code})")
    return target["name"]


def act(action, machine_id, rating_key, position_ms, player=None):
    """Run the requested action ("resume" or "play"). Never raises; returns what happened."""
    out = {"requested": action}
    if not configured():
        out["error"] = "Plex is not configured on the server"
        return out
    if not rating_key or not machine_id:
        out["error"] = "this movie is not linked to a Plex item"
        return out
    started = time.time()
    try:
        stored = set_resume(machine_id, rating_key, position_ms)
        out["resume"] = {"ok": True, "position_ms": stored}
    except PlexError as e:
        out["resume"] = {"ok": False, "detail": str(e)}
    except Exception as e:
        out["resume"] = {"ok": False, "detail": f"unexpected {type(e).__name__}"}
    if action == "play":
        try:
            # the movie kept running while the resume point was being set
            name = play(machine_id, rating_key, position_ms + int((time.time() - started) * 1000), player)
            out["playback"] = {"ok": True, "player": name}
        except PlexError as e:
            out["playback"] = {"ok": False, "detail": str(e)}
        except Exception as e:
            out["playback"] = {"ok": False, "detail": f"unexpected {type(e).__name__}"}
    return out


def status(machine_id):
    """For the admin page: is Plex reachable, and which players could be driven right now."""
    if not configured():
        return {"configured": False}
    try:
        url, _ = server(machine_id)
        return {"configured": True, "reachable": True, "relay": ":8443" in url, "players": players(machine_id)}
    except PlexError as e:
        return {"configured": True, "reachable": False, "detail": str(e)}
