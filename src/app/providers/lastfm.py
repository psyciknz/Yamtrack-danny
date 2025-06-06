import logging
import requests

from urllib.parse import urlencode
from django.conf import settings
from django.core.cache import cache

from app import helpers
from app.models import MediaTypes, Sources
from app.providers import services

logger = logging.getLogger(__name__)

BASE_URL = "https://ws.audioscrobbler.com/2.0/"
BASE_PARAMS = {
    "api_key": settings.LASTFM_API_KEY,
    "format": "json",
}

def handle_error(error):
    resp = error.response
    status_code = getattr(resp, "status_code", None)
    logger.error("Last.fm API HTTPError → status %s; response body (truncated): %s",
                 status_code,
                 resp.text[:200])
    try:
        error_json = resp.json()
    except requests.exceptions.JSONDecodeError:
        logger.exception("Last.fm returned non‐JSON error")
        raise services.ProviderAPIError(Sources.LASTFM.value, error)
    code = error_json.get("error")
    message = error_json.get("message", "")
    if code and message:
        details = f"Last.fm error {code}: {message.rstrip('.')}"
        raise services.ProviderAPIError(Sources.LASTFM.value, error, details)
    raise services.ProviderAPIError(Sources.LASTFM.value, error)

def search(media_type: str, query: str, page: int = 1):
    cache_key = f"search_{Sources.LASTFM.value}_{media_type}_{query}_{page}"
    data = cache.get(cache_key)
    if data:
        logger.debug("Cache HIT for key '%s'", cache_key)
        return data
    else:
        logger.debug("Cache MISS for key '%s'", cache_key)
    if media_type == MediaTypes.ARTIST.value:
        method = "artist.search"
        param_key = "artist"
        result_container = "artistmatches"
        item_container = "artist"
        title_key = "name"
        id_key = "mbid"
        image_key = "image"
    elif media_type == MediaTypes.ALBUM.value:
        method = "album.search"
        param_key = "album"
        result_container = "albummatches"
        item_container = "album"
        title_key = "name"
        id_key = "mbid"
        image_key = "image"
    elif media_type == MediaTypes.MUSIC.value:
        method = "track.search"
        param_key = "track"
        result_container = "trackmatches"
        item_container = "track"
        title_key = "name"
        id_key = "mbid"
        image_key = "image"
    else:
        logger.error("Unsupported media_type '%s' passed to Last.fm.search", media_type)
        raise ValueError(f"Unsupported media_type for Last.fm search: {media_type}")
    params = {
        **BASE_PARAMS,
        "method": method,
        "limit": 20,
        "page": page,
        param_key: query,
    }
    logger.debug("Calling Last.fm → %s?%s", BASE_URL, urlencode(params))
    logger.debug(
        "Last.fm FINAL OUTGOING: url=%s, params=%s, headers=%s",
        BASE_URL, params, {"User-Agent": "Yamtrack/1.0"}
    )
    try:
        response = services.api_request(
            Sources.LASTFM.value,
            "GET",
            BASE_URL,
            params=params,
            headers={"User-Agent": "Yamtrack/1.0"}
        )
    except requests.exceptions.HTTPError as e:
        handle_error(e)
    logger.debug("Last.fm JSON search response: %s", response)
    results_node = response.get("results", {}).get(result_container, {})
    items = results_node.get(item_container, [])
    formatted = []
    for item in items:
        mbid = item.get(id_key) or item.get(title_key)
        img_list = item.get(image_key, [])
        image_url = settings.IMG_NONE
        for img in img_list:
            if img.get("size") in ("extralarge", "large"):
                image_url = img.get("#text") or settings.IMG_NONE
        formatted.append({
            "media_id": mbid,
            "source": Sources.LASTFM.value,
            "media_type": media_type,
            "title": item.get(title_key),
            "image": image_url,
        })
    total_results = int(response.get("results", {}).get("opensearch:totalResults", 0))
    per_page = int(response.get("results", {}).get("opensearch:itemsPerPage", 20))
    data = helpers.format_search_response(page, per_page, total_results, formatted)
    cache.set(cache_key, data, timeout=settings.CACHE_TIMEOUT)
    logger.info("Last.fm.search for '%s' returned %d/%d results (page %d)", query, len(formatted), total_results, page)
    return data

def track(media_id: str):
    cache_key = f"{Sources.LASTFM.value}_{MediaTypes.MUSIC.value}_{media_id}"
    data = cache.get(cache_key)
    if data:
        return data
    params = {
        **BASE_PARAMS,
        "method": "track.getInfo",
    }
    if looks_like_mbid(media_id):
        params["mbid"] = media_id
    else:
        if " - " in media_id:
            artist_name, track_name = media_id.split(" - ", 1)
            params["artist"] = artist_name
            params["track"] = track_name
        else:
            return None
    logger.debug("Calling Last.fm → %s?%s", BASE_URL, urlencode(params))
    try:
        response = services.api_request(
            Sources.LASTFM.value,
            "GET",
            BASE_URL,
            params=params,
            headers={"User-Agent": "Yamtrack/1.0"}
        )
    except requests.exceptions.HTTPError as e:
        handle_error(e)
    track_node = response.get("track", {})
    name = track_node.get("name")
    artist_name = track_node.get("artist", {}).get("name")
    mbid = track_node.get("mbid") or media_id
    duration_ms = int(track_node.get("duration", 0))
    duration_str = str(duration_ms // 1000) if duration_ms else None
    album_node = track_node.get("album", {})
    album_title = album_node.get("title")
    album_mbid = album_node.get("mbid")
    data = {
        "media_id": mbid,
        "source": Sources.LASTFM.value,
        "media_type": MediaTypes.MUSIC.value,
        "title": name,
        "details": {
            "artist": artist_name,
            "album": album_title,
            "duration": duration_str,
            "listeners": track_node.get("listeners"),
            "playcount": track_node.get("playcount"),
        },
        "image": None,
    }
    if album_node.get("image"):
        for img in album_node.get("image", []):
            if img.get("size") in ("extralarge", "mega"):
                data["image"] = img.get("#text")
                break
    cache.set(cache_key, data, timeout=settings.CACHE_TIMEOUT)
    return data

def looks_like_mbid(identifier: str) -> bool:
    return bool(identifier and len(identifier) == 36 and identifier.count("-") == 4)