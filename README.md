# APEX WEB

Telegram Mini App with an interactive dark world map and camera cards.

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
- `GET /api/cameras` — camera list
- `GET /health` — health check

## VPS deployment

The Docker Compose service is deliberately isolated:
- Compose project: `apex-web`
- Container: `apex-web`
- Host binding: `127.0.0.1:5088`
- Container port: `5000`

It does not run `docker compose down`, prune images, restart Docker, or stop unrelated containers. The deployment workflow aborts if the selected host port is already occupied by another process/container.

The camera coordinates and YouTube IDs are starter entries. Public streams can change, become private, or disallow embedding; verify each stream before presenting it as a guaranteed live feed.

## Telegram

Configure the Mini App URL in BotFather after the app is reachable over HTTPS. Telegram Mini Apps require a public HTTPS URL.

## Deployment health check

The isolated APEX WEB service exposes its local health endpoint at `http://127.0.0.1:5088/health`.
