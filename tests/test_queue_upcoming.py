"""A next track that changes after the queue was published."""
import pytest

pytest.importorskip("aiohttp")

from ma_provider import core, queue_api  # noqa: E402


def sub(song_id):
    return {"source": "subsonic", "id": song_id, "title": song_id, "duration": 100}


@pytest.fixture(autouse=True)
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(queue_api, "_path", lambda token: tmp_path / f"{token}.json")
    monkeypatch.setattr(queue_api, "_evict", lambda: None)


def ids(token):
    return [s["id"] for s in queue_api.resolve(token)]


def test_a_changed_next_track_takes_the_old_ones_place():
    token = queue_api.publish([sub("a")])["token"]
    queue_api.replace_upcoming(token, [sub("b")])
    queue_api.replace_upcoming(token, [sub("c")])
    assert ids(token) == ["a", "c"]


def test_a_track_alexa_already_holds_is_kept():
    token = queue_api.publish([sub("a"), sub("b")])["token"]
    core._note_served(f"ext:{token}", 1, {"shuffle": False})
    queue_api.replace_upcoming(token, [sub("c")])
    assert ids(token) == ["a", "b", "c"]


def test_publishing_the_same_list_again_starts_from_the_top():
    token = queue_api.publish([sub("a")])["token"]
    queue_api.note_served(token, 3)
    assert queue_api.publish([sub("a")])["token"] == token
    assert queue_api.served_index(token) == 0


def test_a_shuffled_queue_is_not_cut():
    token = queue_api.publish([sub("a"), sub("b")])["token"]
    core._note_served(f"ext:{token}", 1, {"shuffle": True})
    assert queue_api.replace_upcoming(token, [sub("c")]) is None
    assert ids(token) == ["a", "b"]
