"""Resolving a catalog content id to playable tracks out of Music Assistant.

The Subsonic resolver in `core.resolve_tracks` turns a content id such as
``al:1234`` into Navidrome song records the bridge streams straight through.
This is its Music Assistant twin: given the same kind of content id, but one
whose native id is a Music Assistant *library* id (marked with
``stream_ref.MA_ID_PREFIX``), it returns records shaped exactly like the
Subsonic ones except that the audio is named by an MA reference (`ma_ref`)
rather than a Subsonic song id. `core.build_item` already knows both shapes:
an `ma_ref` streams through the `/ma_alexa_stream/<ref>.mp3` route, so a queue
resolved here plays from whatever provider MA has the track on (Plex, Tidal,
Spotify, a local folder), not only the Subsonic server.

Everything here runs in the bridge's worker thread, the same as the Subsonic
resolver, so each Music Assistant controller coroutine is bounced onto MA's
event loop with `run_coroutine_threadsafe`. `resolve_tracks` caches per content
id, so the bounce happens once per queue rather than once per track.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from typing import TYPE_CHECKING, Any

from .stream_ref import MA_ID_PREFIX, encode_ref, is_live

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

logger = logging.getLogger(__name__)

# A queue is re-derived from its content id on every GetNextItem, and again
# after a cache eviction or a restart, so any pool has to be reproducible from
# the content id alone -- the item id Alexa echoes back is a play-order index,
# and an index has to name the same track every time. The play order a listener
# hears is a separate shuffle applied on top, per queue, by `queuestate`.
#
# Favorites and per-genre pools take a bounded, deterministically ordered slice
# (`order_by="sort_name"`). The whole-library shuffle instead draws a seeded
# random slice sized to a target playtime, so "shuffle my library" plays a
# different part of the collection each time it is asked -- see `library_sample`.
LIBRARY_SAMPLE = 200
FAVORITES_LIMIT = 500
# Roughly how much playtime a whole-library shuffle queues before it repeats.
LIBRARY_TARGET_SECONDS = 24 * 3600
# The library table `library_sample` reads ids and lengths from. Hardcoded
# rather than imported from music_assistant.constants so this module still loads
# in the standalone deployment, which has no music_assistant on the path.
LIBRARY_TABLE = "tracks"


def is_ma_native(ident: str) -> bool:
    """Whether a content id's native part names a Music Assistant library item."""
    return ident.startswith(MA_ID_PREFIX)


def library_id(ident: str) -> str:
    """The bare library id behind a marked native id (``ma-1234`` -> ``1234``)."""
    return ident[len(MA_ID_PREFIX):] if ident.startswith(MA_ID_PREFIX) else ident


def streamable_uri(track: Any, mass: Any = None) -> str:
    """
    A provider uri for a track that the stream route can actually resolve.

    A library item's own uri is ``library://track/<id>``, and "library" is not a
    streaming provider: the route decodes a ref to ``get_provider(<id>)`` and a
    library uri has nowhere to resolve. So a real provider mapping is chosen
    instead -- highest quality first, only ones marked available, and (when a
    live MA is supplied) only providers that are actually loaded -- exactly as MA
    picks a version to play. Falls back to the item's own uri when it already
    names a provider (a playlist track comes straight from its provider), and to
    empty when nothing is streamable, which makes the caller drop the track.
    """
    mappings = getattr(track, "provider_mappings", None) or ()
    for m in sorted(mappings, key=lambda x: getattr(x, "quality", 0) or 0,
                    reverse=True):
        if not getattr(m, "available", False):
            continue
        instance = getattr(m, "provider_instance", "") or getattr(m, "provider_domain", "")
        item_id = getattr(m, "item_id", "")
        if not instance or not item_id:
            continue
        if mass is not None and mass.get_provider(instance) is None:
            continue
        return f"{instance}://track/{item_id}"

    uri = getattr(track, "uri", "") or ""
    if uri and "://" in uri and not uri.startswith("library://"):
        return uri
    return ""


def song_from_track(track: Any, mass: Any = None) -> dict | None:
    """
    Map a Music Assistant track to the song record `core.build_item` expects.

    Returns None for a track with no streamable provider uri, which cannot be
    referenced and so cannot be played; the caller drops it.
    """
    uri = streamable_uri(track, mass)
    if not uri:
        return None

    ref = encode_ref(uri)
    artists = getattr(track, "artists", None) or ()
    album = getattr(track, "album", None)
    duration = getattr(track, "duration", 0) or 0

    song: dict[str, Any] = {
        # Only ever used for the Item's stream element id and to filter empty
        # records; the ma_ref is what actually names the audio. The uri is a
        # stable unique string, which is all this has to be.
        "id": uri,
        "ma_ref": ref,
        "title": getattr(track, "name", "") or uri,
        "artist": ", ".join(
            a.name for a in artists if getattr(a, "name", "")
        ),
        "album": getattr(album, "name", "") or "",
        # A station has no length; a track carries its own. is_live reads this
        # off the reference so an endless MA stream is never given a progress bar.
        "duration": 0 if is_live(ref) else int(duration or 0),
    }

    # The first credited artist, marked, so a continuation (radio or artist
    # after-content) can seed from an MA track. Without it the seed carries no
    # artistId and `core.continuation_content` falls back to a whole-library
    # shuffle. The marker routes `rad:`/`ar:` back through MA, and the id is the
    # same library artist db id `catalog_sync.artist_ref` keys the station and
    # artist entities on, so a station reached this way resolves to itself.
    first = artists[0] if artists else None
    if first is not None and getattr(first, "item_id", None) is not None:
        song["artistId"] = f"{MA_ID_PREFIX}{first.item_id}"

    # Album art. A streaming service's own CDN url is public and passes straight
    # through. Anything else -- a Subsonic cover on the tailnet, a local file --
    # Amazon cannot reach, so its stable imageproxy id is carried instead and the
    # bridge proxies the bytes (core.serve_maart). Either way Alexa gets a cover
    # rather than the fallback icon. compute_image_id is thread-safe and also
    # registers the id so the proxy can resolve it back.
    image = getattr(track, "image", None)
    if image is not None and getattr(image, "path", ""):
        if getattr(image, "remotely_accessible", False):
            song["art_url"] = image.path
        elif mass is not None and getattr(image, "provider", ""):
            with contextlib.suppress(Exception):
                song["art_id"] = mass.metadata.compute_image_id(
                    image.provider, image.path)

    return song


def resolve(kind: str, ident: str, mass: MusicAssistant,
            loop: asyncio.AbstractEventLoop) -> list[dict]:
    """
    Resolve a marked catalog content id to MA song records.

    :param kind: The short content-id kind (``ar``/``al``/``tr``/``pl``/``gen``).
    :param ident: The native id, still carrying the ``ma-`` marker.
    :param mass: The running Music Assistant instance.
    :param loop: MA's event loop; controller calls are bounced onto it.
    """
    db_id = library_id(ident)

    def gather(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    try:
        tracks = _fetch(kind, db_id, mass, gather)
    except Exception:
        logger.exception("MA resolve failed for %s:%s", kind, ident)
        return []

    songs = [song_from_track(t, mass) for t in tracks if t]
    return [s for s in songs if s]


_DESCRIBE_CONTROLLERS = {
    "ar": "artists", "al": "albums", "tr": "tracks",
    "pl": "playlists", "gen": "genres",
}


def describe(prefix: str, db_id: str, mass: MusicAssistant,
             loop: asyncio.AbstractEventLoop) -> tuple[str | None, str | None]:
    """
    The real display name for a marked catalog entity, from MA's library.

    Without this a content id resolves to its bare library id ("ma-59"), which is
    what Alexa then announces and shows as the source. Art is not returned here:
    an MA item has no public cover url Amazon can fetch, so the caller keeps its
    own fallback until the bridge can proxy the image.
    """
    attr = _DESCRIBE_CONTROLLERS.get(prefix)
    if attr is None:
        return None, None
    controller = getattr(mass.music, attr, None)
    if controller is None:
        return None, None
    try:
        item = asyncio.run_coroutine_threadsafe(
            controller.get_library_item(db_id), loop).result()
    except Exception:
        logger.exception("MA describe failed for %s:%s", prefix, db_id)
        return None, None
    return (getattr(item, "name", None) or None), None


def favorites(mass: MusicAssistant,
              loop: asyncio.AbstractEventLoop) -> list[dict]:
    """The library's favorited tracks, for the `star` intent in MA mode."""
    return _library(mass, loop, favorite=True, limit=FAVORITES_LIMIT)


def library_sample(mass: MusicAssistant,
                   loop: asyncio.AbstractEventLoop,
                   *, seed: str = "") -> list[dict]:
    """A seeded random slice of the whole library, ~LIBRARY_TARGET_SECONDS long.

    Random rather than the alphabetical head, so each "shuffle my library" plays
    a different part of the collection. Deterministic in `seed`, which rides in
    the content id (one is minted per request): the queue is re-derived from
    that id on every GetNextItem, so re-deriving after a cache eviction or a
    restart has to rebuild the identical pool, or the play-order index the id
    carries would name a different track.
    """
    def gather(coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    # (id, length) for the whole library, cheaply: the slim summary row carries
    # a per-track subquery for provider mappings, artists and album, and all this
    # needs to size and sample the pool is the id and the duration. Ordered by id
    # so the seeded sample over the list is stable across reads.
    try:
        rows = gather(mass.music.database.get_rows_from_query(
            f"SELECT item_id, duration FROM {LIBRARY_TABLE} ORDER BY item_id",
            {}, limit=10_000_000))
    except Exception:
        logger.exception("MA library id read failed")
        return []
    catalogue = [(str(r["item_id"]), int(r["duration"] or 0)) for r in rows]
    if not catalogue:
        return []

    # Shuffle by the seed, then take from the front until the target playtime is
    # reached, so the pool averages the target however long its tracks run. A
    # track with no stored length counts as the library average, so it can still
    # enter the pool without ending the walk early on a zero.
    lengths = [d for _, d in catalogue if d > 0]
    average = (sum(lengths) // len(lengths)) if lengths else 1
    shuffled = list(catalogue)
    random.Random(seed).shuffle(shuffled)
    picked: list[str] = []
    total = 0
    for item_id, duration in shuffled:
        picked.append(item_id)
        total += duration or average
        if total >= LIBRARY_TARGET_SECONDS:
            break

    # Full records for just those ids, in one query: song_from_track needs the
    # provider mappings the slim row omits. The ids are Music Assistant's own
    # integer keys, read out of its database a few lines up, so the IN list is
    # built straight from them.
    ids = ",".join(picked)
    try:
        tracks = gather(mass.music.tracks.library_items(
            favorite=None, summary=False, limit=len(picked),
            extra_query_parts=[f"{LIBRARY_TABLE}.item_id IN ({ids})"]))
    except Exception:
        logger.exception("MA library sample fetch failed")
        return []
    songs = [song_from_track(t, mass) for t in tracks if t]
    return [s for s in songs if s]


# --- private ----------------------------------------------------------------


def _fetch(kind: str, db_id: str, mass: MusicAssistant, gather) -> list:
    if kind == "tr":
        return [gather(mass.music.tracks.get_library_item(db_id))]
    if kind == "al":
        return gather(mass.music.albums.tracks(db_id, "library"))
    if kind == "ar":
        return gather(mass.music.artists.tracks(db_id, "library"))
    if kind == "pl":
        return gather(_playlist_tracks(mass, db_id))
    if kind == "gen":
        return gather(mass.music.tracks.library_items(
            genre=[int(db_id)], summary=False, limit=LIBRARY_SAMPLE))
    return []


async def _playlist_tracks(mass: MusicAssistant, db_id: str) -> list:
    # playlists.tracks is an async generator (playlist tracks are not stored in
    # the db, they are streamed from the provider), so it is drained here into
    # the flat list every other kind already returns.
    out = []
    async for track in mass.music.playlists.tracks(db_id, "library"):
        out.append(track)
    return out


def _library(mass: MusicAssistant, loop: asyncio.AbstractEventLoop,
             *, favorite: bool | None, limit: int) -> list[dict]:
    def gather(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    try:
        # A stable order (the default sort_name), not random: the queue is
        # re-derived per GetNextItem, so a random read would reshuffle
        # mid-playback. The listener's shuffle is applied over this by queuestate.
        tracks = gather(mass.music.tracks.library_items(
            favorite=favorite, summary=False, limit=limit, order_by="sort_name"))
    except Exception:
        logger.exception("MA library read failed (favorite=%s)", favorite)
        return []

    songs = [song_from_track(t, mass) for t in tracks if t]
    return [s for s in songs if s]
