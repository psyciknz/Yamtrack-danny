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

    # 1) Get (or create) the Item for this track
    track_item, _ = Item.objects.get_or_create(
        media_id   = meta["ratingKey"],
        source     = Sources.MANUAL.value,
        media_type = MediaTypes.MUSIC.value,
        defaults   = {
            "title": meta["title"],
            "image": settings.IMG_NONE,
        },
    )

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

    # 3) Build/get the Artist‐Item and Artist model
    artist_name = meta["grandparentTitle"]
    artist_item, _ = Item.objects.get_or_create(
        media_id   = artist_name,
        source     = Sources.MANUAL.value,
        media_type = MediaTypes.ARTIST.value,
        defaults   = {
            "title": artist_name,
            "image": settings.IMG_NONE,
        },
    )

    artist_obj, artist_created = Artist.objects.get_or_create(
        item = artist_item,
        user = user,
        defaults = {
            # ↓ ONLY set `status`; do NOT include progress/start_date/end_date here
            "status": Media.Status.COMPLETED.value if played else Media.Status.IN_PROGRESS.value,
        },
    )

    if not artist_created:
        # If this is already in the DB, update its status/repeats manually:
        if played:
            # if it was already marked completed, bump `repeats`
            if artist_obj.status == Media.Status.COMPLETED.value:
                artist_obj.repeats = F('repeats') + 1
            new_artist_status = Media.Status.COMPLETED.value
        else:
            # if this is a “play” event (<90%) → just set IN_PROGRESS if it wasn’t already
            if artist_obj.status not in (
                Media.Status.IN_PROGRESS.value,
                Media.Status.REPEATING.value,
                Media.Status.COMPLETED.value,
            ):
                new_artist_status = Media.Status.IN_PROGRESS.value
                # only set start_date if it doesn’t exist already
                if not artist_obj.start_date:
                    artist_obj.start_date = now
            else:
                new_artist_status = artist_obj.status
        # Directly update Artist table, skipping `process_status()`
        Artist.objects.filter(pk=artist_obj.pk).update(status=new_artist_status, repeats=artist_obj.repeats)

    # 4) Build/get the Album‐Item and Album model
    album_name = meta["parentTitle"]
    album_item, _ = Item.objects.get_or_create(
        media_id   = f"{artist_name}:{album_name}",  # e.g. “ArtistName:AlbumName”
        source     = Sources.MANUAL.value,
        media_type = MediaTypes.ALBUM.value,
        defaults   = {
            "title": album_name,
            "image": settings.IMG_NONE,
        },
    )

    album_obj, album_created = Album.objects.get_or_create(
        item = album_item,
        user = user,
        related_artist = artist_obj,
        defaults = {
            # ↓ ONLY set `status`; do NOT include progress/start_date/end_date here
            "status": Media.Status.COMPLETED.value if played else Media.Status.IN_PROGRESS.value,
        },
    )

    if not album_created:
        if played:
            if album_obj.status == Media.Status.COMPLETED.value:
                album_obj.repeats = F('repeats') + 1
            new_album_status = Media.Status.COMPLETED.value
        else:
            # if this is a “play” event (<90%) → just set IN_PROGRESS if it wasn’t already
            if album_obj.status not in (
                Media.Status.IN_PROGRESS.value,
                Media.Status.REPEATING.value,
                Media.Status.COMPLETED.value,
            ):
                new_album_status = Media.Status.IN_PROGRESS.value
                # only set start_date if it doesn’t exist
                if not album_obj.start_date:
                    album_obj.start_date = now
            else:
                new_album_status = album_obj.status

        # Directly update Album table, skipping `process_status()`
        Album.objects.filter(pk=album_obj.pk).update(
            status=new_album_status,
            repeats=album_obj.repeats,
            # no need to touch end_date (it’s read‐only),
            # and start_date was assigned on the Python object above if needed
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
    

    try:
        from app.providers.lastfm import track as get_track_info
        trk_info = get_track_info(f"{artist_name} - {meta['title']}")
        if trk_info:
            # Example: store track duration if your Music model has a `duration_ms` field
            duration_str = trk_info.get("duration")  # in milliseconds
            if duration_str and hasattr(music_obj, "duration_ms"):
                try:
                    music_obj.duration_ms = int(duration_str)
                    music_obj.save()
                except ValueError:
                    pass

            # If Last.fm provided a track-level image (via trk_info["album"]["image"]):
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

            if chosen and track_item.image in (settings.IMG_NONE, None):
                track_item.image = chosen
                track_item.save()
    except Exception:
        logger.exception("Failed to fetch Last.fm track info for '%s - %s'", artist_name, meta["title"])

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
