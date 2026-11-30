# APEX WEB

Telegram Mini App with an interactive, clustered world map of public camera feeds.

## Camera catalogue

APEX WEB loads the curated [Live Environment Streams](https://github.com/william-ricchiuti/Live-Environment-Streams) dataset, pinned to **v4.0.0**. It contains approximately 6,903 public road-authority streams across the United States, Indonesia, Thailand, Norway, Taiwan and Germany. The upstream project reviews source terms, excludes feeds it cannot clear, and publishes the dataset under **CC BY 4.0**.

The app keeps only active entries with valid coordinates and supported public HTTPS stream URLs (HLS, MJPEG, MP4). Attribution supplied by each operator is displayed in the camera panel. The catalogue is fetched server-side and cached for six hours; the last known catalogue is kept in the container's temporary cache as a fallback.

This is a growing public-camera catalogue, not literally every camera on Earth. There is no single complete, free, legally reusable global live-video feed directory. The current open dataset covers six countries; it does not pretend that unlisted countries have cameras.

## Video playback

- HLS (.m3u8) via hls.js, with native HLS fallback for Safari.
- MJPEG via an image stream.
- MP4 via the browser video element.
- Source links remain available if a provider disables embedding, blocks cross-origin playback, or goes offline.

APEX WEB does not proxy, record, or redistribute the video itself. Streams are served by their public operators. A feed can be unavailable temporarily even if it was in the upstream active dataset.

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
- `GET /api/stats` — catalogue totals by country, category and stream type
- `GET /health` — health check

## VPS deployment

The Docker Compose service is deliberately isolated:
- Compose project: `apex-web`
- Container: `apex-web`
- Host binding: `127.0.0.1:5088`
- Container port: `5000`

It does not run `docker compose down`, prune images, restart Docker, or stop unrelated containers. The deployment workflow aborts if the selected host port is already occupied by another process/container.

The public HTTPS hostname is configured through the isolated APEX-WEB Nginx site. The existing APEX-AI route and other host services must remain untouched.
