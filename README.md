# Media Extractor API

`GET /extract?url=<video link>`, or `POST /extract` with `{"url": "<video link>"}`, with header `X-API-Key: <API_KEY>`
returns title, thumbnail, direct `formats` and ready `downloads` links.

`downloads[].url` streams the file through this server (video as mp4, audio as mp3).
The links are signed and expire after one hour, so they need no key.

Direct `formats[].url` links may be tied to the server's IP (YouTube), so prefer `downloads`.

`GET /health` needs no key.

Variables: `API_KEY` (required), `MAX_FILE_MB` (500), `MAX_DURATION_SECONDS` (10800),
`MAX_CONCURRENT_DOWNLOADS` (3), `LINK_TTL_SECONDS` (3600).
