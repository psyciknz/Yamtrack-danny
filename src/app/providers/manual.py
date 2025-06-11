from app import models
from app.models import MediaTypes, Sources


def metadata(media_id, media_type):
    """Return the metadata for a manual media item."""
    item, _ = models.Item.objects.get_or_create(
        media_id=media_id,
        media_type=media_type,
        source=Sources.MANUAL.value,
        defaults={
            "title": str(media_id),
            "image": getattr(models.settings, "IMG_NONE", ""),
        },
    )
    # Fallback: If image is a known placeholder, use IMG_NONE
    known_placeholders = [
        "https://www.themoviedb.org/assets/2/v4/glyphicons/basic/glyphicons-basic-38-picture-grey-c2ebdbb057f2a7614185931650f8cee23fa137b93812ccb132b9df511df1cfac.svg",
        "",
        None,
    ]
    image = item.image
    if image in known_placeholders:
        image = getattr(models.settings, "IMG_NONE", "")

    response = {
        "media_id": item.media_id,
        "source": Sources.MANUAL.value,
        "media_type": item.media_type,
        "title": item.title,
        "max_progress": None,
        "image": image,  # Always set image, with fallback
        "synopsis": "No synopsis available.",
        "score": None,
        "score_count": None,
        "details": {},
        "related": {},
    }

    # Always add an 'id' key for template compatibility
    if "id" not in response and "media_id" in response:
        response["id"] = response["media_id"]
    # Always add an 'updated_at' key for template compatibility (None if not present)
    if "updated_at" not in response:
        response["updated_at"] = getattr(item, "updated_at", None)

    # TV/Season/Episode logic
    season_items = get_season_items(media_id)
    if season_items.count() > 0:
        response["details"]["seasons"] = season_items.count()
    num_episodes = process_seasons(season_items, response)
    set_max_progress(response, num_episodes, item.media_type)

    # Artist/Album/Track logic
    if media_type == MediaTypes.ARTIST.value:
        album_items = get_album_items(media_id)
        if album_items.count() > 0:
            response["details"]["albums"] = album_items.count()
            response["related"]["albums"] = [build_album_response(album) for album in album_items]
    if media_type == MediaTypes.ALBUM.value:
        track_items = get_track_items(media_id)
        if track_items.count() > 0:
            response["details"]["tracks"] = track_items.count()
            response["related"]["tracks"] = [build_track_response(track) for track in track_items]
    # For a single track, ensure image is set from the Item (already handled above)

    return response


def season(media_id, season_number):
    """Return the metadata for a manual season."""
    tv_metadata = metadata(media_id, MediaTypes.TV.value)
    return tv_metadata[f"season/{season_number}"]


def get_season_items(media_id):
    """Get all season items for a media ID."""
    return models.Item.objects.filter(
        media_id=media_id,
        source=Sources.MANUAL.value,
        media_type=MediaTypes.SEASON.value,
    )


def process_seasons(season_items, response):
    """Process all seasons and return total episode count."""
    num_episodes = 0

    for season in season_items:
        if "seasons" not in response["related"]:
            response["related"]["seasons"] = []

        season_episodes = get_season_episodes(season)
        episodes_response = build_episodes_response(season_episodes)
        season_response = build_season_response(
            season,
            episodes_response,
            season_episodes,
        )

        response[f"season/{season.season_number}"] = season_response

        season_response["title"] = response["title"]
        response["related"]["seasons"].append(season_response)
        num_episodes += season_episodes.count()

    return num_episodes


def build_season_response(season, episodes_response, season_episodes):
    """Build the season response dictionary."""
    return {
        "source": Sources.MANUAL.value,
        "media_id": season.media_id,
        "media_type": MediaTypes.SEASON.value,
        "title": season.title,
        "season_title": f"Season {season.season_number}",
        "image": season.image,
        "season_number": season.season_number,
        "episodes": episodes_response,
        "max_progress": season_episodes.count(),
        "score": None,
        "score_count": None,
        "details": {
            "episodes": season_episodes.count(),
        },
    }


def get_season_episodes(season):
    """Get all episodes for a season."""
    return models.Item.objects.filter(
        media_id=season.media_id,
        source=Sources.MANUAL.value,
        media_type=MediaTypes.EPISODE.value,
        season_number=season.season_number,
    )


def episode(media_id, season_number, episode_number):
    """Return the metadata for a manual episode."""
    season_metadata = season(media_id, season_number)
    for episode in season_metadata["episodes"]:
        if episode["episode_number"] == int(episode_number):
            return {
                "source": Sources.MANUAL.value,
                "media_id": media_id,
                "media_type": MediaTypes.EPISODE.value,
                "title": season_metadata["title"],
                "season_title": season_metadata["season_title"],
                "episode_title": episode["title"],
                "image": episode["image"],
            }

    return None


def process_episodes(season_metadata, episodes_in_db):
    """Process the episodes for the selected season."""
    tracked_episodes = {ep["item__episode_number"]: ep for ep in episodes_in_db}
    episodes_metadata = []

    for episode in season_metadata["episodes"]:
        episode_number = episode["episode_number"]
        watched = episode_number in tracked_episodes

        episode_data = {
            "source": Sources.MANUAL.value,
            "media_id": episode["media_id"],
            "media_type": MediaTypes.EPISODE.value,
            "season_number": season_metadata["season_number"],
            "episode_number": episode_number,
            "air_date": episode["air_date"],
            "image": episode["image"],
            "title": episode["title"],
            "overview": "No synopsis available.",
            "watched": watched,
            "end_date": tracked_episodes[episode_number]["end_date"]
            if watched
            else None,
            "repeats": tracked_episodes[episode_number]["repeats"] if watched else 0,
        }
        episodes_metadata.append(episode_data)

    return episodes_metadata


def build_episodes_response(season_episodes):
    """Build the episodes response list."""
    return [
        {
            "media_id": episode.media_id,
            "source": Sources.MANUAL.value,
            "title": episode.title,
            "image": episode.image,
            "episode_number": episode.episode_number,
            "air_date": None,
        }
        for episode in season_episodes
    ]


def set_max_progress(response, num_episodes, media_type):
    """Set the max progress and episode count in the response."""
    if num_episodes > 0:
        response["max_progress"] = num_episodes
        response["details"]["episodes"] = num_episodes
    elif media_type == MediaTypes.MOVIE.value:
        response["max_progress"] = 1


def get_album_items(media_id):
    """Get all album items for an artist media ID."""
    return models.Item.objects.filter(
        media_id=media_id,
        source=Sources.MANUAL.value,
        media_type=MediaTypes.ALBUM.value,
    )


def get_track_items(media_id):
    """Get all track items for an album media ID."""
    return models.Item.objects.filter(
        media_id=media_id,
        source=Sources.MANUAL.value,
        media_type=MediaTypes.MUSIC.value,
    )


def build_album_response(album):
    """Build the album response dictionary."""
    return {
        "source": Sources.MANUAL.value,
        "media_id": album.media_id,
        "media_type": MediaTypes.ALBUM.value,
        "title": album.title,
        "image": album.image,
        "details": {},
    }


def build_track_response(track):
    """Build the track response dictionary."""
    return {
        "source": Sources.MANUAL.value,
        "media_id": track.media_id,
        "media_type": MediaTypes.MUSIC.value,
        "title": track.title,
        "image": track.image,
        "details": {},
    }
