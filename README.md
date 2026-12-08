# APEX AI — WINLINE Value Scanner

APEX-WEB is being repurposed from a public-camera map into a Winline odds-analysis dashboard with private Telegram alerts.

## Features
- Read odds from an authorized JSON API or local JSON file.
- Calculate EV = model probability × decimal odds − 1.
- Calculate no-vig market probability and probability edge.
- Filter by MIN_EV and MIN_EDGE; deduplicate signals; store SQLite history.
- Send Telegram messages and display a mobile-first dark dashboard.
- No automatic bet placement.

## Winline data access
A public official Winline odds API has not been verified by this project. Do not invent endpoints or bypass authentication, CAPTCHA, rate limits, or other controls. Set ODDS_FEED_URL only to a data source you are authorized to use.

## Model requirement
This program is an EV scanner, not a trained sports prediction model. Every outcome must include an independent model_probability and model_source. Do not derive model_probability from the same odds being evaluated: that makes EV circular and invalid. Validate a real model with calibration, out-of-sample backtesting, closing-line comparisons, and realistic market/limit assumptions before using real money.

## Feed format
The JSON root contains events[]. Each event has event_id, sport, league, home, away, markets[]. Each market has market and outcomes[]. Each outcome has selection, decimal odds (>1), model_probability (0..1), and model_source. Optional model_version is supported. See odds.example.json; its values are demo-only, not a tip or live odds.

## Setup
1. Copy .env.example to .env.
2. Set PANEL_PASSWORD and SESSION_SECRET to long random values.
3. Set TELEGRAM_BOT_TOKEN. For direct delivery set TELEGRAM_CHAT_ID. Alternatively set TELEGRAM_ALLOWED_USER_IDS to your numeric Telegram user ID and send /start privately to the bot; the app will bind that private chat. Without an allow-list, automatic binding is disabled.
4. Set ODDS_FEED_URL and optional ODDS_API_TOKEN, or place odds.json in the persistent /data volume.
5. Run: docker compose up -d --build.

Dashboard is served at localhost:5088 behind the existing APEX-WEB HTTPS reverse proxy. Health endpoint: /health.

## VPS safety
The service remains isolated as Compose project apex-web, container apex-web, localhost port 5088, volume apex-web-data. Deployment must only run docker compose -p apex-web up -d --build. Do not stop TITAN, APEX AI, Docker, or unrelated containers. Preserve the existing .env and persistent volume when deploying.

## Risk note
Positive theoretical EV is not a guarantee of positive ROI. Odds can move, feeds can be delayed, markets can be limited or voided, and model estimates can be wrong. Start in paper mode and keep a complete results log.
