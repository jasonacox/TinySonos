"""
Tests for the playback monitor: what happens on the speaker, seen through the
running controller and monitor threads.
"""

import time

import pytest

from src.commands import Command, CommandType
from src.controller import PlaybackController
from tests.mock_sonos import MockSonos

POLL = 0.02
SETTLE = POLL * 15  # Long enough for several confirmed song ends


def wait_for(condition, timeout=5):
    """Wait until condition() is true; fail the test if it never is."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(POLL / 4)


class SlowSonos(MockSonos):
    """Speaker that takes a while to stop and to start a new stream"""
    delay = 0

    def stop(self):
        time.sleep(self.delay)
        super().stop()

    def play_uri(self, uri):
        time.sleep(self.delay)
        super().play_uri(uri)


@pytest.fixture
def sonos():
    return SlowSonos(song_duration=None)


@pytest.fixture
def controller(sonos):
    album = {'title': 'Album', 'tracks': {
        '1': {'song': 'Album song', 'key': 'k', 'path': ['/album.mp3']}}}
    ctrl = PlaybackController(sonos, {'1': album}, {}, "test", 1, "/test")
    ctrl.POLL_INTERVAL = POLL
    ctrl.start()
    yield ctrl
    ctrl.stop()
    ctrl.monitor_thread.join(timeout=5)


def send(controller, kind, **data):
    """Run a command and wait until it has been processed."""
    done = []
    controller.command_queue.put(Command(kind, data=data, callback=lambda: done.append(1)))
    wait_for(lambda: done)


def play(controller, sonos, titles):
    """Queue songs, start the first, and wait until the monitor has seen it playing."""
    send(controller, CommandType.ADD_SONGS,
         songs=[{'title': t, 'path': f'http://test/{t} x.mp3'} for t in titles])
    seen_poll(sonos)


def seen_poll(sonos, polls=3):
    start = sonos.get_call_count('get_current_transport_info')
    wait_for(lambda: sonos.get_call_count('get_current_transport_info') >= start + polls)


def title(controller):
    return controller.get_playing().get('title')


def test_song_end_plays_next(controller, sonos):
    play(controller, sonos, 'AB')
    sonos.state = "STOPPED"
    wait_for(lambda: title(controller) == 'B')


def test_transitioning_does_not_skip(controller, sonos):
    play(controller, sonos, 'AB')
    sonos.state = "TRANSITIONING"
    time.sleep(SETTLE)
    assert title(controller) == 'A'


def test_next_with_slow_speaker_plays_every_song(controller, sonos):
    """Polls made while Sonos switches songs must not end the new song"""
    play(controller, sonos, 'ABCD')
    sonos.delay = POLL * 10
    send(controller, CommandType.NEXT)
    time.sleep(SETTLE)
    assert title(controller) == 'B'
    assert sonos.get_call_count('play_uri') == 2


def test_external_pause_and_resume_update_state(controller, sonos):
    play(controller, sonos, 'AB')
    states = []
    controller.on_state_changed = lambda data: states.append(data['state'])

    sonos.state = "PAUSED_PLAYBACK"
    wait_for(lambda: controller.state == "PAUSED")
    seen_poll(sonos)
    sonos.state = "PLAYING"
    wait_for(lambda: controller.state == "PLAYING")
    seen_poll(sonos)

    assert states == ["PAUSED", "PLAYING"]
    assert title(controller) == 'A'


def test_resume_matches_differently_encoded_uri(controller, sonos):
    play(controller, sonos, 'A')
    sonos.current_uri = 'http://test/A%20x.mp3'
    sonos.state = "PAUSED_PLAYBACK"
    wait_for(lambda: controller.state == "PAUSED")


def test_external_source_after_pause_is_left_alone(controller, sonos):
    """Pause TinySonos, play Spotify, Spotify ends: our queue must stay paused"""
    play(controller, sonos, 'AB')
    send(controller, CommandType.PAUSE)
    seen_poll(sonos)
    sonos.current_uri = 'x-sonos-spotify:other'
    sonos.state = "PLAYING"
    seen_poll(sonos)
    assert controller.state == "PAUSED"
    sonos.state = "STOPPED"
    time.sleep(SETTLE)
    assert controller.state == "PAUSED"
    assert sonos.get_call_count('play_uri') == 1


def test_switching_to_zone_paused_on_other_source_plays_next(controller, sonos):
    """An idle zone often reports PAUSED_PLAYBACK; that is not a pause of our song"""
    play(controller, sonos, 'AB')
    other = MockSonos(song_duration=None)
    other.state, other.current_uri = "PAUSED_PLAYBACK", 'x-sonos-spotify:other'
    controller.sonos = other
    wait_for(lambda: title(controller) == 'B')
    assert other.state == "PLAYING"


def test_album_added_after_last_song_ends_starts_playing(controller, sonos):
    play(controller, sonos, 'A')
    sonos.state = "STOPPED"
    wait_for(lambda: controller.state == "STOPPED")
    assert controller.get_playing() == {}

    send(controller, CommandType.ADD_ALBUM, album_id='1')
    assert title(controller) == 'Album song'
    assert sonos.state == "PLAYING"


def test_external_source_untouched_when_nothing_queued(controller, sonos):
    sonos.state = "PLAYING"
    time.sleep(SETTLE)
    assert sonos.call_log == []


@pytest.mark.parametrize('stopped', ["STOPPED", "NO_MEDIA_PRESENT"])
def test_song_that_never_starts_is_skipped(controller, sonos, stopped):
    """An unplayable file must not leave the jukebox silent"""
    play(controller, sonos, 'ABC')
    real_play_uri = sonos.play_uri

    def play_uri(uri):
        real_play_uri(uri)
        if '/B' in uri:
            sonos.state = stopped
    sonos.play_uri = play_uri
    send(controller, CommandType.NEXT)
    assert title(controller) == 'B'
    wait_for(lambda: title(controller) == 'C')


def test_resume_survives_a_busy_command_queue(controller, sonos):
    """Pause and resume seen before the controller has processed either"""
    play(controller, sonos, 'A')
    controller.command_queue.put(Command(CommandType.VOLUME_UP, callback=lambda: time.sleep(SETTLE)))
    sonos.state = "PAUSED_PLAYBACK"
    seen_poll(sonos)
    sonos.state = "PLAYING"
    seen_poll(sonos)
    send(controller, CommandType.VOLUME_UP)
    assert controller.state == "PLAYING"


@pytest.mark.parametrize('command', [CommandType.PREV, CommandType.PLAY])
def test_last_song_can_be_replayed(controller, sonos, command):
    play(controller, sonos, 'A')
    sonos.state = "STOPPED"
    wait_for(lambda: not controller.playing)
    send(controller, command)
    assert title(controller) == 'A'
    assert controller.state == sonos.state == "PLAYING"


def test_queued_songs_take_over_external_source(controller, sonos):
    sonos.state = "PLAYING"
    controller.state = "PLAYING"
    controller.musicqueue.append({'title': 'A', 'path': 'http://test/A'})
    wait_for(lambda: title(controller) == 'A')
    assert sonos.current_uri == 'http://test/A'
