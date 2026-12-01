import base64
import concurrent.futures
import hashlib
import json
import logging
import os
import threading
import time
import urllib.request
from flask import Flask, jsonify, make_response, render_template, request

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
SNAPSHOT_REVISION = "a24b8591cae558da8807a8dbfa34623f0d6deda9"
# Open Eagle Eye stores its 32k registry in Git LFS. raw.githubusercontent.com only
# returns the tiny LFS pointer; GitHub's Contents API with this Accept header
# resolves the actual object.
SNAPSHOT_API_URL = (
    "https://api.github.com/repos/stuchapin909/Open-Eagle-Eye/contents/"
    "cameras.json?ref=" + SNAPSHOT_REVISION
)
CACHE_SECONDS = 30 * 60
CAMERA_CACHE_SCHEMA = 19
CACHE_FILE = os.environ.get("CAMERA_CACHE_FILE", "/data/apex-web-camera-catalog-v19.json")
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
SOURCE_IMPORT_DETAILS = {}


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
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Open Eagle Eye returned non-JSON data") from exc

    # GitHub's raw media type returns the LFS object directly. Some API/CDN
    # paths may instead return the regular Contents API envelope with base64 content.
    if isinstance(payload, dict) and payload.get("encoding") == "base64" and isinstance(payload.get("content"), str):
        try:
            decoded = base64.b64decode(payload["content"], validate=False)
            payload = json.loads(decoded.decode("utf-8"))
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Could not decode the GitHub Contents API LFS payload") from exc

    entries = payload.get("cameras", []) if isinstance(payload, dict) else payload
    if not isinstance(entries, list) or not entries:
        raise ValueError("Open Eagle Eye registry contains no camera entries; raw LFS download may have failed")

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
        "adler": "Адлер", "akhtubinsk": "Ахтубинск", "avachinsky": "Авачинский",
        "aykhal": "Айхал", "azevo": "Азёво", "biysk": "Бийск", "bratsk": "Братск",
        "karachay-cherkessia": "Карачаево-Черкесия", "khosta": "Хоста",
        "kirisheva": "Кирише́ва", "krasnaya polyana": "Красная Поляна",
        "lazarevskoye": "Лазаревское", "lensk": "Ленск", "mutnovsky": "Мутновский",
        "nizhny arkhyz": "Нижний Архыз", "provideniya": "Провидения",
        "saint petersburg": "Санкт-Петербург", "sankt-peterburg": "Санкт-Петербург",
        "shikuka": "Поронайск", "sukhum": "Сухум", "zhupanovsky": "Жупановский",
        "yaroslavl": "Ярославль", "kaluga": "Калуга", "pskov": "Псков",
        "bobrovo": "Боброво", "vodniki": "Водники", "vorotynsk": "Воротынск",
        "dzerzhinsky": "Дзержинский", "industrial district": "Индустриальный район",
        "meshchansky": "Мещанский район", "tatarstan": "Татарстан",
        "chebarkul": "Чебаркуль", "nizhny tagil": "Нижний Тагил",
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
        place = (item.get("place") or item.get("region") or "").strip()
        city = city_names.get(place.casefold(), place)
        if city.casefold() in ("россия", "russia", "ru"):
            city = ""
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


def _pocketworld_page_entries(payload):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("items", "cameras", "webcams", "records", "results"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    data = payload.get("data")
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "cameras", "webcams", "records", "results"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def _pocketworld_url(value):
    if isinstance(value, str):
        candidate = value.strip()
        return candidate if candidate.startswith(("https://", "http://")) else ""
    if isinstance(value, dict):
        for key in (
            "url", "href", "src", "stream", "image", "m3u8", "m3u8_url",
            "hls", "hls_url", "playlist", "playback_url", "direct_url",
            "video_url", "image_url", "snapshot_url", "embed_url",
            "player_url", "iframe_url", "watch_url", "page_url",
        ):
            candidate = _pocketworld_url(value.get(key))
            if candidate:
                return candidate
    if isinstance(value, list):
        for entry in value:
            candidate = _pocketworld_url(entry)
            if candidate:
                return candidate
    return ""


def _download_pocketworld_russia():
    """Import the complete public PocketWorld Russia catalogue, preserving non-video entries."""
    limit = 96  # PocketWorld documents 96 as the maximum page size.
    offset = 0
    records = []
    reported_total = None
    max_pages = 100
    page_count = 0

    for page_number in range(max_pages):
        body = json.dumps({"country": "RU", "limit": limit, "offset": offset}).encode("utf-8")
        req = urllib.request.Request(
            POCKETWORLD_QUERY_URL,
            data=body,
            method="POST",
            headers={
                "User-Agent": "APEX-WEB/2.6 (public-camera-map; PocketWorld webcam directory)",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=24) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("PocketWorld webcam page exceeds 8 MiB")
        payload = json.loads(raw.decode("utf-8"))
        entries = _pocketworld_page_entries(payload)
        if not entries:
            if page_number == 0:
                raise ValueError("PocketWorld query returned no records or an unknown response schema")
            break
        records.extend(entries)
        page_count += 1
        if isinstance(payload, dict):
            total_value = (
                payload.get("total") or payload.get("filtered") or payload.get("count")
                or payload.get("total_count") or payload.get("totalCount")
            )
            for meta_key in ("meta", "pagination", "page"):
                meta = payload.get(meta_key)
                if total_value is None and isinstance(meta, dict):
                    total_value = (
                        meta.get("total") or meta.get("total_count")
                        or meta.get("totalCount") or meta.get("filtered")
                    )
            try:
                if total_value is not None:
                    reported_total = int(total_value)
            except (TypeError, ValueError):
                pass
        offset += len(entries)
        if reported_total is not None and offset >= reported_total:
            break
        if len(entries) < limit:
            break
        # The public API asks consumers to cache and keep request rates reasonable.
        time.sleep(0.35)

    city_names = {
        "moscow": "Москва", "sochi": "Сочи", "astrakhan": "Астрахань",
        "vladivostok": "Владивосток", "krasnoyarsk": "Красноярск",
        "saint petersburg": "Санкт-Петербург", "st. petersburg": "Санкт-Петербург",
        "st petersburg": "Санкт-Петербург", "novosibirsk": "Новосибирск",
        "volgograd": "Волгоград", "nizhny novgorod": "Нижний Новгород",
        "yekaterinburg": "Екатеринбург", "ekaterinburg": "Екатеринбург",
        "kazan": "Казань", "omsk": "Омск", "chelyabinsk": "Челябинск",
        "perm": "Пермь", "ufa": "Уфа", "irkutsk": "Иркутск",
        "murmansk": "Мурманск", "kaliningrad": "Калининград",
        "mezhdurechensk": "Междуреченск", "myski": "Мыски",
        "yakutsk": "Якутск", "magadan": "Магадан", "khabarovsk": "Хабаровск",
        "tomsk": "Томск", "barnaul": "Барнаул", "krasnodar": "Краснодар",
        "nizhnevartovsk": "Нижневартовск", "pyatigorsk": "Пятигорск",
        "georgiyevsk": "Георгиевск", "georgievsk": "Георгиевск",
        "kopeysk": "Копейск", "kushva": "Кушва", "noyabrsk": "Ноябрьск",
        "novy urengoy": "Новый Уренгой", "bratsk": "Братск",
        "chusovoy": "Чусовой", "verkhnyaya salda": "Верхняя Салда",
        "kirzhach": "Киржач", "kamызяк": "Камызяк", "kamyzyak": "Камызяк",
        "volzhsky": "Волжский", "dubna": "Дубна", "ramenskoye": "Раменское",
        "sevastopol": "Севастополь", "belgorod": "Белгород",
        "voronezh": "Воронеж", "kostroma": "Кострома", "shuya": "Шуя",
        "grozny": "Грозный", "makhachkala": "Махачкала",
        "saratov": "Саратов", "samara": "Самара", "tyumen": "Тюмень",
        "surgut": "Сургут", "novokuznetsk": "Новокузнецк",
        "yuzhno-sakhalinsk": "Южно-Сахалинск", "arkhangelsk": "Архангельск",
        "severodvinsk": "Северодвинск", "pskov": "Псков",
        "nizhny tagil": "Нижний Тагил", "orenburg": "Оренбург",
        "lipetsk": "Липецк", "ryazan": "Рязань", "penza": "Пенза",
        "ivanovo": "Иваново", "vologda": "Вологда", "tula": "Тула",
        "yaroslavl": "Ярославль", "bryansk": "Брянск", "orel": "Орёл",
        "tambov": "Тамбов", "smolensk": "Смоленск", "kaluga": "Калуга",
        "tver": "Тверь", "kursk": "Курск", "kirov": "Киров",
        "izhevsk": "Ижевск", "cheboksary": "Чебоксары",
        "saransk": "Саранск", "ulyanovsk": "Ульяновск",
        "naberezhnye chelny": "Набережные Челны", "sterlitamak": "Стерлитамак",
        "novorossiysk": "Новороссийск", "gelendzhik": "Геленджик",
        "tuapse": "Туапсе", "sochi-adler": "Адлер",
        "neryungri": "Нерюнгри", "severomorsk": "Североморск",
        "petropavlovsk-kamchatsky": "Петропавловск-Камчатский",
        "ulan-ude": "Улан-Удэ", "kirovsk": "Кировск",
        "adler": "Адлер", "akhtubinsk": "Ахтубинск", "avachinsky": "Авачинский",
        "aykhal": "Айхал", "azevo": "Азёво", "biysk": "Бийск", "bratsk": "Братск",
        "karachay-cherkessia": "Карачаево-Черкесия", "khosta": "Хоста",
        "kirisheva": "Кирише́ва", "krasnaya polyana": "Красная Поляна",
        "lazarevskoye": "Лазаревское", "lensk": "Ленск", "mutnovsky": "Мутновский",
        "nizhny arkhyz": "Нижний Архыз", "provideniya": "Провидения",
        "saint petersburg": "Санкт-Петербург", "sankt-peterburg": "Санкт-Петербург",
        "shikuka": "Поронайск", "sukhum": "Сухум", "zhupanovsky": "Жупановский",
        "yaroslavl": "Ярославль", "kaluga": "Калуга", "pskov": "Псков",
        "bobrovo": "Боброво", "vodniki": "Водники", "vorotynsk": "Воротынск",
        "dzerzhinsky": "Дзержинский", "industrial district": "Индустриальный район",
        "meshchansky": "Мещанский район", "tatarstan": "Татарстан",
        "chebarkul": "Чебаркуль", "nizhny tagil": "Нижний Тагил",
    }
    # City-centre fallback is only used when the public directory supplies a
    # city but omits a camera coordinate. Such pins are explicitly marked
    # approximate and are never presented as exact camera positions.
    city_centres = {
        "Москва": (55.7558, 37.6173), "Санкт-Петербург": (59.9343, 30.3351),
        "Сочи": (43.5855, 39.7231), "Астрахань": (46.3476, 48.0302),
        "Владивосток": (43.1155, 131.8855), "Красноярск": (56.0153, 92.8932),
        "Междуреченск": (53.6866, 88.0703), "Мыски": (53.7126, 87.8057),
        "Новосибирск": (55.0084, 82.9357), "Волгоград": (48.7080, 44.5133),
        "Нижний Новгород": (56.2965, 43.9361), "Екатеринбург": (56.8389, 60.6057),
        "Казань": (55.7961, 49.1064), "Омск": (54.9885, 73.3242),
        "Челябинск": (55.1644, 61.4368), "Пермь": (58.0105, 56.2502),
        "Уфа": (54.7388, 55.9721), "Иркутск": (52.2864, 104.2807),
        "Мурманск": (68.9585, 33.0827), "Калининград": (54.7104, 20.4522),
        "Якутск": (62.0355, 129.6755), "Магадан": (59.5682, 150.8085),
        "Хабаровск": (48.4802, 135.0719), "Томск": (56.5010, 84.9925),
        "Барнаул": (53.3548, 83.7698), "Краснодар": (45.0355, 38.9753),
        "Нижневартовск": (60.9397, 76.5696), "Пятигорск": (44.0486, 43.0594),
        "Георгиевск": (44.1498, 43.4739), "Копейск": (55.1168, 61.6170),
        "Кушва": (58.2826, 59.7647), "Ноябрьск": (63.2018, 75.4511),
        "Новый Уренгой": (66.0839, 76.6800), "Братск": (56.1514, 101.6330),
        "Чусовой": (58.2975, 57.8131), "Верхняя Салда": (58.0466, 60.5563),
        "Киржач": (56.1486, 38.8634), "Камызяк": (46.1106, 48.0733),
        "Волжский": (48.7978, 44.7462), "Дубна": (56.7417, 37.1750),
        "Раменское": (55.5673, 38.2250), "Севастополь": (44.6167, 33.5254),
        "Белгород": (50.5957, 36.5872), "Воронеж": (51.6608, 39.2003),
        "Кострома": (57.7679, 40.9269), "Шуя": (56.8560, 41.3802),
        "Грозный": (43.3178, 45.6982), "Махачкала": (42.9849, 47.5047),
        "Саратов": (51.5336, 46.0343), "Самара": (53.1959, 50.1002),
        "Тюмень": (57.1522, 65.5272), "Сургут": (61.2540, 73.3962),
        "Новокузнецк": (53.7576, 87.1361), "Южно-Сахалинск": (46.9591, 142.7380),
        "Архангельск": (64.5393, 40.5187), "Северодвинск": (64.5625, 39.8182),
        "Псков": (57.8194, 28.3324), "Нижний Тагил": (57.9101, 59.9813),
        "Оренбург": (51.7682, 55.0969), "Липецк": (52.6088, 39.5992),
        "Рязань": (54.6251, 39.7359), "Пенза": (53.1959, 45.0183),
        "Иваново": (56.9972, 40.9714), "Вологда": (59.2205, 39.8915),
        "Тула": (54.1930, 37.6178), "Ярославль": (57.6261, 39.8845),
        "Брянск": (53.2434, 34.3642), "Орёл": (52.9704, 36.0636),
        "Тамбов": (52.7212, 41.4523), "Смоленск": (54.7818, 32.0401),
        "Калуга": (54.5138, 36.2612), "Тверь": (56.8587, 35.9176),
        "Курск": (51.7304, 36.1926), "Киров": (58.6036, 49.6680),
        "Ижевск": (56.8527, 53.2115), "Чебоксары": (56.1439, 47.2489),
        "Саранск": (54.1874, 45.1839), "Ульяновск": (54.3142, 48.4031),
        "Набережные Челны": (55.7436, 52.3958), "Стерлитамак": (53.6303, 55.9306),
        "Новороссийск": (44.7239, 37.7689), "Геленджик": (44.5611, 38.0769),
        "Туапсе": (44.0956, 39.0739), "Нерюнгри": (56.6600, 124.7200),
        "Североморск": (69.0690, 33.4162), "Петропавловск-Камчатский": (53.0370, 158.6559),
        "Улан-Удэ": (51.8335, 107.5841), "Кировск": (67.6148, 33.6727),
    }

    def text_value(value, fallback=""):
        if isinstance(value, dict):
            return str(value.get("name") or value.get("title") or value.get("label") or value.get("city") or fallback).strip()
        if value is None:
            return fallback
        return str(value).strip()

    result = []
    skipped = {"invalid": 0, "private": 0, "missing_url": 0, "unsupported": 0, "unlocated": 0}
    formats = {}
    for item in records:
        if not isinstance(item, dict):
            skipped["invalid"] += 1
            continue
        if item.get("isPublic") is False or item.get("is_public") is False:
            skipped["private"] += 1
            continue
        if item.get("requires_auth") or item.get("auth_required") or item.get("isPrivate") is True:
            skipped["private"] += 1
            continue

        coordinates = (
            item.get("coordinates") or item.get("position") or item.get("geo")
            or item.get("location_coordinates") or {}
        )
        location_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
        lat = item.get("lat", item.get("latitude", item.get("y")))
        lng = item.get("lng", item.get("lon", item.get("longitude", item.get("x"))))
        if isinstance(coordinates, dict):
            lat = coordinates.get("lat", coordinates.get("latitude", coordinates.get("y", lat)))
            lng = coordinates.get("lng", coordinates.get("lon", coordinates.get("longitude", coordinates.get("x", lng))))
        elif isinstance(coordinates, (list, tuple)) and len(coordinates) >= 2:
            lng, lat = coordinates[0], coordinates[1]
        if lat is None:
            lat = location_obj.get("lat", location_obj.get("latitude"))
        if lng is None:
            lng = location_obj.get("lng", location_obj.get("lon", location_obj.get("longitude")))

        city_raw = (
            item.get("city") or item.get("place") or item.get("locality")
            or item.get("settlement") or item.get("town") or item.get("city_name")
            or location_obj.get("city") or location_obj.get("name")
            or item.get("region") or item.get("district") or ""
        )
        # Unknown location remains searchable but is not falsely labelled as a city.
        city = text_value(city_raw, "")
        city = city_names.get(city.casefold(), city)
        city_key = city.casefold().strip()
        if city_key in ("россия", "russia", "ru", "unknown", "unknown city", "город не указан"):
            city = ""
            city_key = ""

        # A few rows returned by PocketWorld's RU query are explicitly Japanese
        # settlements. Correct their ISO country code instead of plotting them in Russia.
        if city_key in {"aomori", "hakodate", "niseko", "oshidomari", "rishiri", "yoichi"}:
            item_country = "JP"
        else:
            item_country = "RU"
        coordinates_quality = "provider"

        try:
            lat, lng = float(lat), float(lng)
        except (TypeError, ValueError):
            centre = city_centres.get(city)
            if centre:
                lat, lng = centre
                coordinates_quality = "city-centre approximate"
            else:
                lat, lng = None, None
                coordinates_quality = "not supplied by source"
                skipped["unlocated"] += 1
        if lat is not None and lng is not None and not (-90 <= lat <= 90 and -180 <= lng <= 180):
            lat, lng = None, None
            coordinates_quality = "not supplied by source"
            skipped["unlocated"] += 1

        sources = item.get("sources") if isinstance(item.get("sources"), dict) else {}
        media = item.get("media") if isinstance(item.get("media"), dict) else {}
        urls = item.get("urls") if isinstance(item.get("urls"), dict) else {}
        url = ""
        for key in (
            "stream_url", "streamUrl", "hls_url", "hlsUrl", "video_url", "videoUrl",
            "m3u8_url", "m3u8", "snapshot_url", "snapshotUrl", "image_url", "imageUrl",
            "thumbnail_url", "thumbnailUrl", "frame_url", "frameUrl", "playback_url",
            "feed_url", "feedUrl", "direct_url", "directUrl", "player_url", "playerUrl",
            "watch_url", "page_url", "embed_url", "iframe_url", "media_url", "url",
        ):
            url = _pocketworld_url(item.get(key))
            if url:
                break
        if not url:
            for source_map in (sources, media, urls):
                for key in (
                    "stream", "hls", "m3u8", "video", "snapshot", "image", "youtube",
                    "embed", "player", "iframe", "page", "website", "playback",
                    "thumbnail", "frame", "still", "direct", "web",
                ):
                    url = _pocketworld_url(source_map.get(key))
                    if url:
                        break
                if url:
                    break

        source_page = ""
        for key in ("source_url", "sourceUrl", "page_url", "page", "website", "watch_url", "camera_url", "operator_url", "embed_url"):
            source_page = _pocketworld_url(item.get(key))
            if source_page:
                break
        if not url:
            url = source_page
        if not url:
            skipped["missing_url"] += 1
            continue
        if not url.startswith(("https://", "http://")):
            skipped["missing_url"] += 1
            continue

        fmt = str(
            item.get("stream_type") or item.get("streamType") or item.get("feed_type")
            or item.get("feedType") or item.get("format") or item.get("media_type")
            or item.get("kind") or item.get("type") or item.get("player_type") or ""
        ).casefold()
        low = url.casefold()
        youtube_id = item.get("youtube_id") or item.get("youtubeId")
        if "youtube" in fmt or "youtu.be/" in low or "youtube.com/" in low or "youtube-nocookie.com/" in low:
            if not youtube_id:
                for marker in (
                    "youtu.be/", "youtube.com/embed/", "youtube-nocookie.com/embed/",
                    "youtube.com/live/", "youtube.com/watch?v=",
                ):
                    if marker in low:
                        youtube_id = url.split(marker, 1)[1].split("&", 1)[0].split("?", 1)[0].split("/", 1)[0]
                        break
            if youtube_id:
                stream_type = "youtube"
            else:
                stream_type = "external"
                source_page = source_page or url
        elif "mjpeg" in fmt or "multipart" in low:
            stream_type = "mjpeg"
        elif ".m3u8" in low or "hls" in fmt or "m3u8" in fmt:
            stream_type = "hls"
        elif ".mp4" in low or "mp4" in fmt:
            stream_type = "mp4"
        elif any(token in fmt for token in ("image", "snapshot", "jpeg", "jpg", "png", "still")) or any(
            token in low for token in (".jpg", ".jpeg", ".png", ".webp")
        ):
            stream_type = "image" if url.startswith("https://") else "external"
        elif any(token in fmt for token in ("iframe", "player", "operator", "embed", "external", "page", "link")):
            stream_type = "external"
            source_page = source_page or url
        elif source_page and url == source_page:
            stream_type = "external"
        else:
            # Unknown formats are retained as source links rather than dropped.
            stream_type = "external"
            source_page = source_page or url

        if stream_type in ("hls", "mjpeg", "mp4", "youtube") and not url.startswith("https://"):
            stream_type = "external"
            source_page = source_page or url
            youtube_id = None

        name = text_value(
            item.get("name") or item.get("title") or item.get("display_name")
            or item.get("label") or item.get("description"),
            "Публичная камера",
        )
        attribution = item.get("attribution") or item.get("operator") or item.get("provider") or item.get("source")
        if isinstance(attribution, dict):
            attribution = attribution.get("name") or attribution.get("label") or attribution.get("title")
        attribution = str(attribution or "PocketWorld directory; original camera publisher retains rights")
        camera_id = str(item.get("id") or item.get("camera_id") or item.get("uid") or hashlib.sha1(url.encode("utf-8")).hexdigest()[:16])

        refresh_seconds = item.get("refresh_seconds") or item.get("refresh_interval_s") or item.get("frame_interval_s")
        try:
            refresh_seconds = max(10, min(3600, int(refresh_seconds))) if refresh_seconds is not None else 30
        except (TypeError, ValueError):
            refresh_seconds = 30

        status = str(item.get("status") or item.get("state") or "listed").casefold()
        reported_offline = status in ("offline", "dead", "unavailable", "down", "disabled")
        camera = {
            "id": "pocketworld-ru-" + camera_id,
            "name": name,
            "city": city,
            "country": item_country,
            "lat": lat,
            "lng": lng,
            "category": str(item.get("category") or item.get("scene") or item.get("camera_type") or "public"),
            "stream_type": stream_type,
            "stream_url": url if stream_type != "external" else source_page or url,
            "source_url": source_page if source_page.startswith(("https://", "http://")) else url,
            "attribution": attribution,
            "source": "pocketworld",
            "resolution": item.get("resolution") or item.get("image_resolution"),
            "coordinates_quality": coordinates_quality,
            "last_verified": item.get("updated_at") or item.get("last_checked") or item.get("imported_at"),
            "status": "reported_offline" if reported_offline else "listed",
            "refresh_seconds": refresh_seconds,
        }
        if stream_type == "youtube" and youtube_id:
            camera["youtube_id"] = youtube_id
        result.append(camera)
        formats[stream_type] = formats.get(stream_type, 0) + 1

    details = {
        "pages": page_count,
        "rows_received": len(records),
        "reported_total": reported_total,
        "imported_total": len(result),
        "skipped": skipped,
        "formats": formats,
    }
    SOURCE_IMPORT_DETAILS["pocketworld"] = details
    if not result:
        raise ValueError("PocketWorld Russia directory had no usable records")
    log.info("PocketWorld Russia import diagnostics: %s", json.dumps(details, ensure_ascii=False))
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
        {"id":"seed-bolotnaya-serafimovicha","name":"Москва — Болотная площадь (ул. Серафимовича)","city":"Москва","country":"RU","lat":55.7447,"lng":37.6208,"category":"city","stream_type":"hls","stream_url":"https://cam.bolotnaya.online/boloto_new/index.m3u8","source_url":"https://bolotnaya.online/ru/cameras/ul-serafimovicha/","attribution":"Bolotnaya Online; independent open-source local project","source":"bolotnaya-online","resolution":"1440p","coordinates_quality":"provider-published","last_verified":"2026-12-01","status":"listed"},
        {"id":"seed-earthcam-moscow-skyline","name":"Москва — Moscow Skyline Cam (EarthCam)","city":"Москва","country":"RU","lat":55.7262,"lng":37.5636,"category":"city","stream_type":"hls","stream_url":"https://videos-3.earthcam.com/fecnetwork/moscowHD1.flv/playlist.m3u8","source_url":"https://opencam.live/cameras/russia/moscow/moscow-skyline-cam-699cce","attribution":"EarthCam stream via OpenCam; original operator retains rights","source":"earthcam-opencam","resolution":"800x450","coordinates_quality":"camera-level","last_verified":"2026-11-22","status":"listed"},
        {"id":"opencam-moscow-city","name":"Москва — Moscow City (каталог OpenCam)","city":"Москва","country":"RU","lat":55.7500,"lng":37.5624,"category":"webcam","stream_type":"external","stream_url":"https://opencam.live/cameras/russia/moscow/moscow-city-ee81da","source_url":"https://opencam.live/cameras/russia/moscow/moscow-city-ee81da","attribution":"OpenCam directory; view and playback at source; original operator retains rights","source":"opencam-directory","resolution":"400x224","coordinates_quality":"camera-level (OpenCam published coordinates)","last_verified":"2026-11-30","status":"source_only"},
        {"id":"opencam-moscow-sky-camera","name":"Москва — Moscow Sky Camera (снимок)","city":"Москва","country":"RU","lat":55.7558,"lng":37.6173,"category":"webcam","stream_type":"external","stream_url":"https://opencam.live/cameras/russia/moscow/moscow-sky-camera-757b20","source_url":"https://opencam.live/cameras/russia/moscow/moscow-sky-camera-757b20","attribution":"OpenCam directory; view and playback at source; original operator retains rights","resolution":"1920x1080","coordinates_quality":"camera-level (OpenCam published coordinates)","last_verified":"2026-11-30","status":"source_only"},
    ]



def _read_disk_cache():
    global _cache_time
    candidates = [
        CACHE_FILE,
        "/data/apex-web-camera-catalog-v18.json",
        "/data/apex-web-camera-catalog-v17.json",
        "/tmp/apex-web-camera-catalog-v16.json",
    ]
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as file:
                payload = json.load(file)
            items = payload.get("cameras") or []
            if items:
                # Only a cache produced by this exact schema/importer release is fresh.
                # Older caches are shown immediately but force a background re-import.
                cache_version = int(payload.get("version") or 0)
                _cache_time = (
                    float(payload.get("saved_at") or 0)
                    if path == CACHE_FILE and cache_version == CAMERA_CACHE_SCHEMA
                    else 0
                )
                return items
        except (OSError, ValueError, TypeError):
            continue
    return []


def _write_disk_cache(items):
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        temp = CACHE_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as file:
            json.dump({
                "version": CAMERA_CACHE_SCHEMA,
                "cameras": items,
                "saved_at": int(_cache_time) if _cache_time else 0,
            }, file, separators=(",", ":"))
        os.replace(temp, CACHE_FILE)
    except OSError as exc:
        log.warning("Could not persist camera cache: %s", exc)


def _normalise_camera_location(item):
    """Apply country/city corrections to records from every provider and old cache."""
    country = str(item.get("country") or "").strip().upper()
    city = str(item.get("city") or "").strip()
    key = city.casefold()

    if country == "RU":
        city_names = {
            "moscow": "Москва", "saint petersburg": "Санкт-Петербург",
            "st. petersburg": "Санкт-Петербург", "st petersburg": "Санкт-Петербург",
            "sankt-peterburg": "Санкт-Петербург", "bratsk": "Братск",
            "petropavlovsk-kamchatskiy": "Петропавловск-Камчатский",
            "petropavlovsk-kamchatsky": "Петропавловск-Камчатский",
            "aomori": "Aomori", "hakodate": "Hakodate", "hakodate city": "Hakodate",
            "niseko": "Niseko", "oshidomari": "Oshidomari", "rishiri": "Rishiri",
            "yoichi": "Yoichi", "shari": "Shari", "函館市": "Hakodate", "斜里町": "Shari",
            "tatarstan": "Татарстан", "sukhum": "Сухум",
            "shikuka": "Поронайск", "poronaysk": "Поронайск",
            "krasnaya polyana": "Красная Поляна",
            "petropavlovsk kamchatsky": "Петропавловск-Камчатский",
            "nizhny novgorod": "Нижний Новгород",
            "nizhny tagil": "Нижний Тагил",
            "novosibirsk": "Новосибирск", "vladivostok": "Владивосток",
            "astrakhan": "Астрахань", "yekaterinburg": "Екатеринбург",
            "ekaterinburg": "Екатеринбург", "sochi": "Сочи", "kazan": "Казань",
            "krasnoyarsk": "Красноярск", "volgograd": "Волгоград",
            "chelyabinsk": "Челябинск", "perm": "Пермь", "ufa": "Уфа",
            "irkutsk": "Иркутск", "murmansk": "Мурманск",
            "kaliningrad": "Калининград", "yakutsk": "Якутск",
            "magadan": "Магадан", "khabarovsk": "Хабаровск",
            "tomsk": "Томск", "barnaul": "Барнаул", "krasnodar": "Краснодар",
            "yaroslavl": "Ярославль", "pskov": "Псков", "kaluga": "Калуга",
            "adler": "Адлер", "khosta": "Хоста", "lazarevskoye": "Лазаревское",
            "lensk": "Ленск", "biysk": "Бийск", "akhtubinsk": "Ахтубинск",
            "novy urengoy": "Новый Уренгой", "nizhnevartovsk": "Нижневартовск",
            "mezhdurechensk": "Междуреченск", "myski": "Мыски",
        }
        japan_places = {
            "aomori", "hakodate", "hakodate city", "niseko", "oshidomari",
            "rishiri", "yoichi", "shari", "函館市", "斜里町",
        }
        if key in japan_places:
            item["country"] = "JP"
            item["city"] = city_names.get(key, city)
            return item
        if key in ("россия", "russia", "ru", "unknown", "unknown city", "город не указан"):
            item["city"] = ""
        elif key in city_names:
            item["city"] = city_names[key]
    return item


def _dedupe_cameras(items):
    by_url = {}
    for item in items:
        _normalise_camera_location(item)
        url = item.get("stream_url") or item.get("source_url") or item.get("id")
        if not url:
            continue
        previous = by_url.get(url)
        priority = {"hls": 5, "mjpeg": 5, "mp4": 5, "youtube": 5, "image": 3, "external": 1}
        new_priority = priority.get(item.get("stream_type"), 0)
        old_priority = priority.get(previous.get("stream_type"), 0) if previous else -1
        same_source_refresh = previous is not None and item.get("source") == previous.get("source")
        if previous is None or new_priority > old_priority or (new_priority == old_priority and same_source_refresh):
            # A newly fetched record from the same upstream replaces its stale cached
            # copy so country/city/coordinates/status corrections actually take effect.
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
                SOURCE_IMPORT_DETAILS[label] = {
                    "imported_total": len(batch),
                    "completed_at": int(time.time()),
                }
            _cache_errors = list(errors)
            _write_disk_cache(_camera_cache)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futures = {
                pool.submit(_download_country, country): ("video", country)
                for country in DATA_COUNTRIES
            }
            futures[pool.submit(_download_snapshot_catalog)] = ("snapshot", "Open Eagle Eye")
            futures[pool.submit(_download_russia_catalog)] = ("russia", "Argus Russia")
            futures[pool.submit(_download_pocketworld_russia)] = ("pocketworld", "PocketWorld Russia")
            futures[pool.submit(_download_famelack_russia)] = ("famelack", "Famelack Russia")
            for future in concurrent.futures.as_completed(futures):
                kind, label = futures[future]
                try:
                    if kind in ("snapshot", "russia", "pocketworld", "famelack"):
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
        _cache_source = "Live Environment Streams + Open Eagle Eye + Argus + PocketWorld Russia + Famelack + direct public links"
        _cache_errors = errors
        _write_disk_cache(_camera_cache)
        log.info("Loaded %s public camera records (%s live streams, %s MP4 clips, %s snapshots, %s source links)",
                 len(_camera_cache),
                 sum(1 for item in _camera_cache if item.get("stream_type") in ("hls", "mjpeg", "youtube")),
                 sum(1 for item in _camera_cache if item.get("stream_type") == "mp4"),
                 sum(1 for item in _camera_cache if item.get("stream_type") == "image"),
                 sum(1 for item in _camera_cache if item.get("stream_type") == "external"))
        return _camera_cache, _cache_source, list(_cache_errors)


@app.get("/")
def index():
    response = make_response(render_template("index.html"))
    # Telegram's Android WebView can retain an old Mini App document after a deploy.
    # Always revalidate the HTML so a new camera catalogue UI is actually loaded.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/api/cameras")
def cameras():
    items, source, errors, loading = catalog_snapshot()
    query = (request.args.get("q") or "").strip().casefold()
    country = (request.args.get("country") or "").strip().upper()
    city = (request.args.get("city") or "").strip().casefold()
    category = (request.args.get("category") or "").strip().casefold()
    stream = (request.args.get("stream") or "all").strip().casefold()

    filtered = items
    if country:
        filtered = [item for item in filtered if item["country"] == country]
    if city:
        filtered = [item for item in filtered if (item.get("city") or "").casefold() == city]
    if category:
        filtered = [item for item in filtered if item["category"].casefold() == category]
    if stream == "video":
        filtered = [item for item in filtered if item.get("stream_type") in ("hls", "mjpeg", "youtube")]
    elif stream == "clip":
        filtered = [item for item in filtered if item.get("stream_type") == "mp4"]
    elif stream == "image":
        filtered = [item for item in filtered if item.get("stream_type") == "image"]
    elif stream == "external":
        filtered = [item for item in filtered if item.get("stream_type") == "external"]
    if query:
        filtered = [
            item for item in filtered
            if query in (item["name"] + " " + item["city"] + " " + item["country"] + " " + item["category"]).casefold()
        ]

    bbox = (request.args.get("bbox") or "").strip()
    if bbox:
        try:
            west, south, east, north = [float(part) for part in bbox.split(",")]
            if not (-180 <= west <= 180 and -180 <= east <= 180 and
                    -90 <= south <= 90 and -90 <= north <= 90 and west < east and south < north):
                raise ValueError("bbox coordinates out of range")
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bbox must be west,south,east,north"}), 400
        filtered = [
            item for item in filtered
            if item.get("lat") is not None and item.get("lng") is not None
            and south <= float(item["lat"]) <= north
            and west <= float(item["lng"]) <= east
        ]

    viewport_total = len(filtered)
    try:
        offset = max(0, int(request.args.get("offset", "0")))
        limit = min(50000, max(1, int(request.args.get("limit", "50000"))))
    except ValueError:
        offset, limit = 0, 10000

    overview = request.args.get("overview") == "1"
    sampled = False
    if overview and offset == 0 and viewport_total > limit:
        stride = max(1, (viewport_total + limit - 1) // limit)
        filtered = filtered[::stride][:limit]
        sampled = True

    countries = sorted({item["country"] for item in items if item["country"]})
    categories = sorted({item["category"] for item in items if item["category"]})
    ru_items = [item for item in items if item.get("country") == "RU"]
    cities_by_country = {}
    city_centres_by_country = {}
    for item in items:
        code = item.get("country") or ""
        city = (item.get("city") or "").strip()
        lat, lng = item.get("lat"), item.get("lng")
        if code and city and city != "Worldwide":
            cities_by_country.setdefault(code, set()).add(city)
            if lat is not None and lng is not None:
                acc = city_centres_by_country.setdefault(code, {}).setdefault(city, [0.0, 0.0, 0])
                acc[0] += float(lat)
                acc[1] += float(lng)
                acc[2] += 1
    cities_by_country = {code: sorted(cities) for code, cities in cities_by_country.items()}
    city_centres_by_country = {
        code: {
            city: [round(total_lat / count, 6), round(total_lng / count, 6)]
            for city, (total_lat, total_lng, count) in values.items() if count
        }
        for code, values in city_centres_by_country.items()
    }
    return jsonify({
        "ok": bool(items),
        "loading": loading and not bool(items),
        "refresh_running": loading,
        "cached_at": int(_cache_time) if _cache_time else None,
        "count": viewport_total,
        "returned_count": len(filtered[offset:offset + limit]),
        "sampled": sampled,
        "total": len(items),
        "countries": countries,
        "categories": categories,
        "cities_by_country": cities_by_country,
        "city_centres_by_country": city_centres_by_country,
        "video": sum(1 for item in items if item.get("stream_type") in ("hls", "mjpeg", "youtube")),
        "clips": sum(1 for item in items if item.get("stream_type") == "mp4"),
        "snapshots": sum(1 for item in items if item.get("stream_type") == "image"),
        "source_links": sum(1 for item in items if item.get("stream_type") == "external"),
        "russia_total": len(ru_items),
        "russia_mapped": sum(1 for item in ru_items if item.get("lat") is not None and item.get("lng") is not None),
        "russia_video": sum(1 for item in ru_items if item.get("stream_type") in ("hls", "mjpeg", "youtube")),
        "russia_clips": sum(1 for item in ru_items if item.get("stream_type") == "mp4"),
        "russia_snapshots": sum(1 for item in ru_items if item.get("stream_type") == "image"),
        "source": source,
        "errors": errors,
        "license": "source-specific; see per-camera attribution",
        "cameras": filtered[offset:offset + limit],
    })


@app.get("/api/catalog-status")
def catalog_status():
    items, source, errors, loading = catalog_snapshot()
    by_country = {}
    by_source = {}
    by_city_ru = {}
    russia_unassigned_city_records = 0
    for item in items:
        country = item.get("country") or "unknown"
        provider = item.get("source") or "unknown"
        by_country[country] = by_country.get(country, 0) + 1
        by_source[provider] = by_source.get(provider, 0) + 1
        if country == "RU":
            city = (item.get("city") or "").strip()
            if city and city.casefold() not in ("россия", "russia", "ru", "город не указан"):
                by_city_ru[city] = by_city_ru.get(city, 0) + 1
            else:
                russia_unassigned_city_records += 1
    ru_items = [item for item in items if item.get("country") == "RU"]
    return jsonify({
        "ok": bool(items),
        "loading": loading,
        "total": len(items),
        "source": source,
        "errors": errors,
        "refresh_running": _refresh_running,
        "last_attempt": int(_refresh_last_attempt) if _refresh_last_attempt else None,
        "video": sum(1 for item in items if item.get("stream_type") in ("hls", "mjpeg", "youtube")),
        "clips": sum(1 for item in items if item.get("stream_type") == "mp4"),
        "snapshots": sum(1 for item in items if item.get("stream_type") == "image"),
        "source_links": sum(1 for item in items if item.get("stream_type") == "external"),
        "by_country": by_country,
        "by_source": by_source,
        "russia_total": len(ru_items),
        "russia_mapped": sum(1 for item in ru_items if item.get("lat") is not None and item.get("lng") is not None),
        "russia_video": sum(1 for item in ru_items if item.get("stream_type") in ("hls", "mjpeg", "youtube")),
        "russia_clips": sum(1 for item in ru_items if item.get("stream_type") == "mp4"),
        "russia_snapshots": sum(1 for item in ru_items if item.get("stream_type") == "image"),
        "russia_external": sum(1 for item in ru_items if item.get("stream_type") == "external"),
        "russia_by_city": dict(sorted(by_city_ru.items(), key=lambda row: row[1], reverse=True)),
        "russia_unassigned_city_records": russia_unassigned_city_records,
        "source_import_details": SOURCE_IMPORT_DETAILS,
        "cache_version": CAMERA_CACHE_SCHEMA,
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
