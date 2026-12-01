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
POCKETWORLD_RU_URL = "https://pocketworld.org/api/webcams/RU"
FAMELACK_RU_URL = "https://raw.githubusercontent.com/famelack/famelack-data/main/webcams/countries/ru.json"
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
CACHE_FILE = "/tmp/apex-web-camera-catalog-v7.json"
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
            "city": ({"moscow":"Москва","vladivostok":"Владивосток","novosibirsk":"Новосибирск","astrakhan":"Астрахань"}.get((item.get("place") or item.get("region") or "Россия").strip().lower(), (item.get("place") or item.get("region") or "Россия").strip())),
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


def _download_pocketworld_russia():
    """Load PocketWorld's documented Russia webcam endpoint."""
    req = urllib.request.Request(
        POCKETWORLD_RU_URL,
        headers={"User-Agent": "APEX-WEB/2.3 (public-camera-map)", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=28) as response:
        raw = response.read(18 * 1024 * 1024 + 1)
    if len(raw) > 18 * 1024 * 1024:
        raise ValueError("PocketWorld Russia catalog is too large")
    payload = json.loads(raw.decode("utf-8"))
    entries = payload if isinstance(payload, list) else []
    if isinstance(payload, dict):
        for key in ("webcams", "cameras", "items", "results", "records"):
            if isinstance(payload.get(key), list):
                entries = payload[key]
                break
        if not entries and isinstance(payload.get("data"), list):
            entries = payload["data"]
        if not entries and isinstance(payload.get("data"), dict):
            for key in ("webcams", "cameras", "items", "results"):
                if isinstance(payload["data"].get(key), list):
                    entries = payload["data"][key]
                    break
    if not entries:
        raise ValueError("PocketWorld returned an empty or unrecognised camera schema")

    result = []
    city_names = {
        "moscow": "Москва", "saint petersburg": "Санкт-Петербург",
        "vladivostok": "Владивосток", "novosibirsk": "Новосибирск",
        "astrakhan": "Астрахань", "krasnoyarsk": "Красноярск",
        "sochi": "Сочи", "kazan": "Казань", "yekaterinburg": "Екатеринбург",
        "ekaterinburg": "Екатеринбург", "nizhny novgorod": "Нижний Новгород",
        "kaliningrad": "Калининград", "murmansk": "Мурманск",
        "irkutsk": "Иркутск", "perm": "Пермь", "ufa": "Уфа", "omsk": "Омск",
    }
    for item in entries:
        if not isinstance(item, dict):
            continue
        if item.get("isLive") is False or item.get("isActive") is False or item.get("active") is False:
            continue
        status = str(item.get("status") or "").lower()
        if status in ("offline", "disabled", "removed", "dead", "unavailable"):
            continue
        coords = item.get("coordinates") or item.get("position") or {}
        lat = item.get("lat", item.get("latitude"))
        lng = item.get("lng", item.get("lon", item.get("longitude")))
        if isinstance(coords, dict):
            lat = coords.get("lat", coords.get("latitude", lat))
            lng = coords.get("lng", coords.get("lon", coords.get("longitude", lng)))
        elif isinstance(coords, (list, tuple)) and len(coords) >= 2:
            lng, lat = coords[0], coords[1]
        try:
            lat, lng = float(lat), float(lng)
        except (TypeError, ValueError):
            continue
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            continue

        sources = item.get("sources") if isinstance(item.get("sources"), dict) else {}
        url = (item.get("stream_url") or item.get("streamUrl") or item.get("hls_url")
               or item.get("hlsUrl") or item.get("video_url") or item.get("snapshot_url")
               or item.get("snapshotUrl") or item.get("image_url") or item.get("url")
               or item.get("stream"))
        if not url and isinstance(sources, dict):
            streams = sources.get("streams") or []
            if isinstance(streams, str):
                url = streams
            elif isinstance(streams, list) and streams:
                url = streams[0]
            if not url:
                youtube = sources.get("youtube") or []
                if isinstance(youtube, str):
                    url = youtube
                elif isinstance(youtube, list) and youtube:
                    url = youtube[0]
        if not isinstance(url, str) or not url.startswith("https://"):
            continue

        fmt = str(item.get("stream_type") or item.get("streamType") or item.get("format")
                  or item.get("type") or "").lower()
        low = url.lower()
        youtube_id = item.get("youtube_id") or item.get("youtubeId")
        if "youtube" in fmt or "youtu.be/" in low or "youtube.com/" in low or "youtube-nocookie.com/" in low:
            if not youtube_id:
                for marker in ("youtu.be/", "youtube.com/embed/", "youtube-nocookie.com/embed/", "youtube.com/live/", "youtube.com/watch?v="):
                    if marker in low:
                        youtube_id = url.split(marker, 1)[1].split("&", 1)[0].split("?", 1)[0].split("/", 1)[0]
                        break
            if not youtube_id:
                continue
            stream_type = "youtube"
        elif "image" in fmt or "snapshot" in fmt or any(x in low for x in (".jpg", ".jpeg", ".png", ".webp")):
            stream_type = "image"
        elif "mjpeg" in fmt or "multipart" in low:
            stream_type = "mjpeg"
        elif ".m3u8" in low or "hls" in fmt:
            stream_type = "hls"
        elif ".mp4" in low or fmt == "mp4":
            stream_type = "mp4"
        else:
            continue

        city = item.get("city") or item.get("place") or item.get("locality") or item.get("region") or "Россия"
        if isinstance(city, dict):
            city = city.get("name") or city.get("title") or "Россия"
        city = str(city).strip()
        city = city_names.get(city.lower(), city)
        name = str(item.get("name") or item.get("title") or item.get("label") or "Публичная камера").strip()
        page = item.get("page") or item.get("source_url") or item.get("website") or url
        result.append({
            "id": "pocketworld-ru-" + str(item.get("id") or hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]),
            "name": name, "city": city, "country": "RU", "lat": lat, "lng": lng,
            "category": str(item.get("category") or item.get("scene") or "public"),
            "stream_type": stream_type, "stream_url": url,
            "source_url": page if isinstance(page, str) and page.startswith("https://") else url,
            "attribution": str(item.get("operator") or item.get("provider") or item.get("source") or "PocketWorld; original operator retains rights"),
            "source": "pocketworld", "resolution": item.get("resolution"),
            "coordinates_quality": "provider",
            "last_verified": item.get("updated_at") or item.get("last_checked"),
            "status": "listed",
        }
        if stream_type == "youtube":
            camera["youtube_id"] = youtube_id
        result.append(camera)
    if not result:
        raise ValueError("PocketWorld Russia catalog contained no supported direct streams or snapshots")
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
    ]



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
            loaded = _direct_camera_seeds()
            errors = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=7) as pool:
                futures = {
                    pool.submit(_download_country, country): ("video", country)
                    for country in DATA_COUNTRIES
                }
                futures[pool.submit(_download_snapshot_catalog)] = ("snapshot", "Open Eagle Eye")
                futures[pool.submit(_download_russia_catalog)] = ("russia", "Russia / Argus")
                futures[pool.submit(_download_pocketworld_russia)] = ("pocketworld", "PocketWorld Russia")
                futures[pool.submit(_download_famelack_russia)] = ("famelack", "Famelack Russia")
                for future in concurrent.futures.as_completed(futures):
                    kind, label = futures[future]
                    try:
                        if kind in ("snapshot", "russia", "pocketworld", "famelack"):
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
                _cache_source = "Live Environment Streams + Open Eagle Eye + Argus + PocketWorld + Famelack + direct HLS"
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
