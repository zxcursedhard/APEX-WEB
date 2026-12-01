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
POCKETWORLD_QUERY_URL = "https://pocketworld.org/api/webcam-directory/query"
FAMELACK_RU_URL = "https://raw.githubusercontent.com/famelack/famelack-data/main/webcams/countries/ru.json"
DATA_URL = (
    "https://raw.githubusercontent.com/william-ricchiuti/"
    "Live-Environment-Streams/" + DATA_VERSION + "/data/{country}.json"
)
SNAPSHOT_REVISION = "5d8960079fa8c964576ec4e76f8dd3201226fe24"
# Open Eagle Eye stores its 32k registry in Git LFS. raw.githubusercontent.com only
# returns the tiny LFS pointer; GitHub's Contents API with this Accept header
# resolves the actual object.
SNAPSHOT_API_URL = (
    "https://api.github.com/repos/stuchapin909/Open-Eagle-Eye/contents/"
    "cameras.json?ref=" + SNAPSHOT_REVISION
)
CACHE_SECONDS = 30 * 60
CACHE_FILE = os.environ.get("CAMERA_CACHE_FILE", "/data/apex-web-camera-catalog-v9.json")
ALLOWED_TYPES = {"hls", "mjpeg", "mp4", "image"}

_cache_lock = threading.Lock()
_camera_cache = []
_cache_time = 0.0
_cache_source = "not_loaded"
_cache_errors = []
_refresh_state_lock = threading.Lock()
_refresh_running = False
_refresh_last_attempt = 0.0
_cache_loaded = False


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
        SNAPSHOT_API_URL,
        headers={
            "User-Agent": "APEX-WEB/2.5 (public-camera-map; Open-Eagle-Eye registry integration)",
            "Accept": "application/vnd.github.raw+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=75) as response:
        raw = response.read(80 * 1024 * 1024 + 1)
    if len(raw) > 80 * 1024 * 1024:
        raise ValueError("Open Eagle Eye registry exceeds the 80 MiB safety limit")
    if raw.startswith(b"version https://git-lfs.github.com/spec/v1"):
        raise ValueError("GitHub returned an LFS pointer instead of the camera registry")
    payload = json.loads(raw.decode("utf-8"))
    entries = payload.get("cameras", []) if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        raise ValueError("Open Eagle Eye registry has an unexpected format")

    result = []
    skipped_auth = 0
    for item in entries:
        if not isinstance(item, dict):
            continue
        auth = item.get("auth") or {}
        auth_required = (
            auth is True
            or (isinstance(auth, dict) and bool(auth.get("key_required")))
            or bool(item.get("auth_required"))
        )
        if auth_required or item.get("verified") is False:
            skipped_auth += 1
            continue
        coords = item.get("coordinates") or {}
        if not isinstance(coords, dict):
            continue
        try:
            lat = float(coords.get("lat", item.get("lat")))
            lng = float(coords.get("lng", item.get("lng", item.get("lon"))))
        except (TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            continue
        url = item.get("url") or item.get("feed_url") or item.get("image_url") or ""
        if not isinstance(url, str) or not url.startswith("https://"):
            continue

        name = str(item.get("name") or "Public camera").strip()
        city = str(item.get("city") or item.get("location") or item.get("country") or "Worldwide").strip()
        country = str(item.get("country") or "").upper()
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
            "attribution": item.get("source") or "Open Eagle Eye; original public-camera operator retains rights",
            "source": "open-eagle-eye",
            "resolution": item.get("resolution"),
            "coordinates_quality": "registry",
            "last_verified": item.get("last_checked") or None,
            "status": "listed",
            "refresh_seconds": 60,
        })
    log.info("Open Eagle Eye registry: %s usable snapshots; %s auth-restricted/missing verification records skipped",
             len(result), skipped_auth)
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
    city_names = {
        "moscow": "Москва", "vladivostok": "Владивосток",
        "novosibirsk": "Новосибирск", "astrakhan": "Астрахань",
        "mezhdurechensk": "Междуреченск", "myski": "Мыски",
        "saint petersburg": "Санкт-Петербург",
    }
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
        place = (item.get("place") or item.get("region") or "Россия").strip()
        city = city_names.get(place.casefold(), place)
        result.append({
            "id": "ru-" + camera_id,
            "name": (item.get("name") or "Публичная камера").strip(),
            "city": city,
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


def _download_famelack_russia():
    """Import geolocatable Russia YouTube webcams from Famelack's MIT dataset."""
    req = urllib.request.Request(
        FAMELACK_RU_URL,
        headers={"User-Agent": "APEX-WEB/2.3 (public-camera-map)", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=22) as response:
        raw = response.read(3 * 1024 * 1024 + 1)
    if len(raw) > 3 * 1024 * 1024:
        raise ValueError("Famelack Russia webcam dataset is too large")
    entries = json.loads(raw.decode("utf-8"))
    if not isinstance(entries, list):
        raise ValueError("Famelack Russia webcam dataset has an unexpected format")

    # Famelack's public webcam records contain YouTube embeds but no coordinates.
    # Only recognizable landmarks/cities are placed, and positions are explicitly approximate.
    locations = [
        ("cruiser aurora", "Санкт-Петербург", 59.9553, 30.3378, "landmark"),
        ("dzerzhinsky city district", "Дзержинский", 55.63, 37.85, "city"),
        ("fontanka square", "Санкт-Петербург", 59.9275, 30.3474, "city"),
        ("gakkelevskaya street", "Санкт-Петербург", 60.0054, 30.2565, "city"),
        ("griboedov canal", "Санкт-Петербург", 59.9310, 30.3180, "landmark"),
        ("hotel indigo", "Санкт-Петербург", 59.9395, 30.3095, "landmark"),
        ("lensk", "Ленск", 60.7250, 114.9270, "city"),
        ("metro gostiny dvor", "Санкт-Петербург", 59.9346, 30.3318, "landmark"),
        ("nevskiy avenue", "Санкт-Петербург", 59.9346, 30.3318, "landmark"),
        ("palace bridge", "Санкт-Петербург", 59.9404, 30.3084, "landmark"),
        ("palace embankment", "Санкт-Петербург", 59.9443, 30.3188, "landmark"),
        ("prospekt prosveshcheniya", "Санкт-Петербург", 60.0515, 30.3335, "city"),
        ("saint petersburg", "Санкт-Петербург", 59.9343, 30.3351, "city"),
        ("st. isaac", "Санкт-Петербург", 59.9335, 30.3061, "landmark"),
        ("st. petersburg", "Санкт-Петербург", 59.9343, 30.3351, "city"),
        ("solikamsk", "Соликамск", 59.6480, 56.7710, "city"),
        ("tatarstan eastern imperial eagles", "Татарстан", 55.5, 50.5, "region"),
    ]
    result = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "Публичная камера").strip()
        low_name = name.casefold()
        location = next((entry for entry in locations if entry[0] in low_name), None)
        if not location:
            continue
        sources = item.get("sources") if isinstance(item.get("sources"), dict) else {}
        youtube = sources.get("youtube") or []
        if isinstance(youtube, str):
            youtube = [youtube]
        if not isinstance(youtube, list) or not youtube:
            continue
        url = youtube[0]
        if not isinstance(url, str) or not url.startswith("https://"):
            continue
        video_id = url.split("/embed/", 1)[1].split("?", 1)[0].split("&", 1)[0] if "/embed/" in url else ""
        if not video_id:
            continue
        _, city, lat, lng, quality = location
        result.append({
            "id": "famelack-ru-" + str(item.get("nanoid") or hashlib.sha1(url.encode("utf-8")).hexdigest()[:14]),
            "name": name, "city": city, "country": "RU", "lat": lat, "lng": lng,
            "category": "city", "stream_type": "youtube", "youtube_id": video_id,
            "stream_url": url, "source_url": url,
            "attribution": "Famelack dataset (MIT); YouTube publisher retains video rights",
            "source": "famelack", "resolution": None,
            "coordinates_quality": quality + "-level approximate",
            "last_verified": None, "status": "listed",
        })
    if not result:
        raise ValueError("Famelack Russia dataset had no geolocatable supported webcam entries")
    return result



def _direct_camera_seeds():
    """Known direct HLS addresses supplied for public camera listings."""
    return [
        {"id":"seed-vladivostok-square","name":"Владивосток — центральная площадь","city":"Владивосток","country":"RU","lat":43.1155,"lng":131.8855,"category":"city","stream_type":"hls","stream_url":"https://hls7.vladlink.ru/live/vlcam_42/playlist.m3u8","source_url":"https://hls7.vladlink.ru/live/vlcam_42/playlist.m3u8","attribution":"Vladlink; original operator retains rights","source":"vladlink","resolution":None,"coordinates_quality":"city-level","last_verified":None,"status":"listed"},
        {"id":"seed-vladivostok-golden-bridge","name":"Владивосток — Золотой мост","city":"Владивосток","country":"RU","lat":43.1056,"lng":131.9004,"category":"city","stream_type":"hls","stream_url":"https://hls7.vladlink.ru/live/vlcam_117/playlist.m3u8","source_url":"https://hls7.vladlink.ru/live/vlcam_117/playlist.m3u8","attribution":"Vladlink; original operator retains rights","source":"vladlink","resolution":None,"coordinates_quality":"city-level","last_verified":None,"status":"listed"},
        {"id":"seed-earthcam-times-square","name":"New York — Times Square (EarthCam)","city":"New York","country":"US","lat":40.7580,"lng":-73.9855,"category":"city","stream_type":"hls","stream_url":"https://videos3.earthcam.com/fecnetwork/hdtimes10.flv/chunklist_w860796899.m3u8","source_url":"https://www.earthcam.com/","attribution":"EarthCam; original operator retains rights","source":"earthcam","resolution":None,"coordinates_quality":"city-level","last_verified":None,"status":"listed"},
        {"id":"seed-earthcam-abbey-road","name":"London — Abbey Road (EarthCam)","city":"London","country":"GB","lat":51.5320,"lng":-0.1777,"category":"city","stream_type":"hls","stream_url":"https://videos.earthcam.com/fecnetwork/AbbeyRoadHD1.flv/chunklist_w1165791991.m3u8","source_url":"https://www.earthcam.com/","attribution":"EarthCam; original operator retains rights","source":"earthcam","resolution":None,"coordinates_quality":"city-level","last_verified":None,"status":"listed"},
        {"id":"seed-earthcam-moscow-skyline","name":"Москва — Moscow Skyline Cam (EarthCam)","city":"Москва","country":"RU","lat":55.7262,"lng":37.5636,"category":"city","stream_type":"hls","stream_url":"https://videos-3.earthcam.com/fecnetwork/moscowHD1.flv/playlist.m3u8","source_url":"https://opencam.live/cameras/russia/moscow/moscow-skyline-cam-699cce","attribution":"EarthCam stream via OpenCam; original operator retains rights","source":"earthcam-opencam","resolution":"800x450","coordinates_quality":"camera-level","last_verified":"2026-11-22","status":"listed"},
        {"id":"opencam-moscow-city","name":"Москва — Moscow City (каталог OpenCam)","city":"Москва","country":"RU","lat":55.7500,"lng":37.5624,"category":"webcam","stream_type":"external","stream_url":"https://opencam.live/cameras/russia/moscow/moscow-city-ee81da","source_url":"https://opencam.live/cameras/russia/moscow/moscow-city-ee81da","attribution":"OpenCam directory; view and playback at source; original operator retains rights","source":"opencam-directory","resolution":"400x224","coordinates_quality":"camera-level (OpenCam published coordinates)","last_verified":"2026-11-30","status":"source_only"},
        {"id":"opencam-moscow-sky-camera","name":"Москва — Moscow Sky Camera (снимок)","city":"Москва","country":"RU","lat":55.7558,"lng":37.6173,"category":"webcam","stream_type":"external","stream_url":"https://opencam.live/cameras/russia/moscow/moscow-sky-camera-757b20","source_url":"https://opencam.live/cameras/russia/moscow/moscow-sky-camera-757b20","attribution":"OpenCam directory; view and playback at source; original operator retains rights","resolution":"1920x1080","coordinates_quality":"camera-level (OpenCam published coordinates)","last_verified":"2026-11-30","status":"source_only"},
    ]



def _read_disk_cache():
    global _cache_time
    candidates = [CACHE_FILE, "/tmp/apex-web-camera-catalog-v7.json"]
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as file:
                payload = json.load(file)
            items = payload.get("cameras") or []
            if items:
                _cache_time = float(payload.get("saved_at") or 0)
                return items
        except (OSError, ValueError, TypeError):
            continue
    return []


def _write_disk_cache(items):
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        temp = CACHE_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as file:
            json.dump({"cameras": items, "saved_at": int(_cache_time) if _cache_time else 0}, file, separators=(",", ":"))
        os.replace(temp, CACHE_FILE)
    except OSError as exc:
        log.warning("Could not persist camera cache: %s", exc)


def _dedupe_cameras(items):
    by_url = {}
    for item in items:
        url = item.get("stream_url") or item.get("source_url") or item.get("id")
        if not url:
            continue
        previous = by_url.get(url)
        priority = {"hls": 5, "mjpeg": 5, "mp4": 5, "youtube": 5, "image": 3, "external": 1}
        if previous is None or priority.get(item.get("stream_type"), 0) > priority.get(previous.get("stream_type"), 0):
            by_url[url] = item
    return list(by_url.values())


def _ensure_cache_loaded():
    global _cache_loaded, _camera_cache, _cache_source
    if _cache_loaded:
        return
    with _cache_lock:
        if _cache_loaded:
            return
        disk = _read_disk_cache()
        if disk:
            _camera_cache = disk
            _cache_source = "persistent-disk-cache"
        else:
            _camera_cache = _dedupe_cameras(_direct_camera_seeds())
            _cache_source = "instant-seeds"
        _cache_loaded = True


def start_catalog_refresh():
    global _refresh_running, _refresh_last_attempt
    _ensure_cache_loaded()
    with _refresh_state_lock:
        if _refresh_running:
            return
        if _camera_cache and _cache_time and time.time() - _cache_time < CACHE_SECONDS:
            return
        _refresh_running = True
        _refresh_last_attempt = time.time()

    def worker():
        global _refresh_running
        try:
            get_camera_catalog(force=True)
        except Exception:
            log.exception("Background camera catalog refresh failed")
        finally:
            with _refresh_state_lock:
                _refresh_running = False

    threading.Thread(target=worker, name="camera-catalog-refresh", daemon=True).start()


def catalog_snapshot():
    _ensure_cache_loaded()
    start_catalog_refresh()
    items = _camera_cache
    return items, _cache_source, list(_cache_errors), _refresh_running


def get_camera_catalog(force=False):
    global _camera_cache, _cache_time, _cache_source, _cache_errors
    with _cache_lock:
        if _camera_cache and _cache_time and not force and time.time() - _cache_time < CACHE_SECONDS:
            return _camera_cache, _cache_source, list(_cache_errors)

        loaded = _dedupe_cameras(list(_camera_cache) + _direct_camera_seeds())
        _camera_cache = loaded
        errors = []
        completed_sources = set()
        _cache_source = "refreshing-public-catalogs"
        _write_disk_cache(_camera_cache)

        def publish_batch(batch, label):
            nonlocal loaded
            global _camera_cache, _cache_source, _cache_errors
            if batch:
                loaded = _dedupe_cameras(loaded + batch)
                _camera_cache = loaded
                completed_sources.add(label)
                _cache_source = " + ".join(sorted(completed_sources)) + " (обновление)"
            _cache_errors = list(errors)
            _write_disk_cache(_camera_cache)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futures = {
                pool.submit(_download_country, country): ("video", country)
                for country in DATA_COUNTRIES
            }
            futures[pool.submit(_download_snapshot_catalog)] = ("snapshot", "Open Eagle Eye")
            futures[pool.submit(_download_russia_catalog)] = ("russia", "Argus Russia")
            futures[pool.submit(_download_famelack_russia)] = ("famelack", "Famelack Russia")
            for future in concurrent.futures.as_completed(futures):
                kind, label = futures[future]
                try:
                    if kind in ("snapshot", "russia", "famelack"):
                        batch = future.result()
                    else:
                        _, payload = future.result()
                        batch = []
                        for feature in payload.get("features", []):
                            camera = _normalise_feature(feature)
                            if camera:
                                batch.append(camera)
                    publish_batch(batch, label)
                    log.info("Camera source %s: %s usable records", label, len(batch))
                except Exception as exc:
                    errors.append(label + ": " + str(exc)[:180])
                    _cache_errors = list(errors)
                    log.warning("Camera source %s failed: %s", label, exc)

        _camera_cache = _dedupe_cameras(loaded)
        # Retry sooner when one or more catalogues fail; do not freeze partial results for the full TTL.
        if completed_sources and errors:
            _cache_time = time.time() - CACHE_SECONDS + 600
        elif completed_sources:
            _cache_time = time.time()
        else:
            _cache_time = time.time() - CACHE_SECONDS + 300
        _cache_source = "Live Environment Streams + Open Eagle Eye + Argus + Famelack + direct public links"
        _cache_errors = errors
        _write_disk_cache(_camera_cache)
        log.info("Loaded %s public camera records (%s video, %s snapshots, %s source links)",
                 len(_camera_cache),
                 sum(1 for item in _camera_cache if item.get("stream_type") in ("hls", "mjpeg", "mp4", "youtube")),
                 sum(1 for item in _camera_cache if item.get("stream_type") == "image"),
                 sum(1 for item in _camera_cache if item.get("stream_type") == "external"))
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
    stream = (request.args.get("stream") or "all").strip().casefold()
    if stream == "video":
        filtered = [item for item in filtered if item.get("stream_type") in ("hls", "mjpeg", "mp4", "youtube")]
    elif stream == "image":
        filtered = [item for item in filtered if item.get("stream_type") == "image"]
    elif stream == "external":
        filtered = [item for item in filtered if item.get("stream_type") == "external"]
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
    cities_by_country = {}
    for item in items:
        code = item.get("country") or ""
        city = item.get("city") or ""
        if code and city and city != "Worldwide":
            cities_by_country.setdefault(code, set()).add(city)
    cities_by_country = {code: sorted(cities) for code, cities in cities_by_country.items()}
    return jsonify({
        "ok": bool(items),
        "loading": loading and not bool(items),
        "refresh_running": loading,
        "cached_at": int(_cache_time) if _cache_time else None,
        "count": len(filtered),
        "total": len(items),
        "countries": countries,
        "categories": categories,
        "cities_by_country": cities_by_country,
        "video": sum(1 for item in items if item.get("stream_type") in ("hls", "mjpeg", "mp4", "youtube")),
        "snapshots": sum(1 for item in items if item.get("stream_type") == "image"),
        "source_links": sum(1 for item in items if item.get("stream_type") == "external"),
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
        "video": sum(1 for item in items if item.get("stream_type") in ("hls", "mjpeg", "mp4", "youtube")),
        "snapshots": sum(1 for item in items if item.get("stream_type") == "image"),
        "source_links": sum(1 for item in items if item.get("stream_type") == "external"),
        "cached_at": int(_cache_time) if _cache_time else None,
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
