"""
Tests for TrackEndDetector: songs must not be cut off by transport blips.
"""

from src.controller import TrackEndDetector


def feed(detector, states):
    """Feed states in order and return the list of update() results."""
    return [detector.update(s) for s in states]


class TestTrackEndDetector:
    """A song ends only on a sustained STOPPED after PLAYING"""

    def test_sustained_stop_ends_song_once(self):
        d = TrackEndDetector(confirm_polls=3)
        results = feed(d, ["PLAYING", "STOPPED", "STOPPED", "STOPPED", "STOPPED"])
        assert results == [False, False, False, True, False]

    def test_transitioning_blip_does_not_end_song(self):
        d = TrackEndDetector(confirm_polls=3)
        results = feed(d, ["PLAYING", "TRANSITIONING", "TRANSITIONING", "PLAYING"])
        assert not any(results)

    def test_short_stopped_blip_does_not_end_song(self):
        d = TrackEndDetector(confirm_polls=3)
        results = feed(d, ["PLAYING", "STOPPED", "STOPPED", "PLAYING", "STOPPED", "PLAYING"])
        assert not any(results)

    def test_external_pause_does_not_skip(self):
        d = TrackEndDetector(confirm_polls=3)
        results = feed(d, ["PLAYING", "PAUSED_PLAYBACK", "PAUSED_PLAYBACK", "PLAYING"])
        assert not any(results)

    def test_stop_after_external_pause_does_not_skip(self):
        d = TrackEndDetector(confirm_polls=3)
        results = feed(d, ["PLAYING", "PAUSED_PLAYBACK", "STOPPED", "STOPPED", "STOPPED"])
        assert not any(results)

    def test_transitioning_inside_stop_still_ends_song(self):
        d = TrackEndDetector(confirm_polls=3)
        results = feed(d, ["PLAYING", "STOPPED", "TRANSITIONING", "STOPPED", "STOPPED"])
        assert results[-1] is True

    def test_next_song_can_end_too(self):
        d = TrackEndDetector(confirm_polls=2)
        results = feed(d, ["PLAYING", "STOPPED", "STOPPED",
                           "TRANSITIONING", "PLAYING", "STOPPED", "STOPPED"])
        assert results.count(True) == 2
