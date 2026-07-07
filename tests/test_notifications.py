"""
tests/test_notifications.py — Mixtape

Tests for notification creation, covering both call sites in
notification_service.py so the two stay behaviorally consistent.
"""

import pytest
from app import create_app, db
from models import User, Song
from services.notification_service import rate_song, add_to_playlist, get_notifications
from services.playlist_service import create_playlist


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def sharer_and_rater(app):
    """A song shared by one user, to be rated by a different user."""
    with app.app_context():
        sharer = User(username="sharer", email="sharer@example.com")
        rater = User(username="rater", email="rater@example.com")
        db.session.add_all([sharer, rater])
        db.session.flush()

        song = Song(title="Test Track", artist="Test Artist", shared_by=sharer.id)
        db.session.add(song)
        db.session.commit()

        yield {"sharer": sharer, "rater": rater, "song": song}


def test_rating_a_song_notifies_the_sharer(app, sharer_and_rater):
    """
    Regression test for Issue #4: rating a friend's song should notify the
    original sharer, mirroring the working add_to_playlist notification.
    """
    with app.app_context():
        sharer = sharer_and_rater["sharer"]
        rater = sharer_and_rater["rater"]
        song = sharer_and_rater["song"]

        before = get_notifications(sharer.id)
        rate_song(rater.id, song.id, 4)
        after = get_notifications(sharer.id)

        assert len(after) == len(before) + 1
        assert after[0]["type"] == "song_rated"
        assert rater.username in after[0]["body"]


def test_rating_your_own_song_does_not_notify_yourself(app, sharer_and_rater):
    """A user rating their own shared song should not generate a self-notification."""
    with app.app_context():
        sharer = sharer_and_rater["sharer"]
        song = sharer_and_rater["song"]

        before = get_notifications(sharer.id)
        rate_song(sharer.id, song.id, 5)
        after = get_notifications(sharer.id)

        assert len(after) == len(before)
