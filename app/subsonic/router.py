"""Subsonic REST endpoints (ID3/tag-based navigation per spec 1.16.1)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from ..config import settings
from ..track_ids import parse_id
from ..providers.catalog import SqliteCatalogProvider, TrackCatalogProvider
from ..providers.factory import get_catalog, get_similarity, get_storage
from ..providers.similarity import SimilarityProvider
from ..providers.storage import TrackStorageProvider, guess_mimetype
from . import userdata
from .auth import subsonic_auth
from .response import (
    ERR_MISSING_PARAM,
    ERR_NOT_FOUND,
    SubsonicError,
    ok_response,
)
from .schemas import (
    album_shape,
    artist_id3_shape,
    genre_shape,
    song_shape,
)

router = APIRouter(prefix="/rest")

# ---- helpers ----------------------------------------------------------------

def _fmt(request: Request) -> str:
    f = request.query_params.get("f", "xml")
    return f if f in ("xml", "json") else "xml"


def _require_params(query, *names) -> str | None:
    for n in names:
        if query.get(n) in (None, ""):
            return n
    return None


def _parse_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


_HEX_DIGITS = set("0123456789abcdef")


def _parse_song_id(raw_id: str):
    """Song ids are local SQLite ids (ints) or network infohashes (40 hex chars).

    Kept lenient exactly like the previous int-only parsing for non-int values:
    anything that is neither raises the same Subsonic "Song not found" error.
    """
    try:
        return parse_id(raw_id)
    except ValueError:
        raise SubsonicError(ERR_NOT_FOUND, "Song not found")


def _song_dict(track, auth_ctx=None, album_id=None, artist_id=None, file_meta=True, tag_info=None):
    album_id = album_id or SqliteCatalogProvider.album_id(track.path)
    artist_id = artist_id or (SqliteCatalogProvider.artist_id(track.artist) if track.artist else "")
    return song_shape(
        track,
        album_id=album_id,
        artist_id=artist_id,
        parent=album_id,
        file_meta=file_meta,
        tag_info=tag_info,
    )


async def _songs_shapes(
    tracks: list,
    storage: TrackStorageProvider,
    *,
    file_meta: bool = True,
) -> list[dict]:
    """Build song element dicts, enriching each with file tag info fetched through
    the storage provider so no endpoint touches the filesystem directly."""
    shapes = []
    for t in tracks:
        tag_info = None
        if file_meta:
            tag_info = await storage.read_tag_info(t.track_id)
        shapes.append(_song_dict(t, None, file_meta=file_meta, tag_info=tag_info))
    return shapes


def _folder_stub() -> dict:
    """Synthetic single-disk stub for folder-based endpoints."""
    return {
        "id": "1",
        "name": "Music",
    }


# ---- system -----------------------------------------------------------------

@router.get("/ping.view")
async def ping(auth=Depends(subsonic_auth), request: Request = None):
    return ok_response({}, _fmt(request))


@router.get("/getLicense.view")
async def get_license(auth=Depends(subsonic_auth), request: Request = None):
    return ok_response(
        {"license": {"valid": True, "email": "self-hosted@example.com"}},
        _fmt(request),
    )


@router.get("/getMusicFolders.view")
async def get_music_folders(request: Request, auth=Depends(subsonic_auth)):
    return ok_response(
        {"musicFolders": {"musicFolder": [_folder_stub()]}},
        _fmt(request),
    )


@router.get("/getIndexes.view")
async def get_indexes(request: Request, auth=Depends(subsonic_auth)):
    # folder-based minimal stub
    return ok_response(
        {
            "indexes": {
                "ignoredArticles": "",
                "index": [{"name": "A-Z", "artist": []}],
                "child": [],
            }
        },
        _fmt(request),
    )


@router.get("/getMusicDirectory.view")
async def get_music_directory(id: str = Query(None), request: Request = None, auth=Depends(subsonic_auth)):
    return ok_response(
        {"directory": {"id": id or "1", "name": "Music", "child": []}},
        _fmt(request),
    )


# ---- extra system endpoints ---------------------------------------------------
# Modern clients (Navic, castafiore, ...) call a bunch of "admin"/misc endpoints
# on startup and during navigation. Absent endpoints yield 404, and many clients
# crash parsing that 404 as Subsonic JSON. Provide them all with valid (mostly
# empty) responses so every client connects cleanly.

@router.get("/getInternetRadioStations.view")
async def get_internet_radio_stations(request: Request, auth=Depends(subsonic_auth)):
    return ok_response(
        {"internetRadioStations": {"internetRadioStation": []}}, _fmt(request)
    )


@router.get("/getPlayQueue.view")
async def get_play_queue(request: Request, auth=Depends(subsonic_auth)):
    # Not implemented; return an empty playQueue so clients don't crash.
    return ok_response(
        {"playQueue": {"entry": [], "username": auth["username"], "changed": "1970-01-01T00:00:00", "changedBy": ""}},
        _fmt(request),
    )


@router.get("/getBookmarks.view")
async def get_bookmarks(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"bookmarks": {"bookmark": []}}, _fmt(request))


@router.get("/getShares.view")
async def get_shares(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"shares": {"share": []}}, _fmt(request))


@router.get("/getPodcasts.view")
async def get_podcasts(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"podcasts": {"channel": []}}, _fmt(request))


@router.get("/getUser.view")
async def get_user(username: str = Query(None), request: Request = None, auth=Depends(subsonic_auth)):
    return ok_response(
        {
            "user": {
                "username": username or auth["username"],
                "scrobblingEnabled": True,
                "maxBitRate": 0,
                "adminRole": True,
                "settingsRole": True,
                "downloadRole": True,
                "uploadRole": True,
                "playlistRole": True,
                "coverArtRole": True,
                "commentRole": True,
                "podcastRole": True,
                "streamRole": True,
                "jukeboxRole": True,
                "shareRole": True,
                "videoConversionRole": True,
            }
        },
        _fmt(request),
    )


@router.get("/getOpenSubsonicExtensions.view")
async def get_open_subsonic_extensions(request: Request, auth=Depends(subsonic_auth)):
    fmt = _fmt(request)
    extensions = [{"name": "songLyrics", "versions": [1]}]
    if fmt == "json":
        return ok_response({"openSubsonicExtensions": extensions}, fmt)
    return ok_response(
        {"openSubsonicExtensions": {"openSubsonicExtension": extensions}}, fmt
    )


@router.get("/getScanStatus.view")
async def get_scan_status(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"scanStatus": {"scanning": False, "count": 0}}, _fmt(request))


@router.get("/startScan.view")
async def start_scan(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"scanStatus": {"scanning": False, "count": 0}}, _fmt(request))


@router.get("/getSongsByGenre.view")
async def get_songs_by_genre(genre: str = Query(None), request: Request = None, auth=Depends(subsonic_auth)):
    return ok_response({"songsByGenre": {"song": []}}, _fmt(request))


@router.get("/getSearch.view")
async def get_search(request: Request, catalog: TrackCatalogProvider = Depends(get_catalog), auth=Depends(subsonic_auth)):
    # legacy search wrapper
    q = request.query_params.get("query", "") or request.query_params.get("any", "")
    artists, albums, songs = await catalog.search(q, 20, 20, 20) if q else (([], [], []))
    return ok_response(
        {
            "searchResult": {
                "offset": 0,
                "totalHits": len(songs),
                "match": [_song_dict(t, None, file_meta=False) for t in songs[:20]],
            }
        },
        _fmt(request),
    )


@router.get("/getNowPlaying.view")
async def get_now_playing(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"nowPlaying": {"entry": []}}, _fmt(request))


@router.get("/getArtistInfo.view")
async def get_artist_info(id: str = Query(None), request: Request = None, auth=Depends(subsonic_auth)):
    return ok_response({"artistInfo": {"biography": ""}}, _fmt(request))


@router.get("/getArtistInfo2.view")
async def get_artist_info2(id: str = Query(None), request: Request = None, auth=Depends(subsonic_auth)):
    return ok_response({"artistInfo2": {"biography": ""}}, _fmt(request))


@router.get("/getAlbumInfo.view")
async def get_album_info(id: str = Query(None), request: Request = None, auth=Depends(subsonic_auth)):
    return ok_response({"albumInfo": {"notes": ""}}, _fmt(request))


@router.get("/getAlbumInfo2.view")
async def get_album_info2(id: str = Query(None), request: Request = None, auth=Depends(subsonic_auth)):
    return ok_response({"albumInfo": {"notes": ""}}, _fmt(request))


@router.get("/getTopSongs.view")
async def get_top_songs(
    artist: str = Query(None),
    count: int = Query(20),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    """Top songs by an artist.

    The spec expects per-artist popularity ranking. We have no play-count
    ranking per artist, so we fall back to returning the artist's tracks
    (across all their albums) so clients never show an empty menu.
    ``artist`` may be a plain name (as sent by most clients) or an artist id.
    """
    fmt = _fmt(request)
    count = max(1, min(count, 500))
    name = artist or ""
    if name.startswith("ar-"):
        name = SqliteCatalogProvider._decode_name("ar-", name)
    if not name:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter artist")
    artist_id = SqliteCatalogProvider.artist_id(name)
    albums = await catalog.albums_by_artist(artist_id)
    tracks: list = []
    seen: set[int] = set()
    for album in albums:
        for t in await catalog.songs_in_album(album["id"]):
            if t.track_id in seen:
                continue
            seen.add(t.track_id)
            tracks.append(t)
    shapes = await _songs_shapes(tracks[:count], storage)
    return ok_response({"topSongs": {"song": shapes}}, fmt)


async def _find_lyrics_track(
    catalog: TrackCatalogProvider, artist: str | None, title: str | None
):
    """Best-effort lookup for legacy ``getLyrics`` which has no song id."""
    if not title:
        return None
    _, _, songs = await catalog.search(title, 0, 0, 20)
    if not songs:
        return None
    title_l = title.casefold()
    artist_l = (artist or "").casefold()
    for candidate in songs:
        if (candidate.title or "").casefold() != title_l:
            continue
        if artist_l and artist_l not in (candidate.artist or "").casefold():
            continue
        return candidate
    return songs[0]


@router.get("/getLyrics.view")
async def get_lyrics(
    artist: str = Query(None),
    title: str = Query(None),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    fmt = _fmt(request)
    track = await _find_lyrics_track(catalog, artist, title)
    lyrics = await storage.read_lyrics(track.track_id) if track else None
    text = "\n".join(line.get("value", "") for line in lyrics.lines) if lyrics else ""
    body: dict = {
        "artist": artist or (track.artist if track else ""),
        "title": title or (track.title if track else ""),
    }
    if fmt == "json":
        body["value"] = text
    else:
        body["__text__"] = text
    return ok_response({"lyrics": body}, fmt)


@router.get("/getLyricsBySongId.view")
async def get_lyrics_by_song_id(
    id: str = Query(None),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    try:
        track_id = _parse_song_id(id)
    except SubsonicError:
        raise
    except (TypeError, ValueError):
        raise SubsonicError(ERR_NOT_FOUND, "Song not found")
    track = await catalog.get_by_id(track_id)
    if not track:
        raise SubsonicError(ERR_NOT_FOUND, "Song not found")
    lyrics = await storage.read_lyrics(track_id)
    structured = []
    if lyrics and lyrics.lines:
        structured.append(
            {
                "displayArtist": track.artist or "",
                "displayTitle": track.title or "",
                "synced": bool(lyrics.synced),
                "line": lyrics.lines,
            }
        )
    return ok_response({"lyricsList": {"structuredLyrics": structured}}, _fmt(request))


@router.get("/getArtistImage.view")
async def get_artist_image(id: str = Query(None), request: Request = None, auth=Depends(subsonic_auth)):
    # no artist images on disk; return an empty ok body
    return Response(b"", media_type="image/jpeg")


@router.get("/getJukeboxStatus.view")
async def get_jukebox_status(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"jukeboxStatus": {"currentIndex": -1, "playing": False, "gain": 1.0}}, _fmt(request))


@router.get("/getJukeboxPlaylist.view")
async def get_jukebox_playlist(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"jukeboxPlaylist": {"entry": []}}, _fmt(request))


@router.get("/getVideos.view")
async def get_videos(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"videos": {"video": []}}, _fmt(request))


@router.get("/getSims.view")
async def get_sims(id: str = Query(None), count: int = Query(50), request: Request = None, auth=Depends(subsonic_auth)):
    return ok_response({"similarSongs": {"song": []}}, _fmt(request))


@router.get("/getSearch2.view")
async def get_search2(request: Request, catalog: TrackCatalogProvider = Depends(get_catalog), auth=Depends(subsonic_auth)):
    q = request.query_params.get("query", "")
    artists, albums, songs = await catalog.search(q, 20, 20, 20) if q else (([], [], []))
    return ok_response(
        {
            "searchResult2": {
                "artist": [_artist_child(a) for a in artists[:20]],
                "album": [_album_child(a) for a in albums[:20]],
                "song": [_song_dict(t, None, file_meta=False) for t in songs[:20]],
            }
        },
        _fmt(request),
    )


@router.get("/getChatMessages.view")
async def get_chat_messages(request: Request, auth=Depends(subsonic_auth)):
    return ok_response({"chatMessages": {"chatMessage": []}}, _fmt(request))


# ---- navigation (ID3) --------------------------------------------------------

@router.get("/getArtists.view")
async def get_artists(
    request: Request,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    artists = await catalog.list_artists()
    # group by first letter
    groups: dict[str, list] = {}
    for name, artist_id, album_count in artists:
        letter = name[0].upper() if name and name[0] else "#"
        groups.setdefault(letter, []).append(
            artist_id3_shape(name, artist_id, album_count)
        )
    index_elements = [{"name": k, "artist": v} for k, v in sorted(groups.items())]
    return ok_response(
        {"artists": {"ignoredArticles": "", "index": index_elements}},
        _fmt(request),
    )


@router.get("/getArtist.view")
async def get_artist(
    id: str = Query(None),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    missing = _require_params(request.query_params, "id") if request else None
    if missing:
        raise SubsonicError(ERR_MISSING_PARAM, f"Missing parameter {missing}")
    albums = await catalog.albums_by_artist(id)
    # artist name from the id decode
    name = SqliteCatalogProvider._decode_name("ar-", id)
    album_shapes = [album_shape(a) for a in albums]
    return ok_response(
        {
            "artist": {
                "id": id,
                "name": name or "Unknown",
                "albumCount": len(albums),
                "coverArt": id,
                "album": album_shapes,
            }
        },
        _fmt(request),
    )


@router.get("/getAlbum.view")
async def get_album(
    id: str = Query(None),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    album = await catalog.get_album(id)
    if not album:
        raise SubsonicError(ERR_NOT_FOUND, "Album not found")
    songs = await catalog.songs_in_album(id)
    song_shapes = await _songs_shapes(songs, storage)
    shape = album_shape(album)
    shape["song"] = song_shapes
    return ok_response({"album": shape}, _fmt(request))


@router.get("/getSong.view")
async def get_song(
    id: str = Query(None),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    try:
        track_id = _parse_song_id(id)
    except SubsonicError:
        raise
    except (TypeError, ValueError):
        raise SubsonicError(ERR_NOT_FOUND, "Song not found")
    track = await catalog.get_by_id(track_id)
    if not track:
        raise SubsonicError(ERR_NOT_FOUND, "Song not found")
    tag_info = await storage.read_tag_info(track_id)
    return ok_response({"song": _song_dict(track, tag_info=tag_info)}, _fmt(request))


@router.get("/getGenres.view")
async def get_genres(
    request: Request,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    genres = await catalog.genres()
    shapes = [genre_shape(name, sc, ac) for name, sc, ac in genres]
    return ok_response({"genres": {"genre": shapes}}, _fmt(request))


# ---- search -----------------------------------------------------------------

@router.get("/search3.view")
async def search3(
    query: str = Query(""),
    artistCount: int = Query(20),
    artistOffset: int = Query(0),
    albumCount: int = Query(20),
    albumOffset: int = Query(0),
    songCount: int = Query(20),
    songOffset: int = Query(0),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    if not query:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter query")
    artists, albums, songs = await catalog.search(query, artistCount, albumCount, songCount)
    artist_shapes = [
        artist_id3_shape(name, SqliteCatalogProvider.artist_id(name), 0)
        for name in artists[artistOffset:]
    ]
    album_shapes = [album_shape(a) for a in albums[albumOffset:]]
    song_shapes = await _songs_shapes(songs[songOffset:], storage)
    return ok_response(
        {
            "searchResult3": {
                "artist": artist_shapes,
                "album": album_shapes,
                "song": song_shapes,
            }
        },
        _fmt(request),
    )


@router.get("/search2.view")
async def search2(
    query: str = Query(""),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    # legacy: reuse search3 data but present as SearchResult2 (Child albums)
    artists, albums, songs = await catalog.search(query)
    artist_shapes = [_artist_child(a) for a in artists]
    album_shapes = [_album_child(a) for a in albums]
    song_shapes = [_song_dict(t, None, file_meta=False) for t in songs]
    return ok_response(
        {"searchResult2": {"artist": artist_shapes, "album": album_shapes, "song": song_shapes}},
        _fmt(request),
    )


def _artist_child(name: str) -> dict:
    return {
        "id": SqliteCatalogProvider.artist_id(name),
        "isDir": True,
        "title": name,
        "artist": name,
    }


def _album_child(album: dict) -> dict:
    return {
        "id": album["id"],
        "isDir": True,
        "title": album["name"],
        "artist": album.get("artist", ""),
        "artistId": album.get("artistId", ""),
    }


# ---- lists ------------------------------------------------------------------

@router.get("/getAlbumList2.view")
@router.get("/getAlbumList.view")
async def get_album_list(
    type: str = Query(None),
    size: int = Query(10),
    offset: int = Query(0),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    if not type:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter type")
    size = max(1, min(size, 500))
    albums = await catalog.list_albums(type, size, offset)
    key = "albumList2" if request.url.path.endswith("getAlbumList2.view") else "albumList"
    shapes = [album_shape(a) for a in albums]
    return ok_response({key: {"album": shapes}}, _fmt(request))


@router.get("/getRandomSongs.view")
async def get_random_songs(
    size: int = Query(10),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    size = max(1, min(size, 500))
    songs = await catalog.random_songs(size)
    shapes = await _songs_shapes(songs, storage)
    return ok_response(
        {"randomSongs": {"song": shapes}},
        _fmt(request),
    )


# ---- similarity ---------------------------------------------------------------

@router.get("/getSimilarSongs.view")
@router.get("/getSimilarSongs2.view")
async def get_similar_songs(
    id: str = Query(None),
    count: int = Query(50),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    similarity: SimilarityProvider = Depends(get_similarity),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    try:
        track_id = _parse_song_id(id)
    except SubsonicError:
        raise
    except (TypeError, ValueError):
        raise SubsonicError(ERR_NOT_FOUND, "Song not found")
    similar = await similarity.find_similar(track_id, count)
    key = "similarSongs2" if request.url.path.endswith("getSimilarSongs2.view") else "similarSongs"
    shapes = await _songs_shapes(similar, storage)
    return ok_response(
        {key: {"song": shapes}},
        _fmt(request),
    )


# ---- playlists ---------------------------------------------------------------

@router.get("/getPlaylists.view")
async def get_playlists(
    request: Request,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    playlists = userdata.list_playlists(auth["username"])
    shapes = []
    for p in playlists:
        tracks = await _load_tracks(catalog, p["track_ids"])
        shapes.append(_playlist_shape(p, tracks))
    return ok_response({"playlists": {"playlist": shapes}}, _fmt(request))


def _playlist_shape(p: dict, tracks: list | None = None) -> dict:
    count = len(tracks) if tracks is not None else (p.get("song_count", len(p.get("track_ids", []))))
    duration = (
        int(sum(t.duration for t in tracks))
        if tracks is not None
        else int(p.get("duration", 0))
    )
    return {
        "id": str(p["id"]),
        "name": p["name"],
        "owner": p["owner"],
        "songCount": count,
        "duration": duration,
        "created": p.get("created_at", "1970-01-01T00:00:00"),
        "changed": p.get("created_at", "1970-01-01T00:00:00"),
        "comment": "",
    }


async def _load_tracks(catalog, track_ids: list[int | str]):
    out = []
    for tid in track_ids:
        t = await catalog.get_by_id(tid)
        if t:
            out.append(t)
    return out


@router.get("/getPlaylist.view")
async def get_playlist(
    id: str = Query(None),
    request: Request = None,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    pl = userdata.get_playlist(_parse_int(id), auth["username"])
    if not pl:
        raise SubsonicError(ERR_NOT_FOUND, "Playlist not found")
    tracks = await _load_tracks(catalog, pl["track_ids"])
    shape = _playlist_shape(pl, tracks)
    shape["entry"] = [_song_dict(t, None, file_meta=False) for t in tracks]
    return ok_response({"playlist": shape}, _fmt(request))

@router.get("/createPlaylist.view")
@router.post("/createPlaylist.view")
async def create_playlist(
    request: Request,
    name: str = Query(None),
    songId: list[str] = Query([]),
    playlistId: str = Query(None),
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    user = auth["username"]
    # createPlaylist with playlistId acts as an update
    if playlistId:
        if not userdata.get_playlist(_parse_int(playlistId), user):
            raise SubsonicError(ERR_NOT_FOUND, "Playlist not found")
        _apply_playlist_items(playerId=_parse_int(playlistId), song_ids=[_parse_song_id(s) for s in songId])
        return ok_response({}, _fmt(request))
    if not name:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter name")
    ids = [_parse_song_id(s) for s in songId]
    pid = userdata.create_playlist(user, name)
    if ids:
        userdata.set_playlist_songs(pid, ids)
    pl = userdata.get_playlist(pid, auth["username"])
    tracks = await _load_tracks(catalog, pl["track_ids"])
    shape = _playlist_shape(pl, tracks)
    return ok_response({"playlist": shape}, _fmt(request))


def _apply_playlist_items(playerId: int, song_ids: list[int | str]) -> None:
    userdata.set_playlist_songs(playerId, song_ids)


@router.get("/updatePlaylist.view")
@router.post("/updatePlaylist.view")
async def update_playlist(
    request: Request,
    playlistId: str = Query(None),
    name: str = Query(None),
    songIdToAdd: list[str] = Query([]),
    auth=Depends(subsonic_auth),
):
    if not playlistId:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter playlistId")
    pid = _parse_int(playlistId)
    pl = userdata.get_playlist(pid, auth["username"])
    if not pl:
        raise SubsonicError(ERR_NOT_FOUND, "Playlist not found")
    if name:
        with _userdb_conn() as conn:
            conn.execute("UPDATE playlists SET name = ? WHERE id = ?", (name, pid))
            conn.commit()
    if songIdToAdd:
        current = list(pl["track_ids"])
        for s in songIdToAdd:
            tid = _parse_song_id(s)
            if tid not in current:
                current.append(tid)
        userdata.set_playlist_songs(pid, current)
    return ok_response({}, _fmt(request))


def _userdb_conn():
    import sqlite3
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    return conn


@router.get("/deletePlaylist.view")
@router.post("/deletePlaylist.view")
async def delete_playlist(
    request: Request,
    id: str = Query(None),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    if not userdata.get_playlist(_parse_int(id), auth["username"]):
        raise SubsonicError(ERR_NOT_FOUND, "Playlist not found")
    userdata.delete_playlist(_parse_int(id))
    return ok_response({}, _fmt(request))


# ---- user data ---------------------------------------------------------------

@router.get("/star.view")
@router.post("/star.view")
async def star(
    request: Request,
    id: list[str] = Query([]),
    albumId: list[str] = Query([]),
    artistId: list[str] = Query([]),
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    user = auth["username"]
    for sid in id:
        userdata.star(user, _parse_song_id(sid))
    return ok_response({}, _fmt(request))


@router.get("/unstar.view")
@router.post("/unstar.view")
async def unstar(
    request: Request,
    id: list[str] = Query([]),
    albumId: list[str] = Query([]),
    artistId: list[str] = Query([]),
    auth=Depends(subsonic_auth),
):
    user = auth["username"]
    for sid in id:
        userdata.unstar(user, _parse_song_id(sid))
    return ok_response({}, _fmt(request))


@router.get("/setRating.view")
@router.post("/setRating.view")
async def set_rating(
    request: Request,
    id: str = Query(None),
    rating: int = Query(0),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    user = auth["username"]
    kind = "album" if id.startswith(("al-", "ar-")) else "track"
    userdata.set_rating(user, kind, id, rating)
    return ok_response({}, _fmt(request))


@router.get("/scrobble.view")
@router.post("/scrobble.view")
async def scrobble(
    request: Request,
    id: str = Query(None),
    time: str = Query(None),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    user = auth["username"]
    userdata.record_scrobble(user, _parse_song_id(id))
    return ok_response({}, _fmt(request))


@router.get("/getStarred.view")
@router.get("/getStarred2.view")
async def get_starred(
    request: Request,
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    user = auth["username"]
    ids = userdata.starred_ids(user)
    tracks = await _load_tracks(catalog, sorted(ids, key=str))
    songs = await _songs_shapes(tracks, storage)
    key = "starred2" if request.url.path.endswith("getStarred2.view") else "starred"
    return ok_response(
        {key: {"artist": [], "album": [], "song": songs}},
        _fmt(request),
    )


# ---- streaming ---------------------------------------------------------------

@router.get("/stream.view")
async def stream(
    request: Request,
    id: str = Query(None),
    maxBitRate: str = Query(None),
    format: str = Query(None),
    storage: TrackStorageProvider = Depends(get_storage),
    catalog: TrackCatalogProvider = Depends(get_catalog),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    try:
        track_id = _parse_song_id(id)
    except SubsonicError:
        raise
    except (TypeError, ValueError):
        raise SubsonicError(ERR_NOT_FOUND, "Song not found")

    handle = await storage.get_file_path_or_stream(track_id)
    if handle is None:
        # Still unavailable after the provider had its chance to fetch it
        # (P2P download). Report the same error as before.
        raise SubsonicError(ERR_NOT_FOUND, "File not found")

    path = handle.path
    suffix = Path(path).suffix.lower()
    media_type = guess_mimetype(path)

    # transcoding: only if a different format is explicitly requested.
    requested_fmt = (format or "").lower().lstrip(".")
    transcode = requested_fmt and requested_fmt != suffix.lstrip(".")
    if transcode:
        return await _transcode_stream(request, storage, track_id, path, requested_fmt, media_type)

    return await _file_stream(request, storage, track_id, path, media_type, handle.size)


async def _file_stream(
    request: Request, storage, track_id: int, path: str, media_type: str, file_size: int | None = None
) -> Response:
    if not file_size or file_size <= 0:
        file_size = _full_size(path)
    range_header = request.headers.get("range")

    if range_header:
        m = range_header.split("=")
        if len(m) == 2 and m[0].lower() == "bytes":
            try:
                parts = m[1].split("-")
                start = int(parts[0]) if parts[0] else 0
                end = int(parts[1]) if len(parts) > 1 and parts[1] else None
                if start >= file_size:
                    return Response(status_code=416)
                data, rstart, rend = await storage.read_file_range(track_id, start, end)
                if data is None:
                    return Response(status_code=416)
                headers = {
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes {rstart}-{rend}/{file_size}",
                    "Content-Length": str(len(data)),
                }
                return Response(
                    content=data,
                    status_code=206,
                    media_type=media_type,
                    headers=headers,
                )
            except (ValueError, TypeError):
                pass

    data, _, _ = (await storage.read_file_range(track_id, None, None)) or (b"", 0, 0)
    return Response(
        content=data,
        media_type=media_type,
        headers={"Accept-Ranges": "bytes", "Content-Length": str(len(data) or file_size)},
    )


def _full_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except Exception:
        return 0


async def _transcode_stream(request: Request, storage, track_id: int, path: str, out_fmt: str, in_type: str) -> StreamingResponse:
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    # map requested format to ffmpeg codec/ext
    fmt_map = {
        "mp3": ("libmp3lame", "mp3", "audio/mpeg"),
        "opus": ("libopus", "opus", "audio/opus"),
    }
    out_spec = fmt_map.get(out_fmt)
    if not out_spec:
        return await _file_stream(request, storage, track_id, path, in_type)  # passthrough fallback
    codec, ext, out_mime = out_spec
    cmd = [
        ffmpeg, "-nostdin", "-v", "error",
        "-i", path,
        "-map", "0:a:0",
        "-codec:a", codec,
        "-f", ext,
        "pipe:1",
    ]

    def generate():
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=65536
        )
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                yield chunk
        finally:
            proc.stdout.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()

    return StreamingResponse(
        generate(),
        media_type=out_mime,
        headers={
            "Content-Type": out_mime,
            "Cache-Control": "no-cache",
        },
    )


@router.get("/download.view")
async def download(
    request: Request,
    id: str = Query(None),
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    try:
        track_id = _parse_song_id(id)
    except SubsonicError:
        raise
    except (TypeError, ValueError):
        raise SubsonicError(ERR_NOT_FOUND, "Song not found")
    handle = await storage.get_file_path_or_stream(track_id)
    if handle is None:
        raise SubsonicError(ERR_NOT_FOUND, "File not found")
    track = await catalog.get_by_id(track_id)
    filename = f"{track.title if track else 'track'}{Path(handle.path).suffix}"
    return FileResponse(handle.path, media_type=handle.content_type, filename=filename)


@router.get("/getCoverArt.view")
async def get_cover_art(
    request: Request,
    id: str = Query(None),
    size: int = Query(None),
    catalog: TrackCatalogProvider = Depends(get_catalog),
    storage: TrackStorageProvider = Depends(get_storage),
    auth=Depends(subsonic_auth),
):
    if not id:
        raise SubsonicError(ERR_MISSING_PARAM, "Missing parameter id")
    # cover art id == album id, artist id or track id; resolve to a track.
    # Clients may repeat the type prefix ("al-al-..."), so normalize first.
    art_id = id
    for prefix in ("al-", "ar-"):
        while art_id.startswith(prefix):
            art_id = art_id[len(prefix):]
    track_id = None
    if len(art_id) == 40 and all(c in _HEX_DIGITS for c in art_id.lower()):
        # network song id (torrent infohash): the cover is the embedded
        # artwork of that track's payload
        track_id = art_id.lower()
    else:
        try:
            track_id = int(art_id)
        except ValueError:
            if id.startswith("ar-"):
                for album in await catalog.albums_by_artist(id):
                    songs = await catalog.songs_in_album(album["id"])
                    if songs:
                        track_id = songs[0].track_id
                        break
            elif id.startswith("al-"):
                songs = await catalog.songs_in_album(id)
                if songs:
                    track_id = songs[0].track_id
    if track_id is not None:
        art = await storage.read_cover(track_id)
        if art:
            data, mime = art
            return Response(content=data, media_type=mime)
    dc = settings.base_dir / "static" / "default-cover.svg"
    if dc.exists():
        return FileResponse(str(dc), media_type="image/svg+xml")
    raise SubsonicError(ERR_NOT_FOUND, "Cover art not found")
