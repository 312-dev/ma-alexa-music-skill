"""Runtime patches making Music Assistant's OpenSubsonic list paths fast.

Upstream ``OpenSonicProvider.get_playlist_tracks`` fetches the full album
(``getAlbum`` + ``getAlbumInfo2``) and lyrics (``getLyricsBySongId``) for every
entry inside the enumeration loop. Because playlist tracks are always resolved
from the provider, enqueuing a large playlist fans a single ``getPlaylist`` call
out into thousands of serial Subsonic requests -- about two minutes for a
718-track playlist on this deployment.

None of that is needed to enqueue a track: ``parse_track`` builds the album
reference from the playlist entry itself, and lyrics are fetched on demand at
playback via ``get_track``. This module swaps in a version that does the single
``getPlaylist`` call and parses entries locally.

MA ships as the official (read-only) image here while Music Assistant is bind-mounted, so
this is an in-process stopgap for the upstream fix (music-assistant/server:
"Resolve OpenSubsonic playlist tracks without per-track album and lyrics
fetches"). Once the MA image on this host carries that fix, ``already_fixed()``
returns True and ``apply()`` declines, so the patch retires itself.

Note: the replacement is a plain coroutine (no ``@use_cache``); a cold resolve is
now ~1s, and dropping the 3h cache means playlist edits are reflected on the next
play. That is an acceptable trade for a stopgap.
"""

from __future__ import annotations

import inspect
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from logging import Logger

# original methods, keyed by attribute name, so restore() can put them back
_ORIGINALS: dict[str, Any] = {}


async def _fast_get_playlist_tracks(
    self: Any, prov_playlist_id: str, page: int = 0
) -> list[Any]:
    """Resolve playlist tracks with one getPlaylist call and no per-track fetches."""
    from libopensonic.errors import DataNotFoundError, ParameterError
    from music_assistant_models.errors import MediaNotFoundError

    from music_assistant.providers.opensubsonic.parsers import parse_track

    result: list[Any] = []
    if page > 0:
        # paging not supported; the whole list is returned at once
        return result
    started = time.monotonic()
    try:
        sonic_playlist = await self.conn.get_playlist(prov_playlist_id)
    except (ParameterError, DataNotFoundError) as err:
        raise MediaNotFoundError(f"Playlist {prov_playlist_id} not found") from err
    if not sonic_playlist.entry:
        return result
    for index, sonic_song in enumerate(sonic_playlist.entry, 1):
        self._set_loudness(sonic_song)
        track = parse_track(self.logger, self.instance_id, sonic_song)
        track.position = index
        result.append(track)
    self.logger.info(
        "subsonic playlist patch: resolved playlist %s in %.2fs (%d tracks)",
        prov_playlist_id,
        time.monotonic() - started,
        len(result),
    )
    return result


async def _fast_search(
    self: Any, search_query: str, media_types: list[Any], limit: int = 20
) -> Any:
    """Search without fetching lyrics for every hit."""
    from music_assistant_models.enums import MediaType
    from music_assistant_models.media_items import SearchResults

    from music_assistant.providers.opensubsonic.parsers import (
        parse_album,
        parse_artist,
        parse_track,
    )

    artists = limit if MediaType.ARTIST in media_types else 0
    albums = limit if MediaType.ALBUM in media_types else 0
    songs = limit if MediaType.TRACK in media_types else 0
    if not (artists or albums or songs):
        return SearchResults()
    answer = await self.conn.search3(
        query=search_query,
        artist_count=artists,
        artist_offset=0,
        album_count=albums,
        album_offset=0,
        song_count=songs,
        song_offset=0,
    )
    ar = [parse_artist(self.instance_id, e) for e in answer.artist] if answer.artist else []
    al = (
        [parse_album(self.logger, self.instance_id, e) for e in answer.album]
        if answer.album
        else []
    )
    tr = []
    if answer.song:
        for entry in answer.song:
            self._set_loudness(entry)
            tr.append(parse_track(self.logger, self.instance_id, entry))
    return SearchResults(artists=ar, albums=al, tracks=tr)


async def _fast_get_artist_toptracks(self: Any, prov_artist_id: str) -> list[Any]:
    """Get an artist's top tracks without fetching lyrics for each one."""
    from libopensonic.errors import DataNotFoundError
    from music_assistant_models.errors import MediaNotFoundError

    from music_assistant.providers.opensubsonic.parsers import (
        NAVI_VARIOUS_PREFIX,
        UNKNOWN_ARTIST_ID,
        parse_track,
    )

    if prov_artist_id == UNKNOWN_ARTIST_ID or prov_artist_id.startswith(NAVI_VARIOUS_PREFIX):
        return []
    try:
        sonic_artist = await self.conn.get_artist(prov_artist_id)
    except DataNotFoundError as e:
        raise MediaNotFoundError(f"Artist {prov_artist_id} not found") from e
    songs = await self.conn.get_top_songs(sonic_artist.name)
    tracks = []
    for entry in songs:
        self._set_loudness(entry)
        tracks.append(parse_track(self.logger, self.instance_id, entry))
    return tracks


# (attribute, replacement, what changed) -- each is installed independently, so a
# partial upstream fix retires only the parts it actually covers
_PATCHES: tuple[tuple[str, Any, str], ...] = (
    ("get_playlist_tracks", _fast_get_playlist_tracks, "single getPlaylist per enqueue"),
    ("search", _fast_search, "no per-hit lyrics fetch"),
    ("get_artist_toptracks", _fast_get_artist_toptracks, "no per-track lyrics fetch"),
)


def _unwrapped(func: Any) -> Any:
    """Follow ``functools.wraps`` so we read the real function body, not a decorator."""
    return getattr(func, "__wrapped__", func)


def _provider_cls() -> Any:
    from music_assistant.providers.opensubsonic.sonic_provider import OpenSonicProvider

    return OpenSonicProvider


def already_fixed(name: str = "get_playlist_tracks") -> bool:
    """
    True if the installed MA no longer fetches lyrics per track in the given method.

    :param name: Attribute on OpenSonicProvider to inspect.
    """
    try:
        src = inspect.getsource(_unwrapped(getattr(_provider_cls(), name)))
    except Exception:
        # no source -> assume not fixed; our equivalent patch is safe to apply anyway
        return False
    return "get_track_lyrics" not in src


def is_applied(name: str = "get_playlist_tracks") -> bool:
    """
    True if our fast replacement for the given method is currently installed.

    :param name: Attribute on OpenSonicProvider to check.
    """
    try:
        replacement = dict((n, r) for n, r, _ in _PATCHES)[name]
        return getattr(_provider_cls(), name) is replacement
    except Exception:
        return False


def apply(logger: Logger) -> bool:
    """
    Install the fast replacements on OpenSonicProvider, skipping any MA already fixed.

    :param logger: Logger for one line per patch recording what happened.
    :returns: True if at least one patch was installed.
    """
    try:
        cls = _provider_cls()
    except Exception:
        logger.debug("subsonic patch: opensubsonic not present, nothing to do")
        return False

    installed = 0
    for name, replacement, description in _PATCHES:
        if getattr(cls, name, None) is replacement:
            continue  # already installed by us
        if already_fixed(name):
            logger.info("subsonic patch: MA already fixed %s, skipping", name)
            continue
        _ORIGINALS[name] = getattr(cls, name)
        setattr(cls, name, replacement)
        logger.info("subsonic patch: applied %s (%s)", name, description)
        installed += 1
    return installed > 0


def restore(logger: Logger) -> None:
    """
    Put back any original methods we replaced.

    :param logger: Logger for a line per restored method.
    """
    if not _ORIGINALS:
        return
    try:
        cls = _provider_cls()
    except Exception:
        logger.debug("subsonic patch: could not restore, provider gone")
        _ORIGINALS.clear()
        return
    for name, original in _ORIGINALS.items():
        setattr(cls, name, original)
        logger.info("subsonic patch: restored original %s", name)
    _ORIGINALS.clear()
