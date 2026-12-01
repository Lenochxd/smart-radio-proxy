# Smart Radio Proxy

A small reverse proxy that gives Navidrome/Feishin (or any Subsonic client)
Spotify-style "next song" radio: sonic similarity from **AudioMuse-AI**,
re-ranked by **your star ratings** (and optionally cross-checked against
**Last.fm**).

It does not replace Navidrome or AudioMuse-AI — it sits in front of
Navidrome and quietly improves exactly two endpoints.

```
Feishin / Symfonium / any Subsonic client
            │  (points here instead of Navidrome)
            ▼
   ┌─────────────────────────┐
   │   Smart Radio Proxy      │
   │                          │
   │  getSimilarSongs(2)  ────┼──► AudioMuse-AI  (/api/similar_tracks)
   │        │                 │         │
   │        │                 │         ▼
   │        │                 │   sonic candidate pool
   │        │                 │         │
   │        │                 │         ▼
   │        └─────────────────┼──► Navidrome getSong (rating, metadata)
   │                          │         │
   │                          │         ▼
   │                          │   score + rerank + filter
   │                          │
   │  everything else   ──────┼──► Navidrome (untouched passthrough)
   └─────────────────────────┘
```

## Why this exists

Navidrome's native "Instant Mix" / Feishin's "Track Radio" calls the
Subsonic `getSimilarSongs` / `getSimilarSongs2` endpoints. Without help,
that similarity is weak (genre/tag based). AudioMuse-AI already does great
*sonic* analysis but has no idea which songs you've rated 5 stars and
which you never want to hear again. This proxy is the missing glue:

1. Intercepts `getSimilarSongs` / `getSimilarSongs2` only.
2. Asks AudioMuse-AI for a big pool of sonically similar candidates.
3. Pulls each candidate's rating/metadata straight from Navidrome.
4. Scores and re-ranks: `similarity_weight × sonic_score + rating_weight × rating_score (+ optional Last.fm bonus)`.
5. Drops anything rated 1 star.
6. Returns the re-ranked list in the same shape the client expected.
7. Every other request (streaming, art, playlists, scrobbling, auth, search…) is forwarded to Navidrome unmodified.

## Requirements

- An existing stack with Navidrome and AudioMuse-AI reachable from this service (same Docker network, or any URL the container can reach).
- Docker, or Python 3.11+ if you'd rather run it bare.
- Songs rated via Navidrome's 1–5 star rating (not the separate "favorite/star" toggle).

## Setup

### 1. Configure

```bash
cp .env.example .env
```

Edit `.env`:

| Variable | What it does | Default |
|---|---|---|
| `NAVIDROME_URL` | Navidrome's internal URL | `http://navidrome:4533` |
| `AUDIOMUSE_URL` | AudioMuse-AI's internal URL | `http://audiomuse-ai:8000` |
| `CANDIDATE_POOL` | How many sonic candidates to pull before reranking | `80` |
| `DEFAULT_COUNT` | How many songs to return if the client doesn't specify | `20` |
| `SIMILARITY_WEIGHT` | Weight given to AudioMuse-AI's sonic score | `0.65` |
| `RATING_WEIGHT` | Weight given to your star rating | `0.35` |
| `UNRATED_SCORE` | Score (0–1) assigned to songs you haven't rated | `0.6` |
| `EXCLUDE_RATING_AT_OR_BELOW` | Ratings at/below this are excluded entirely | `1` |
| `LASTFM_API_KEY` | Optional. Free key from [last.fm/api](https://www.last.fm/api/account/create) | *(empty = disabled)* |
| `LASTFM_WEIGHT` | Bonus added when Last.fm also thinks a candidate is similar | `0.15` |
| `AVOID_REPEAT_WINDOW` | How many recently-served songs to avoid repeating | `25` |

The two weights don't need to sum to 1, but it's easiest to reason about the scores if they do.

### 2. Add it to your compose stack

Merge the contents of `docker-compose.snippet.yml` into your existing `docker-compose.yml` (alongside `navidrome`, `audiomuse-ai`, etc.), then:

```bash
docker compose pull smart-radio-proxy
docker compose up -d smart-radio-proxy
```

The image is published to GitHub Container Registry by CI on every push to `main` (tagged `latest`) and on `v*` tags. If you'd rather build it yourself, replace the `image:` line in the snippet with `build: <path-to-this-repo>`.

Or run it without Docker:

```bash
pip install -r requirements.txt
export $(cat .env | xargs)   # or use a proper env loader
uvicorn app:app --host 0.0.0.0 --port 4534
```

### 3. Point your client at the proxy

In Feishin (and any other Subsonic/OpenSubsonic client), change the **server URL** from Navidrome's address to the proxy's, e.g.:

```
http://<your-host>:4534
```

Same username/password/token as before — nothing else changes. Streaming, art, playlists, and scrobbling all still hit Navidrome directly via the passthrough.

### 4. Verify it's working

```bash
curl http://<your-host>:4534/healthz
```

Then in Feishin, play a song and trigger **Track Radio**. Watch the proxy's logs:

```bash
docker compose logs -f smart-radio-proxy
```

You should see it querying AudioMuse-AI, then fetching ratings from Navidrome for each candidate, before returning the final list.

## Tuning

- **Suggestions feel too "safe"/predictable** → raise `SIMILARITY_WEIGHT`, lower `RATING_WEIGHT`.
- **Suggestions ignore your ratings too much** → raise `RATING_WEIGHT`, raise `UNRATED_SCORE` down a bit so rated songs stand out more.
- **Want a stricter cutoff than just excluding 1-star** → set `EXCLUDE_RATING_AT_OR_BELOW=2`.
- **Pool feels repetitive across sessions** → raise `AVOID_REPEAT_WINDOW`.
- **Want more confidence from outside your library** → set a `LASTFM_API_KEY` and raise `LASTFM_WEIGHT` slightly. This is a bonus signal, not a filter — it never overrides AudioMuse-AI's core sonic ranking.

## Known limitations

- Only reranks **JSON** Subsonic responses (`f=json`), which covers Feishin and most modern OpenSubsonic clients. XML requests (`f=xml`, the default if `f` is omitted) fall back to native Navidrome behavior untouched.
- If the seed `id` passed to `getSimilarSongs(2)` isn't a song (e.g. an artist-only "Radio" call), the proxy detects that and passes the request straight through to Navidrome rather than guessing.
- Recently-served tracking is in-memory and per-process — it resets on restart and isn't shared across multiple simultaneous listeners. Fine for a single-user/household setup; would need a shared store (Redis, etc.) for a true multi-user deployment.
- If AudioMuse-AI is unreachable or errors, the proxy logs a warning and falls back to Navidrome's native similarity rather than failing the request.

## Possible extensions

- **Discovery mixes**: AudioMuse-AI's "Sonic Fingerprint" feature builds a taste profile from your whole listening history — good for a periodic (e.g. weekly) "Discover"-style playlist, generated separately from this real-time radio proxy.
- **Auto-fill gaps**: when Last.fm surfaces a similar track that isn't in your library, hand it to Soulsync to fetch automatically.
- **Shared recent-history store**: swap the in-memory list for Redis if more than one person/device uses the radio at once.
