"""Builders that map internal models to Subsonic XML/JSON entity shapes.

Kept as pure functions so every endpoint produces consistent Child / AlbumID3 /
ArtistID3 elements.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..models.track import TrackMetadata
from ..providers.catalog import SqliteCatalogProvider
from ..providers.storage import guess_mimetype

_media_ext = {".mp3", ".flac", ".ogg", ".m4a", ".wav", ".opus"}
_bitrates = {"mp3": 192, "flac": 900, "ogg": 160, "m4a": 192, "aac": 192, "wav": 1411, "opus": 160}


def song_shape(
    track: TrackMetadata,
    *,
    album_id: str | None = None,
    artist_id: str | None = None,
    parent: str | None = None,
    file_meta: bool = True,
    tag_info: dict | None = None,
) -> dict[str, Any]:
    """Turn a track into a Subsonic ``Child`` song element.

    ``tag_info`` optionally carries enriched metadata (size, bit_rate, track,
    genre, year ...) gathered by the storage provider layer; when absent we fall
    back to the model's fields only.
    """
    tag_info = tag_info or {}
    path = track.path
    suffix = Path(path).suffix.lstrip(".").lower() if path else ""
    d: dict[str, Any] = {
        "id": str(track.track_id),
        "parent": parent or (album_id or ""),
        "isDir": False,
        "title": track.title,
        "album": track.album or "",
        "artist": track.artist,
        "coverArt": track.cover_art_id or (album_id or ""),
        "duration": int(track.duration or 0),
        "contentType": guess_mimetype(path) if file_meta and path else "audio/mpeg",
        "suffix": suffix or "mp3",
        "path": path,
        "size": int(tag_info.get("size") or 0),
        "isVideo": False,
        "created": track.created or "1970-01-01T00:00:00",
        "albumId": album_id or "",
        "artistId": artist_id or (SqliteCatalogProvider.artist_id(track.artist) if track.artist else ""),
        "type": "music",
    }
    bit_rate = tag_info.get("bit_rate")
    if bit_rate:
        d["bitRate"] = int(bit_rate / 1000)
    elif file_meta and suffix:
        d["bitRate"] = _bitrates.get(suffix, 192)

    if tag_info.get("track"):
        try:
            d["track"] = int(str(tag_info["track"]).split("/")[0])
        except (ValueError, TypeError):
            pass
    if tag_info.get("genre"):
        d["genre"] = tag_info["genre"]
    year = tag_info.get("year")
    if year:
        d["year"] = int(str(year)[:4]) if str(year).isdigit() and tag_info.get("album") is not None else None
    if "year" not in d and year:
        d["year"] = year[:4] if isinstance(year, str) and year[:4].isdigit() else year
    if "similarity" in track.extra:
        d["userRating"] = min(5, max(1, int(round(track.extra["similarity"] * 5))))
    return d


def album_shape(album_dict: dict[str, Any]) -> dict[str, Any]:
    # album_dict produced by the catalog (already has id/name/artist/...)
    return {
        "id": album_dict["id"],
        "name": album_dict["name"],
        "artist": album_dict.get("artist", ""),
        "artistId": album_dict.get("artistId", ""),
        "coverArt": album_dict.get("coverArt", album_dict["id"]),
        "songCount": album_dict.get("songCount", 0),
        "duration": album_dict.get("duration", 0),
        "created": album_dict.get("created", "1970-01-01T00:00:00"),
        "albumId": album_dict["id"],
    }


def artist_id3_shape(name: str, artist_id: str, album_count: int) -> dict[str, Any]:
    return {
        "id": artist_id,
        "name": name,
        "albumCount": album_count,
    }


def genre_shape(name: str, song_count: int, album_count: int) -> dict[str, Any]:
    return {"__text__": name, "songCount": song_count, "albumCount": album_count}
