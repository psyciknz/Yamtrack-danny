import json, logging

from django.utils import timezone
from django.conf import settings
from django.db.models import F

import app
import app.providers
from app.models import (
    Item,
    Artist,
    Album,
    Music,
    Media,
    MediaTypes,
    Sources,
)

logger = logging.getLogger(__name__)


def process_payload(payload, user):
    """Process a Plex webhook payload."""
    logger.debug("Received Plex webhook payload: %s", json.dumps(payload, indent=2))
    event_type = payload.get("event")
    if not _is_supported_event(event_type):
        logger.info("Ignoring Plex webhook event type: %s", event_type)
        return

    if not _is_valid_user(payload, user):
        return

    ids = _extract_external_ids(payload)
    logger.debug("TMDB Episode ID: %s", ids["tmdb_id"])
    logger.debug("IMDB Episode ID: %s", ids["imdb_id"])
    logger.debug("TVDB Episode ID: %s", ids["tvdb_id"])

    media_type = _get_media_type(payload)
    if not media_type:
        logger.info("Ignoring Plex webhook type: %s", payload["Metadata"].get("type"))
        return

    if media_type == MediaTypes.TV.value:
        _process_tv(payload, user, ids)
    elif media_type == MediaTypes.MOVIE.value:
        _process_movie(payload, user, ids)
    elif media_type == MediaTypes.MUSIC.value:
        _process_music(payload, user)


def _is_supported_event(event_type):
    return event_type in ("media.scrobble", "media.play")


def _is_valid_user(payload, user):
    incoming_username = payload["Account"]["title"].strip().lower()

    stored_usernames = [
        u.strip().lower() for u in (user.plex_usernames or "").split(",") if u.strip()
    ]

    is_valid = incoming_username in stored_usernames

    if not is_valid:
        logger.info(
            "Plex username %s does not match any of: %s",
            incoming_username,
            stored_usernames,
        )
    return is_valid


def _extract_external_ids(payload):
    guids = payload["Metadata"].get("Guid", [])

    def get_id(prefix):
        return next(
            (
                guid["id"].replace(f"{prefix}://", "")
                for guid in guids
                if guid["id"].startswith(f"{prefix}://")
            ),
            None,
        )

    return {
        "tmdb_id": get_id("tmdb"),
        "imdb_id": get_id("imdb"),
        "tvdb_id": get_id("tvdb"),
    }


def _get_media_type(payload):
    meta_type = payload["Metadata"].get("type")
    if meta_type == "episode":
        return MediaTypes.TV.value
    if meta_type == "movie":
        return MediaTypes.MOVIE.value
    if meta_type == "track":
        return MediaTypes.MUSIC.value
    return None


def _process_tv(payload, user, ids):
    title = payload["Metadata"]["grandparentTitle"]
    media_id, season_number, episode_number = _find_tv_media_id(ids)

    if not media_id:
        logger.info("No TMDB ID found for TV show: %s", title)
        return

    if not season_number or not episode_number:
        logger.info(
            "Could not match TV show episode for %s with TMDB ID %s",
            title,
            media_id,
        )
        return
    logger.info("Detected TV show: %s", title)
    handle_tv_episode(media_id, season_number, episode_number, payload, user)


def _find_tv_media_id(ids):
    for ext_id, ext_type in [(ids["imdb_id"], "imdb_id"), (ids["tvdb_id"], "tvdb_id")]:
        if ext_id:
            response = app.providers.tmdb.find(ext_id, ext_type)
            logger.debug(
                "%s response: %s",
                ext_type.upper(),
                json.dumps(response, indent=2),
            )
            if (
                response.get("tv_episode_results")
                and len(response["tv_episode_results"]) > 0
            ):
                result = response["tv_episode_results"][0]
                show_id = result.get("show_id")
                season_number = result.get("season_number")
                episode_number = result.get("episode_number")
                return show_id, season_number, episode_number
    return None


def _process_movie(payload, user, ids):
    title = payload["Metadata"]["title"]
    logger.info("Detected movie: %s", title)
    if ids["tmdb_id"]:
        handle_movie(ids["tmdb_id"], payload, user)
    elif ids["imdb_id"]:
        response = app.providers.tmdb.find(ids["imdb_id"], "imdb_id")
        media_id = (
            response["movie_results"][0]["id"]
            if response.get("movie_results")
            else None
        )
        if media_id:
            handle_movie(media_id, payload, user)
        else:
            logger.info("No matching TMDB ID found for movie: %s", title)
    else:
        logger.info("No TMDB ID or IMDB ID found for movie: %s", title)
        

def _process_music(payload, user):
    """
    Map a `track` webhook to the new Music/Album/Artist models.
    """
    meta   = payload["Metadata"]
    played = payload["event"] == "media.scrobble"
    now    = timezone.now().replace(second=0, microsecond=0)

    logger.debug(f"[MUSIC] Processing track: {meta.get('title')} by {meta.get('grandparentTitle')} (album: {meta.get('parentTitle')})")
    logger.debug(f"[MUSIC] Payload: {json.dumps(payload, indent=2)}")

    # Fetch Last.fm metadata for track, artist, and album
    from app.providers.lastfm import track as get_track_info, search as lastfm_search
    artist_name = meta["grandparentTitle"]
    album_name = meta.get("parentTitle")
    track_title = meta["title"]
    trk_info = get_track_info(f"{artist_name} - {track_title}")
    logger.debug(f"[MUSIC] Last.fm track info: {trk_info}")
    # 1) Get (or create) the Item for this track
    track_item, track_created = Item.objects.get_or_create(
        media_id   = meta["ratingKey"],
        source     = Sources.LASTFM.value,
        media_type = MediaTypes.MUSIC.value,
        defaults   = {
            "title": track_title,
            "image": trk_info.get("image") or settings.IMG_NONE,
        },
    )
    logger.debug(f"[MUSIC] Track item: id={track_item.id}, title={track_item.title}, image={track_item.image}, created={track_created}")
    if not track_created and trk_info.get("image") and track_item.image != trk_info["image"]:
        logger.debug(f"[MUSIC] Updating track image from {track_item.image} to {trk_info['image']}")
        track_item.image = trk_info["image"]
        track_item.save(update_fields=["image"])

    # 2) Get (or create) the Music record itself
    music_obj, music_created = Music.objects.get_or_create(
        item = track_item,
        user = user,
        defaults = {
            "progress": 1 if played else 0,
            "status": Media.Status.COMPLETED.value if played else Media.Status.IN_PROGRESS.value,
            "start_date": None if played else now,
            "end_date": now if played else None,
        },
    )
    logger.debug(f"[MUSIC] Music object: id={music_obj.id}, status={music_obj.status}, created={music_created}")

    # 3) Build/get the Artist‐Item and Artist model
    # Try to get artist image from Last.fm search
    artist_image = None
    try:
        artist_search = lastfm_search(MediaTypes.ARTIST.value, artist_name, 1)
        logger.debug(f"[MUSIC] Last.fm artist search: {artist_search}")
        if artist_search and artist_search["results"]:
            artist_results = artist_search["results"]
            if artist_results and artist_results[0].get("image"):
                candidate = artist_results[0]["image"]
                # Check for Last.fm white star or TMDB SVG placeholder
                is_placeholder = _is_lastfm_white_star(candidate) or candidate == "https://www.themoviedb.org/assets/2/v4/glyphicons/basic/glyphicons-basic-38-picture-grey-c2ebdbb057f2a7614185931650f8cee23fa137b93812ccb132b9df511df1cfac.svg"
                if is_placeholder:
                    logger.debug(f"[MUSIC] Artist image is placeholder, using IMG_NONE")
                    artist_image = settings.IMG_NONE
                else:
                    artist_image = candidate
    except Exception as e:
        logger.exception(f"[MUSIC] Exception during artist image fetch: {e}")
        artist_image = None
    artist_item, artist_created = Item.objects.get_or_create(
        media_id   = artist_name,
        source     = Sources.LASTFM.value,
        media_type = MediaTypes.ARTIST.value,
        defaults   = {
            "title": artist_name,
            "image": artist_image or settings.IMG_NONE,
        },
    )
    logger.debug(f"[MUSIC] Artist item: id={artist_item.id}, title={artist_item.title}, image={artist_item.image}, created={artist_created}")
    # Always update image if new and not blank
    if artist_image and artist_item.image != artist_image:
        logger.debug(f"[MUSIC] Updating artist image from {artist_item.image} to {artist_image}")
        artist_item.image = artist_image
        artist_item.save(update_fields=["image"])
    artist_obj, _ = Artist.objects.get_or_create(
        item = artist_item,
        user = user,
        defaults = {
            "status": Media.Status.COMPLETED.value if played else Media.Status.IN_PROGRESS.value,
        },
    )

    # 4) Build/get the Album‐Item and Album model
    album_image = None
    if album_name:
        try:
            album_search = lastfm_search(MediaTypes.ALBUM.value, album_name, 1)
            logger.debug(f"[MUSIC] Last.fm album search: {album_search}")
            if album_search and album_search["results"]:
                album_results = album_search["results"]
                if album_results and album_results[0].get("image"):
                    album_image = album_results[0]["image"]
        except Exception as e:
            logger.exception(f"[MUSIC] Exception during album image fetch: {e}")
            album_image = None
    album_item, album_created = Item.objects.get_or_create(
        media_id   = f"{artist_name}:{album_name}",
        source     = Sources.LASTFM.value,
        media_type = MediaTypes.ALBUM.value,
        defaults   = {
            "title": album_name,
            "image": album_image or settings.IMG_NONE,
        },
    )
    logger.debug(f"[MUSIC] Album item: id={album_item.id}, title={album_item.title}, image={album_item.image}, created={album_created}")
    # Always update image if new and not blank
    if album_image and album_item.image != album_image:
        logger.debug(f"[MUSIC] Updating album image from {album_item.image} to {album_image}")
        album_item.image = album_image
        album_item.save(update_fields=["image"])
    album_obj, _ = Album.objects.get_or_create(
        item = album_item,
        user = user,
        related_artist = artist_obj,
        defaults = {
            "status": Media.Status.COMPLETED.value if played else Media.Status.IN_PROGRESS.value,
        },
    )

    # 5) Link the Music record to that Album (and, if necessary, update Music itself)
    music_obj.related_album = album_obj
    music_obj.save()  # Music.save() can run `process_status()` safely

    if not music_created:
        if played:
            # scrobble → mark complete / repeat
            if music_obj.status in (
                Media.Status.COMPLETED.value,
                Media.Status.REPEATING.value,
            ):
                music_obj.repeats = F('repeats') + 1
            music_obj.status = Media.Status.COMPLETED.value
            music_obj.end_date = now
            music_obj.progress = 1
        else:
            # “play” event (<90%) → just set IN_PROGRESS if it isn’t already
            if music_obj.status not in (
                Media.Status.IN_PROGRESS.value,
                Media.Status.REPEATING.value,
                Media.Status.COMPLETED.value,
            ):
                music_obj.status = Media.Status.IN_PROGRESS.value
                if not music_obj.start_date:
                    music_obj.start_date = now
        music_obj.save()

    logger.info(
        "%s track %s for user %s (%s)",
        "Scrobbled" if played else "Started",
        meta["title"],
        user.username,
        music_obj.status,
    )
    
    # Track-level image update logic
    try:
        from app.providers.lastfm import track as get_track_info
        trk_info = get_track_info(f"{artist_name} - {meta['title']}")
        logger.debug(f"[MUSIC] Last.fm track info (2nd fetch): {trk_info}")
        if trk_info:
            album_node = trk_info.get("album", {})
            images = album_node.get("image", []) if album_node else []
            chosen = next(
                (img["#text"] for img in images
                  if img.get("size") in ("extralarge","mega") and img.get("#text")),
                None
            )
            if not chosen:
                chosen = next(
                    (img["#text"] for img in images
                      if img.get("size") == "large" and img.get("#text")),
                    None
                )
            logger.debug(f"[MUSIC] Track-level chosen image: {chosen}, current track_item.image: {track_item.image}")
            if chosen and track_item.image in (settings.IMG_NONE, None):
                logger.debug(f"[MUSIC] Updating track image from {track_item.image} to {chosen}")
                track_item.image = chosen
                track_item.save()
        # Fallback: if still placeholder, use album or artist image
        if track_item.image in (settings.IMG_NONE, None):
            if album_image and album_image != settings.IMG_NONE:
                logger.debug(f"[MUSIC] Fallback: updating track image from {track_item.image} to album image {album_image}")
                track_item.image = album_image
                track_item.save(update_fields=["image"])
            elif artist_image and artist_image != settings.IMG_NONE:
                logger.debug(f"[MUSIC] Fallback: updating track image from {track_item.image} to artist image {artist_image}")
                track_item.image = artist_image
                track_item.save(update_fields=["image"])
    except Exception as e:
        logger.exception(f"[MUSIC] Exception during track-level image update: {e}")

    # 5) Finally, update the Music (track) record itself if needed
    if not music_created:
        if played:
            # scrobble → mark complete / repeat
            if music_obj.status in (
                Media.Status.COMPLETED.value,
                Media.Status.REPEATING.value,
            ):
                music_obj.repeats += 1
            music_obj.status = Media.Status.COMPLETED.value
            music_obj.end_date = now
            music_obj.progress = 1
        else:
            # “play” event (<90%) → just set IN_PROGRESS if it isn’t already
            if music_obj.status not in (
                Media.Status.IN_PROGRESS.value,
                Media.Status.REPEATING.value,
                Media.Status.COMPLETED.value,
            ):
                music_obj.status = Media.Status.IN_PROGRESS.value
                if not music_obj.start_date:
                    music_obj.start_date = now
        music_obj.save()

    logger.info(
        "%s track %s for user %s (%s)",
        "Scrobbled" if played else "Started",
        meta["title"],
        user.username,
        music_obj.status,
    )
def handle_movie(media_id, payload, user):
    """Handle movie object from payload."""
    movie_metadata = app.providers.tmdb.movie(media_id)
    movie_played = payload["event"] == "media.scrobble"
    progress = 1 if movie_played else 0
    now = timezone.now().replace(second=0, microsecond=0)

    # Get or create the movie item
    movie_item, _ = app.models.Item.objects.get_or_create(
        media_id=media_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.MOVIE.value,
        defaults={
            "title": movie_metadata["title"],
            "image": movie_metadata["image"],
        },
    )

    # Get or create the movie instance
    movie_instance, created = app.models.Movie.objects.get_or_create(
        item=movie_item,
        user=user,
        defaults={
            "progress": progress,
            "status": Media.Status.COMPLETED.value
            if movie_played
            else Media.Status.IN_PROGRESS.value,
            "start_date": now if not movie_played else None,
            "end_date": now if movie_played else None,
        },
    )

    if created:
        logger.info(
            "Created new movie instance for user %s: %s",
            user.username,
            movie_metadata["title"],
        )
    else:
        movie_instance.progress = progress

        if movie_played:
            # Always update end_date when movie is played
            movie_instance.end_date = now

            if movie_instance.status == Media.Status.COMPLETED.value:
                movie_instance.repeats += 1
            elif movie_instance.status == Media.Status.REPEATING.value:
                movie_instance.repeats += 1
                movie_instance.status = Media.Status.COMPLETED.value
            else:  # From IN_PROGRESS/PLANNING/PAUSED/DROPPED to COMPLETED
                movie_instance.status = Media.Status.COMPLETED.value
        elif movie_instance.status == Media.Status.COMPLETED.value:
            # Transition from COMPLETED to REPEATING
            movie_instance.status = Media.Status.REPEATING.value
            movie_instance.start_date = now  # Reset start date
            movie_instance.end_date = None  # Clear completion date
        elif movie_instance.status not in (
            Media.Status.REPEATING.value,
            Media.Status.IN_PROGRESS.value,
        ):
            # For other statuses (except REPEATING and IN_PROGRESS) set to IN_PROGRESS
            movie_instance.status = Media.Status.IN_PROGRESS.value
            if not movie_instance.start_date:
                movie_instance.start_date = now

        movie_instance.save()

        logger.info(
            "Updated movie instance for user %s: %s (status: %s)",
            user.username,
            movie_metadata["title"],
            movie_instance.status,
        )


def handle_tv_episode(media_id, season_number, episode_number, payload, user):
    """Add a TV show episode as watched."""
    tv_metadata = app.providers.tmdb.tv_with_seasons(
        media_id,
        [season_number],
    )
    season_metadata = tv_metadata[f"season/{season_number}"]

    tv_item, _ = app.models.Item.objects.get_or_create(
        media_id=media_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.TV.value,
        defaults={
            "title": tv_metadata["title"],
            "image": tv_metadata["image"],
        },
    )

    tv_instance, created = app.models.TV.objects.get_or_create(
        item=tv_item,
        user=user,
        defaults={
            "status": Media.Status.IN_PROGRESS.value,
        },
    )

    if created:
        logger.info(
            "Created new TV instance for user %s: %s",
            user.username,
            tv_metadata["title"],
        )
    elif not created and tv_instance.status not in (
        Media.Status.COMPLETED.value,
        Media.Status.REPEATING.value,
        Media.Status.IN_PROGRESS.value,
    ):
        tv_instance.status = Media.Status.IN_PROGRESS.value
        tv_instance.save()
        logger.info(
            "Updated TV instance for user %s: %s (status: %s)",
            user.username,
            tv_metadata["title"],
            tv_instance.status,
        )

    season_item, _ = app.models.Item.objects.get_or_create(
        media_id=media_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.SEASON.value,
        season_number=season_number,
        defaults={
            "title": tv_metadata["title"],
            "image": season_metadata["image"],
        },
    )

    season_instance, created = app.models.Season.objects.get_or_create(
        item=season_item,
        user=user,
        related_tv=tv_instance,
        defaults={
            "status": Media.Status.IN_PROGRESS.value,
        },
    )

    if created:
        logger.info(
            "Created new season instance for user %s: %s S%d",
            user.username,
            tv_metadata["title"],
            season_number,
        )
    elif not created and season_instance.status not in (
        Media.Status.COMPLETED.value,
        Media.Status.REPEATING.value,
        Media.Status.IN_PROGRESS.value,
    ):
        season_instance.status = Media.Status.IN_PROGRESS.value
        season_instance.save()
        logger.info(
            "Updated season instance for user %s: %s %d (status: %s)",
            user.username,
            tv_metadata["title"],
            season_number,
            season_instance.status,
        )

    episode_item, _ = app.models.Item.objects.get_or_create(
        media_id=media_id,
        source=Sources.TMDB.value,
        media_type=MediaTypes.EPISODE.value,
        season_number=season_number,
        episode_number=episode_number,
        defaults={
            "title": tv_metadata["title"],
            "image": season_metadata["image"],
        },
    )

    episode_played = payload["event"] == "media.scrobble"

    if episode_played:
        now = timezone.now().replace(second=0, microsecond=0)
        episode, created = app.models.Episode.objects.get_or_create(
            item=episode_item,
            related_season=season_instance,
            defaults={
                "end_date": now,
            },
        )

        if not created:
            episode.end_date = now
            episode.repeats += 1
            episode.save()

        logger.info(
            "Marked episode as played for user %s: %s S%d E%d",
            user.username,
            tv_metadata["title"],
            season_number,
            episode_number,
        )

def _is_lastfm_white_star(url):
    """Return True if the URL is the Last.fm white star placeholder image."""
    if not url:
        return False
    return url.endswith("/2a96cbd8b46e442fc41c2b86b821562f.png")
