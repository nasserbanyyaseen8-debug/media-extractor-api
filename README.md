# Media Extractor API

`GET /extract?url=<video link>`, or `POST /extract` with `{"url": "<video link>"}` returns title, thumbnail, direct `sources` and ready `downloads` links. The Genius Media mobile client uses this public endpoint without shipping the private server key.

`downloads[].url` streams the file through this server (video as mp4, audio as mp3).
The links are signed and expire after one hour, so they need no key.

Direct `sources[].url` links may be tied to the server's IP (YouTube), so prefer `downloads`.

`GET /health` needs no key.

Variables: `API_KEY` (required), `MAX_FILE_MB` (500), `MAX_DURATION_SECONDS` (10800),
`MAX_CONCURRENT_DOWNLOADS` (3), `LINK_TTL_SECONDS` (3600).

The same `/extract` response carries `variants` for the Genius Media iOS app. Variant download URLs are signed with `API_KEY` and expire after `LINK_TTL_SECONDS`, so the app does not need the private key. `/extract` is public and protected by a basic per-instance request limit (`RATE_LIMIT_MAX_REQUESTS`, default 6 per `RATE_LIMIT_WINDOW_SECONDS`, default 60). For production use with multiple replicas, configure a shared edge/WAF rate limit as well.
