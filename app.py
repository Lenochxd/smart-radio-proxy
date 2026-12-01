"""
Smart Radio Proxy
==================
A thin reverse proxy that sits between your Subsonic clients (Feishin,
Symfonium, etc.) and Navidrome.

- Every request is passed straight through to Navidrome, UNCHANGED.
- getSimilarSongs / getSimilarSongs2 (with or without the .view suffix) are
  intercepted: instead of Navidrome's native (weak) similarity, we ask
  AudioMuse-AI for a pool of sonically similar candidates, fetch each
  candidate's rating/metadata from Navidrome, and return a re-ranked list
  that favours songs you've rated highly and (optionally) songs Last.fm
  also considers similar.

Point your client's server URL at this proxy instead of Navidrome directly.
Everything else (streaming, art, playlists, scrobbling...) behaves exactly
as before, since it's just forwarded.

Run:
    pip install fastapi httpx uvicorn
    uvicorn app:app --host 0.0.0.0 --port 4534

Env vars: see .env.example
"""

import os
import time
import asyncio
import logging
from typing import Any
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("smart-radio")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
NAVIDROME_URL = os.environ.get("NAVIDROME_URL", "http://localhost:4533").rstrip("/")
AUDIOMUSE_URL = os.environ.get("AUDIOMUSE_URL", "http://localhost:8000").rstrip("/")
print(f"{NAVIDROME_URL=}")
print(f"{AUDIOMUSE_URL=}")

CANDIDATE_POOL = int(os.environ.get("CANDIDATE_POOL", "80"))
DEFAULT_COUNT = int(os.environ.get("DEFAULT_COUNT", "20"))

SIMILARITY_WEIGHT = float(os.environ.get("SIMILARITY_WEIGHT", "0.65"))
RATING_WEIGHT = float(os.environ.get("RATING_WEIGHT", "0.35"))
UNRATED_SCORE = float(os.environ.get("UNRATED_SCORE", "0.6"))  # neutral-ish default
EXCLUDE_RATING_AT_OR_BELOW = int(os.environ.get("EXCLUDE_RATING_AT_OR_BELOW", "1"))

LASTFM_API_KEY = os.environ.get("LASTFM_API_KEY", "")
LASTFM_WEIGHT = float(os.environ.get("LASTFM_WEIGHT", "0.15"))

AVOID_REPEAT_WINDOW = int(os.environ.get("AVOID_REPEAT_WINDOW", "25"))

app = FastAPI()
client = httpx.AsyncClient(timeout=15.0)

# in-memory "recently served" ring buffer, per seed-independent (simple v1)
_recent_served: list[str] = []


def _remember_served(ids: list[str]) -> None:
    _recent_served.extend(ids)
    if len(_recent_served) > AVOID_REPEAT_WINDOW:
        del _recent_served[:-AVOID_REPEAT_WINDOW]


SIMILAR_PATHS = {
    "getsimilarsongs", "getsimilarsongs.view",
    "getsimilarsongs2", "getsimilarsongs2.view",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
async def navidrome_get(path: str, params: dict) -> dict:
    r = await client.get(f"{NAVIDROME_URL}/rest/{path}", params=params)
    r.raise_for_status()
    return r.json()


REQUEST_DROP_HEADERS = {"host", "content-length", "connection", "transfer-encoding"}
RESPONSE_DROP_HEADERS = {"connection", "keep-alive", "transfer-encoding"}
# Navidrome sends SSE keepalives every 15s, so the read timeout must be longer than that.
UPSTREAM_TIMEOUT = httpx.Timeout(15.0, read=120.0)


async def forward(request: Request, url: str, body: bytes) -> Response:
    headers = {k: v for k, v in request.headers.items() if k.lower() not in REQUEST_DROP_HEADERS}
    # Navidrome builds absolute URLs (e.g. album art in getAlbumInfo) from these headers,
    # so they must describe the address clients use, not the internal Navidrome address.
    headers.setdefault("x-forwarded-host", request.headers.get("host", ""))
    headers.setdefault("x-forwarded-proto", request.url.scheme)
    upstream = client.build_request(request.method, url, params=request.query_params,
                                    content=body, headers=headers, timeout=UPSTREAM_TIMEOUT)
    r = await client.send(upstream, stream=True)
    # Stream instead of buffering, so SSE (/api/events) and large media work.
    # Raw bytes are relayed, so Content-Encoding stays and the browser decodes it.
    headers = {k: v for k, v in r.headers.items() if k.lower() not in RESPONSE_DROP_HEADERS}
    return StreamingResponse(r.aiter_raw(), status_code=r.status_code, headers=headers,
                             background=BackgroundTask(r.aclose))


async def fetch_song(song_id: str, base_params: dict) -> dict | None:
    params = dict(base_params)
    params["id"] = song_id
    params["f"] = "json"
    try:
        data = await navidrome_get("getSong", params)
        resp = data.get("subsonic-response", {})
        if resp.get("status") != "ok":
            return None
        return resp.get("song")
    except Exception as e:  # noqa: BLE001
        log.warning("getSong failed for %s: %s", song_id, e)
        return None


async def fetch_audiomuse_candidates(item_id: str, n: int) -> list[dict]:
    params = {
        "item_id": item_id,
        "n": n,
        "eliminate_duplicates": "true",
        "radius_similarity": "true",
    }
    r = await client.get(f"{AUDIOMUSE_URL}/api/similar_tracks", params=params)
    r.raise_for_status()
    data = r.json()
    # Be defensive about the exact response shape.
    if isinstance(data, dict):
        data = data.get("results") or data.get("tracks") or data.get("similar_tracks") or []
    return data if isinstance(data, list) else []


async def fetch_lastfm_similar(artist: str, title: str) -> set[tuple[str, str]]:
    if not LASTFM_API_KEY:
        return set()
    params = {
        "method": "track.getsimilar",
        "artist": artist,
        "track": title,
        "api_key": LASTFM_API_KEY,
        "format": "json",
        "limit": 50,
    }
    try:
        r = await client.get("http://ws.audioscrobbler.com/2.0/", params=params)
        r.raise_for_status()
        data = r.json()
        tracks = data.get("similartracks", {}).get("track", [])
        return {
            (t.get("artist", {}).get("name", "").strip().lower(), t.get("name", "").strip().lower())
            for t in tracks
        }
    except Exception as e:  # noqa: BLE001
        log.warning("Last.fm lookup failed: %s", e)
        return set()


def candidate_item_id(cand: dict) -> str | None:
    for key in ("item_id", "id", "song_id", "track_id"):
        if key in cand:
            return str(cand[key])
    return None


def candidate_distance(cand: dict) -> float:
    for key in ("distance", "score", "dist"):
        if key in cand:
            try:
                return float(cand[key])
            except (TypeError, ValueError):
                pass
    return 1.0


# ---------------------------------------------------------------------------
# The intercepted endpoint
# ---------------------------------------------------------------------------
async def smart_similar_songs(params: dict, endpoint_key: str) -> Response:
    seed_id = params.get("id")
    requested_count = int(params.get("count", DEFAULT_COUNT))
    wants_xml = params.get("f", "xml").lower() != "json"

    if not seed_id:
        return JSONResponse({"error": "missing id"}, status_code=400)

    # If the response format isn't JSON, we fall back to native Navidrome
    # behaviour for now (keeps the proxy simple; JSON covers Feishin and
    # most modern Subsonic/OpenSubsonic clients).
    if wants_xml:
        r = await client.get(
            f"{NAVIDROME_URL}/rest/{endpoint_key}",
            params=params,
        )
        return Response(content=r.content, status_code=r.status_code,
                         media_type=r.headers.get("content-type"))

    # 1. Confirm the seed is a song (if not, just pass through — e.g. artist radio)
    seed_song = await fetch_song(seed_id, params)
    if seed_song is None:
        data = await navidrome_get(endpoint_key, params)
        return JSONResponse(data)

    seed_artist = seed_song.get("artist", "")
    seed_title = seed_song.get("title", "")

    # 2. Get a big pool of sonic candidates from AudioMuse-AI
    try:
        candidates = await fetch_audiomuse_candidates(seed_id, CANDIDATE_POOL)
    except Exception as e:  # noqa: BLE001
        log.warning("AudioMuse-AI unreachable (%s); falling back to native similarity", e)
        data = await navidrome_get(endpoint_key, params)
        return JSONResponse(data)

    cand_ids = [cid for c in candidates if (cid := candidate_item_id(c)) and cid != seed_id]
    if not cand_ids:
        return JSONResponse({"subsonic-response": {"status": "ok", "version": "1.16.1", endpoint_key: {}}})

    distances = {candidate_item_id(c): candidate_distance(c) for c in candidates}

    # 3. Optional Last.fm cross-check (adds confidence, doesn't gate results)
    lastfm_pairs = await fetch_lastfm_similar(seed_artist, seed_title) if LASTFM_API_KEY else set()

    # 4. Fetch Navidrome metadata/rating for every candidate, in parallel
    songs = await asyncio.gather(*(fetch_song(cid, params) for cid in cand_ids))

    scored: list[tuple[float, dict]] = []
    for cid, song in zip(cand_ids, songs):
        if song is None:
            continue
        if cid in _recent_served:
            continue
        rating = int(song.get("userRating", 0) or 0)
        if rating and rating <= EXCLUDE_RATING_AT_OR_BELOW:
            continue  # respect your 1-star "never again" songs

        sim_score = 1.0 / (1.0 + distances.get(cid, 1.0))
        rating_score = (rating / 5.0) if rating else UNRATED_SCORE

        bonus = 0.0
        if lastfm_pairs:
            pair = (song.get("artist", "").strip().lower(), song.get("title", "").strip().lower())
            if pair in lastfm_pairs:
                bonus = LASTFM_WEIGHT

        final = SIMILARITY_WEIGHT * sim_score + RATING_WEIGHT * rating_score + bonus
        scored.append((final, song))

    scored.sort(key=lambda t: t[0], reverse=True)
    top = [s for _, s in scored[:requested_count]]
    _remember_served([s["id"] for s in top])

    key = "similarSongs2" if endpoint_key.startswith("getsimilarsongs2") else "similarSongs"
    return JSONResponse({
        "subsonic-response": {
            "status": "ok",
            "version": "1.16.1",
            "type": "smart-radio-proxy",
            key: {"song": top},
        }
    })


# ---------------------------------------------------------------------------
# Catch-all passthrough + router for the intercepted endpoints
# ---------------------------------------------------------------------------
@app.api_route("/rest/{path:path}", methods=["GET", "POST", "OPTIONS"])
async def rest_router(path: str, request: Request):
    key = path.lower()
    body = await request.body()

    if request.method != "OPTIONS" and key in SIMILAR_PATHS:
        # Subsonic clients often send POST parameters as a form body, not in the query string
        params = dict(parse_qsl(body.decode("utf-8", "replace"))) if request.method == "POST" else {}
        params.update(request.query_params)
        return await smart_similar_songs(params, key.replace(".view", ""))

    # transparent passthrough for everything else (streaming, art, playlists...)
    return await forward(request, f"{NAVIDROME_URL}/rest/{path}", body)


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "time": time.time()}


# Navidrome's native API (/auth/login, /api/...) and anything else outside
# /rest is forwarded untouched. Must stay below the routes above.
@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
async def catch_all_passthrough(path: str, request: Request):
    body = await request.body()
    return await forward(request, f"{NAVIDROME_URL}/{path}", body)
