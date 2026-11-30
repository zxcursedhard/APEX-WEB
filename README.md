# APEX WEB

Telegram Mini App with a clustered world map of public cameras.

## Camera catalogue

APEX WEB combines two public registries:

1. [Live Environment Streams](https://github.com/william-ricchiuti/Live-Environment-Streams), pinned to v4.0.0: approximately 6,903 public road-authority video streams across the United States, Indonesia, Thailand, Norway, Taiwan and Germany. The upstream dataset is CC BY 4.0 and includes operator attribution.
2. [Open Eagle Eye](https://github.com/stuchapin909/Open-Eagle-Eye), pinned to commit 5d8960079fa8c964576ec4e76f8dd3201226fe24: a registry of roughly 30,000 validated public camera snapshots across eleven countries. Only entries marked verified, without authentication, with valid coordinates and HTTPS image URLs are included. These are still images, not video. Original camera operators retain rights to their feeds; the panel links directly to the source and identifies the registry.

The combined catalogue is downloaded server-side and cached for six hours. It is not a census of literally every camera on Earth: public coverage depends on what agencies and operators publish in reusable, accessible formats. Some regions have much denser public camera networks than others.

## Video and image playback

- HLS (.m3u8) via hls.js, with native HLS fallback for Safari.
- MJPEG via an image stream.
- MP4 via the browser video element.
- Public JPEG/PNG snapshots via an image element.
- Source links remain available if a provider disables embedding, blocks cross-origin playback, or goes offline.

APEX WEB does not proxy, record, or redistribute the video itself. Streams and snapshots are loaded directly from public operators. A feed can be unavailable temporarily even if it was marked active or verified in an upstream registry.

## Local run

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open http://127.0.0.1:5000.

## API

- `GET /` — web application
- `GET /api/cameras` — public camera catalogue (optional `q`, `country`, `category`, `limit`, `offset`)
- `GET /api/stats` — catalogue totals by country, category, stream type and source
- `GET /health` — health check

## VPS deployment

The Docker Compose service is deliberately isolated:
- Compose project: `apex-web`
- Container: `apex-web`
- Host binding: `127.0.0.1:5088`
- Container port: `5000`

It does not run `docker compose down`, prune images, restart Docker, or stop unrelated containers. The deployment workflow aborts if the selected host port is already occupied by another process/container.

The public HTTPS hostname is configured through the isolated APEX-WEB Nginx site. The existing APEX-AI route and other host services must remain untouched.
