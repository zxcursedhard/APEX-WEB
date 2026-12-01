import concurrent.futures
import hashlib
import json
import logging
import os
import threading
import time
import urllib.request
from flask import Flask, jsonify, render_template, request

app = Flask(__name__, static_folder="static", template_folder="templates")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("apex-web")

# Curated public camera feeds, released under CC BY 4.0.
# The upstream dataset reviews operator terms and excludes sources it could not clear.
DATA_VERSION = "v4.0.0"
DATA_COUNTRIES = ("US", "ID", "TH", "NO", "TW", "DE")
RUSSIA_DATA_URL = "https://raw.githubusercontent.com/Phaviwylera/godseye/main/data/regions/RU.json"
DATA_URL = (
    "https://raw.githubusercontent.com/william-ricchiuti/"
    "Live-Environment-Streams/" + DATA_VERSION + "/data/{country}.json"
)
SNAPSHOT_REVISION = "5d8960079fa8c964576ec4e76f8dd3201226fe24"
SNAPSHOT_URL = (
    "https://raw.githubusercontent.com/stuchapin909/Open-Eagle-Eye/"
    + SNAPSHOT_REVISION + "/cameras.json"
)
CACHE_SECONDS = 6 * 60 * 60
CACHE_FILE = "/tmp/apex-web-camera-catalog-v6.json"
ALLOWED_TYPES = {"hls", "mjpeg", "mp4", "image"}

_cache_lock = threading.Lock()
_camera_cache = []
_cache_time = 0.0
_cache_source = "not_loaded"
_cache_errors = []
_refresh_state_lock = threading.Lock()
_refresh_running = False
_refresh_last_attempt = 0.0


def _download_country(country):
    url = DATA_URL.format(country=country)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "APEX-WEB/2.0 (public-camera-map; contact: project-maintainer)",
            "Accept": "application/geo+json, application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=22) as response:
        raw = response.read(9 * 1024 * 1024 + 1)
    if len(raw) > 9 * 1024 * 1024:
        raise ValueError("dataset file too large: " + country)
    return country, json.loads(raw.decode("utf-8"))


def _normalise_feature(feature):
    geometry = feature.get("geometry") or {}
    coords = geometry.get("coordinates") or []
    props = feature.get("properties") or {}
    if len(coords) < 2:
        return None
    try:
        lng, lat = float(coords[0]), float(coords[1])
    except (TypeError, ValueError):
        return None
    if not (-180 <= lng <= 180 and -90 <= lat <= 90):
        return None
    if props.get("status") != "active":
        return None
    stream_type = (props.get("url_type") or "").lower()
    if stream_type not in ALLOWED_TYPES:
        return None
    stream_url = props.get("url") or ""
    if not stream_url.startswith("https://"):
        return None
    if props.get("source_url_requires"):
        return None
    name = (props.get("name") or props.get("display_name") or "Public camera").strip()
    raw_name = (props.get("name") or props.get("display_name") or "").strip()
    city = (props.get("city") or props.get("location") or "").strip()
    if not city and "|" in raw_name:
        city = raw_name.rsplit("|", 1)[-1].strip()
    country = (props.get("country_code") or "").upper()
    family = props.get("source_family") or "public_operator"
    stable = hashlib.sha1((family + "|" + stream_url).encode("utf-8")).hexdigest()[:14]
    return {
        "id": stable,
        "name": name,
        "city": city,
        "country": country,
        "lat": lat,
        "lng": lng,
        "category": props.get("environment") or props.get("scene_type") or "public",
        "stream_type": stream_type,
        "stream_url": stream_url,
        "source_url": stream_url,
        "attribution": props.get("attribution") or family,
        "source": family,
        "resolution": props.get("resolution"),
        "coordinates_quality": props.get("coordinates_quality") or "unknown",
        "last_verified": props.get("last_verified"),
        "status": "listed",
    }


def _download_snapshot_catalog():
    req = urllib.request.Request(
        SNAPSHOT_URL,
        headers={
            "User-Agent": "APEX-WEB/2.0 (public-camera-map)",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=35) as response:
        raw = response.read(22 * 1024 * 1024 + 1)
    if len(raw) > 22 * 1024 * 1024:
        raise ValueError("snapshot registry file too large")
    payload = json.loads(raw.decode("utf-8"))
    entries = payload.get("cameras", []) if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        raise ValueError("snapshot registry has an unexpected format")
    result = []
    for item in entries:
        if not isinstance(item, dict) or item.get("verified") is not True or item.get("auth") is True:
            continue
        coords = item.get("coordinates") or {}
        try:
            lat, lng = float(coords.get("lat")), float(coords.get("lng"))
        except (TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            continue
        url = item.get("url") or ""
        if not isinstance(url, str) or not url.startswith("https://"):
            continue
        name = (item.get("name") or "Public camera").strip()
        city = (item.get("city") or item.get("location") or item.get("country") or "Worldwide").strip()
        country = (item.get("country") or "").upper()
        camera_id = str(item.get("id") or hashlib.sha1(url.encode("utf-8")).hexdigest()[:14])
        result.append({
            "id": "oee-" + camera_id,
            "name": name,
            "city": city,
            "country": country,
            "lat": lat,
            "lng": lng,
            "category": item.get("category") or "public",
            "stream_type": "image",
            "stream_url": url,
            "source_url": url,
            "attribution": item.get("source") or "Open Eagle Eye public camera registry; original operator retains rights",
            "source": "open-eagle-eye",
            "resolution": None,
            "coordinates_quality": "registry",
            "last_verified": item.get("last_checked") or None,
            "status": "listed",
        })
    return result



def _download_russia_catalog():
    """Load the public Russia-only camera pack from the MIT-licensed Argus index."""
    req = urllib.request.Request(
        RUSSIA_DATA_URL,
        headers={"User-Agent": "APEX-WEB/2.1 (public-camera-map)", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=25) as response:
        raw = response.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("Russia camera registry is unexpectedly large")
    payload = json.loads(raw.decode("utf-8"))
    entries = payload.get("cams", []) if isinstance(payload, dict) else []
    if not isinstance(entries, list):
        raise ValueError("Russia camera registry has an unexpected format")
    result = []
    type_map = {"m3u8": "hls", "hls": "hls", "mp4": "mp4", "mjpeg": "mjpeg", "image": "image"}
    for item in entries:
        if not isinstance(item, dict):
            continue
        stream_type = type_map.get(str(item.get("stype") or "").lower())
        stream_url = item.get("stream") or ""
        if not stream_type or not isinstance(stream_url, str) or not stream_url.startswith("https://"):
            continue
        try:
            lat, lng = float(item.get("lat")), float(item.get("lon"))
        except (TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            continue
        if item.get("status") not in ("live", "unknown", None):
            continue
        camera_id = str(item.get("id") or hashlib.sha1(stream_url.encode("utf-8")).hexdigest()[:14])
        result.append({
            "id": "ru-" + camera_id,
            "name": (item.get("name") or "Публичная камера").strip(),
            "city": (item.get("place") or item.get("region") or "Россия").strip(),
            "country": "RU",
            "lat": lat,
            "lng": lng,
            "category": "traffic",
            "stream_type": stream_type,
            "stream_url": stream_url,
            "source_url": item.get("page") or stream_url,
            "attribution": item.get("attr") or "Argus global camera index (MIT); original operator retains rights",
            "source": "argus",
            "resolution": None,
            "coordinates_quality": "registry",
            "last_verified": None,
            "status": "listed",
        })
    return result

def _read_disk_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as file:
            payload = json.load(file)
        items = payload.get("cameras") or []
        if items:
            return items
    except (OSError, ValueError, TypeError):
        pass
    return []


def _write_disk_cache(items):
    try:
        temp = CACHE_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as file:
            json.dump({"cameras": items, "saved_at": int(time.time())}, file, separators=(",", ":"))
        os.replace(temp, CACHE_FILE)
    except OSError as exc:
        log.warning("Could not persist camera cache: %s", exc)


def start_catalog_refresh():
    """Start catalog loading outside the HTTP request so mobile clients never wait for upstream downloads."""
    global _refresh_running, _refresh_last_attempt, _camera_cache, _cache_source
    with _refresh_state_lock:
        if _refresh_running:
            return
        if _camera_cache and time.time() - _cache_time < CACHE_SECONDS:
            return
        _refresh_running = True
        _refresh_last_attempt = time.time()

    def worker():
        global _refresh_running, _camera_cache, _cache_source
        try:
            if not _camera_cache:
                disk = _read_disk_cache()
                if disk:
                    _camera_cache = disk
                    _cache_source = "disk-cache"
            get_camera_catalog(force=True)
        except Exception:
            log.exception("Background camera catalog refresh failed")
        finally:
            with _refresh_state_lock:
                _refresh_running = False

    threading.Thread(target=worker, name="camera-catalog-refresh", daemon=True).start()


def catalog_snapshot():
    start_catalog_refresh()
    # List/dict assignment is atomic in CPython; the refresh swaps the complete list only after parsing.
    items = _camera_cache
    return items, _cache_source, list(_cache_errors), _refresh_running


def get_camera_catalog(force=False):
    global _camera_cache, _cache_time, _cache_source, _cache_errors
    with _cache_lock:
        if _camera_cache and not force and time.time() - _cache_time < CACHE_SECONDS:
            return _camera_cache, _cache_source, list(_cache_errors)

        if not _camera_cache:
            disk = _read_disk_cache()
            if disk:
                _camera_cache = disk
                _cache_source = "disk-cache"

        try:
            loaded = []
            errors = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
                futures = {
                    pool.submit(_download_country, country): ("video", country)
                    for country in DATA_COUNTRIES
                }
                futures[pool.submit(_download_snapshot_catalog)] = ("snapshot", "Open Eagle Eye")
                futures[pool.submit(_download_russia_catalog)] = ("russia", "Russia / Argus")
                for future in concurrent.futures.as_completed(futures):
                    kind, label = futures[future]
                    try:
                        if kind in ("snapshot", "russia"):
                            loaded.extend(future.result())
                            continue
                        _, payload = future.result()
                        for feature in payload.get("features", []):
                            camera = _normalise_feature(feature)
                            if camera:
                                loaded.append(camera)
                    except Exception as exc:
                        errors.append(label + ": " + str(exc)[:180])
            # Prefer real video when two catalogues happen to reference the same stream URL.
            deduped = {}
            for item in loaded:
                key = item["stream_url"]
                previous = deduped.get(key)
                if previous is None or (previous["stream_type"] == "image" and item["stream_type"] != "image"):
                    deduped[key] = item
            loaded = list(deduped.values())
            # A partial catalog is useful, but never replace a larger known-good cache with an empty result.
            if loaded:
                _camera_cache = loaded
                _cache_time = time.time()
                _cache_source = "Live Environment Streams + Open Eagle Eye"
                _cache_errors = errors
                _write_disk_cache(_camera_cache)
                log.info("Loaded %s public cameras (%s video, %s snapshot)", len(_camera_cache),
                         sum(1 for item in _camera_cache if item["stream_type"] != "image"),
                         sum(1 for item in _camera_cache if item["stream_type"] == "image"))
            elif not _camera_cache:
                _cache_errors = errors or ["Upstream camera catalog returned no usable feeds"]
        except Exception as exc:
            _cache_errors = [str(exc)[:240]]
            log.exception("Camera catalog refresh failed")

        return _camera_cache, _cache_source, list(_cache_errors)


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/cameras")
def cameras():
    items, source, errors, loading = catalog_snapshot()
    query = (request.args.get("q") or "").strip().casefold()
    country = (request.args.get("country") or "").strip().upper()
    category = (request.args.get("category") or "").strip().casefold()

    filtered = items
    if country:
        filtered = [item for item in filtered if item["country"] == country]
    if category:
        filtered = [item for item in filtered if item["category"].casefold() == category]
    if query:
        filtered = [
            item for item in filtered
            if query in (item["name"] + " " + item["city"] + " " + item["country"] + " " + item["category"]).casefold()
        ]

    try:
        offset = max(0, int(request.args.get("offset", "0")))
        limit = min(50000, max(1, int(request.args.get("limit", "50000"))))
    except ValueError:
        offset, limit = 0, 10000

    countries = sorted({item["country"] for item in items if item["country"]})
    categories = sorted({item["category"] for item in items if item["category"]})
    return jsonify({
        "ok": bool(items),
        "loading": loading and not bool(items),
        "count": len(filtered),
        "total": len(items),
        "countries": countries,
        "categories": categories,
        "source": source,
        "errors": errors,
        "license": "source-specific; see per-camera attribution",
        "cameras": filtered[offset:offset + limit],
    })


@app.get("/api/catalog-status")
def catalog_status():
    items, source, errors, loading = catalog_snapshot()
    return jsonify({
        "ok": bool(items),
        "loading": loading,
        "total": len(items),
        "source": source,
        "errors": errors,
        "refresh_running": _refresh_running,
        "last_attempt": int(_refresh_last_attempt) if _refresh_last_attempt else None,
        "video": sum(1 for item in items if item.get("stream_type") != "image"),
        "snapshots": sum(1 for item in items if item.get("stream_type") == "image"),
    })


@app.get("/api/stats")
def stats():
    items, source, errors, loading = catalog_snapshot()
    by_country = {}
    by_category = {}
    by_type = {}
    by_source = {}
    for item in items:
        by_country[item["country"]] = by_country.get(item["country"], 0) + 1
        by_category[item["category"]] = by_category.get(item["category"], 0) + 1
        by_type[item["stream_type"]] = by_type.get(item["stream_type"], 0) + 1
        by_source[item["source"]] = by_source.get(item["source"], 0) + 1
    return jsonify({
        "ok": bool(items),
        "loading": loading and not bool(items),
        "total": len(items),
        "countries": len(by_country),
        "by_country": by_country,
        "by_category": by_category,
        "by_type": by_type,
        "by_source": by_source,
        "source": source,
        "errors": errors,
    })


@app.get("/health")
def health():
    return jsonify({"ok": True, "service": "apex-web", "catalog": "lazy-loaded"})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
