"""Tests for the in-process OpenSubsonic playlist patch machinery.

The fast replacement's own behaviour (one getPlaylist call, no per-track album or
lyrics fetch) is identical to, and covered by, the upstream change's test. What is
exercised here is the patch machinery that is unique to Music Assistant: applying,
restoring, idempotency, and the self-disabling detection of an already-fixed MA.
"""

from __future__ import annotations

import logging

import pytest

from ma_provider import subsonic_patch

_LOG = logging.getLogger("test.subsonic_patch")


class _UnfixedProvider:
    """Stands in for an MA that still fetches lyrics per track."""

    # Each references get_track_lyrics, the string already_fixed() scans the source for.
    async def get_playlist_tracks(self, prov_playlist_id, page=0):
        _ = self.get_track_lyrics
        return []

    async def search(self, search_query, media_types, limit=20):
        _ = self.get_track_lyrics
        return []

    async def get_artist_toptracks(self, prov_artist_id):
        _ = self.get_track_lyrics
        return []


class _FixedProvider:
    """Stands in for an MA that already carries the upstream fix."""

    async def get_playlist_tracks(self, prov_playlist_id, page=0):
        return []

    async def search(self, search_query, media_types, limit=20):
        return []

    async def get_artist_toptracks(self, prov_artist_id):
        return []


class _PartlyFixedProvider(_FixedProvider):
    """Stands in for an MA where only search still fetches lyrics."""

    async def search(self, search_query, media_types, limit=20):
        _ = self.get_track_lyrics
        return []


PATCHED = [name for name, _replacement, _why in subsonic_patch._PATCHES]


def _methods(cls: type) -> dict[str, object]:
    return {name: getattr(cls, name) for name in PATCHED}


@pytest.fixture(autouse=True)
def _isolate_patch_state():
    """Guarantee each test starts and ends with the fakes and module state clean."""
    fakes = (_UnfixedProvider, _FixedProvider, _PartlyFixedProvider)
    saved = {cls: dict(vars(cls)) for cls in fakes}
    subsonic_patch._ORIGINALS.clear()
    yield
    for cls, before in saved.items():
        for name in PATCHED:
            if name in before:
                setattr(cls, name, before[name])
            elif name in vars(cls):
                delattr(cls, name)
    subsonic_patch._ORIGINALS.clear()


def _use(monkeypatch: pytest.MonkeyPatch, cls: type) -> None:
    monkeypatch.setattr(subsonic_patch, "_provider_cls", lambda: cls)


def test_apply_then_restore_round_trips(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _UnfixedProvider)
    originals = _methods(_UnfixedProvider)

    assert subsonic_patch.apply(_LOG) is True
    assert all(subsonic_patch.is_applied(name) for name in PATCHED)

    subsonic_patch.restore(_LOG)
    assert not any(subsonic_patch.is_applied(name) for name in PATCHED)
    assert _methods(_UnfixedProvider) == originals


def test_a_partly_fixed_ma_is_patched_only_where_it_needs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _use(monkeypatch, _PartlyFixedProvider)

    assert subsonic_patch.apply(_LOG) is True
    assert [n for n in PATCHED if subsonic_patch.is_applied(n)] == ["search"]


def test_apply_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _UnfixedProvider)
    assert subsonic_patch.apply(_LOG) is True
    assert subsonic_patch.apply(_LOG) is False  # second call is a no-op
    assert subsonic_patch.is_applied() is True


def test_skips_when_already_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _FixedProvider)
    assert subsonic_patch.already_fixed() is True
    assert subsonic_patch.apply(_LOG) is False
    assert subsonic_patch.is_applied() is False


def test_detects_unfixed(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _UnfixedProvider)
    assert subsonic_patch.already_fixed() is False


def test_restore_without_apply_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    _use(monkeypatch, _UnfixedProvider)
    original = _UnfixedProvider.get_playlist_tracks
    subsonic_patch.restore(_LOG)  # nothing applied
    assert _UnfixedProvider.get_playlist_tracks is original
