"""
Tests for the playback monitor: what happens on the speaker, seen through the
running controller and monitor threads.
"""

import time

import pytest
import requests
from soco.exceptions import SoCoSlaveException, SoCoUPnPException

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


class FlakySonos(MockSonos):
    """Speaker that can be slow, fail on every call, or refuse to play songs"""
    delay = 0
    error = None  # Raised by every call
    play_error = None  # Raised by play_uri
    dead_stream = False  # Accepts songs but never plays them

    def check(self):
        if self.error:
            raise self.error

    def stop(self):
        self.check()
        time.sleep(self.delay)
        super().stop()

    def pause(self):
        self.check()
        super().pause()

    def get_current_transport_info(self):
        self.check()
        return super().get_current_transport_info()

    def play_uri(self, uri):
        self.check()
        if self.play_error:
            raise self.play_error
        time.sleep(self.delay)
        super().play_uri(uri)
        if self.dead_stream:
            self.state = "STOPPED"


@pytest.fixture
def sonos():
    return FlakySonos(song_duration=None)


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


UNREACHABLE = requests.exceptions.ConnectTimeout("no answer")
REJECTED = SoCoUPnPException("Resource not found", "716", "")


def queued(controller):
    return [song['title'] for song in controller.get_queue()]


@pytest.mark.parametrize('repeat', [False, True])
def test_queue_survives_unreachable_speaker(controller, sonos, repeat):
    """The queue is kept, and playback continues when the speaker is back"""
    controller.repeat = repeat
    play(controller, sonos, 'ABC')
    sonos.error = UNREACHABLE
    send(controller, CommandType.NEXT)
    time.sleep(SETTLE)
    assert queued(controller) == (['B', 'C', 'A'] if repeat else ['B', 'C'])
    assert controller.get_playing() == {}

    sonos.error = None
    wait_for(lambda: title(controller) == 'B')
    assert queued(controller) == (['C', 'A', 'B'] if repeat else ['C'])


def test_songs_added_while_unreachable_play_later(controller, sonos):
    sonos.error = UNREACHABLE
    send(controller, CommandType.ADD_ALBUM, album_id='1')
    assert queued(controller) == ['Album song']
    sonos.error = None
    wait_for(lambda: title(controller) == 'Album song')


@pytest.mark.parametrize('command, state', [(CommandType.STOP, "STOPPED"),
                                            (CommandType.PAUSE, "PAUSED")])
def test_stop_while_unreachable_is_respected(controller, sonos, command, state):
    play(controller, sonos, 'ABC')
    sonos.error = UNREACHABLE
    send(controller, CommandType.NEXT)
    send(controller, command)
    sonos.error = None
    sonos.state = "STOPPED"
    time.sleep(SETTLE)
    assert controller.state == state
    assert queued(controller) == ['B', 'C']

    send(controller, CommandType.PLAY)
    assert title(controller) == 'B'


@pytest.mark.parametrize('repeat', [False, True])
@pytest.mark.parametrize('failure', [{'play_error': REJECTED}, {'dead_stream': True}])
def test_queue_is_kept_when_no_song_plays(controller, sonos, failure, repeat):
    """E.g. Sonos cannot reach the media server: stop instead of using up the queue"""
    controller.repeat = repeat
    play(controller, sonos, 'ABCDEF')
    vars(sonos).update(failure)
    send(controller, CommandType.NEXT)
    wait_for(lambda: controller.state == "STOPPED")
    expected = ['B', 'C', 'D', 'E', 'F'] + (['A'] if repeat else [])
    assert queued(controller) == expected
    assert controller.get_playing() == {}

    vars(sonos).update({name: None for name in failure})
    send(controller, CommandType.PLAY)
    assert title(controller) == 'B'
    assert controller.state == "PLAYING"


def test_rejected_song_is_skipped(controller, sonos):
    play(controller, sonos, 'ABC')
    real_play_uri = sonos.play_uri

    def play_uri(uri):
        if '/B' in uri:
            raise REJECTED
        real_play_uri(uri)
    sonos.play_uri = play_uri
    send(controller, CommandType.NEXT)
    assert title(controller) == 'C'
    assert queued(controller) == []


def test_adding_songs_works_after_last_song_fails(controller, sonos):
    play(controller, sonos, 'AB')
    sonos.play_error = REJECTED
    send(controller, CommandType.NEXT)
    assert (controller.state, queued(controller)) == ("STOPPED", ['B'])
    sonos.play_error = None
    play(controller, sonos, 'C')
    assert title(controller) == 'B'
    assert queued(controller) == ['C']


def test_failures_must_be_in_a_row(controller, sonos):
    """Songs that play in between reset the count"""
    play(controller, sonos, 'AbCdEfG')
    real_play_uri = sonos.play_uri

    def play_uri(uri):
        if uri.split('/')[-1][0].islower():
            raise REJECTED
        real_play_uri(uri)
    sonos.play_uri = play_uri
    for expected in 'CEG':
        seen_poll(sonos)
        sonos.state = "STOPPED"
        wait_for(lambda: title(controller) == expected)


def test_queue_is_kept_when_speaker_joins_another_group(controller, sonos):
    play(controller, sonos, 'ABC')
    sonos.play_error = SoCoSlaveException("not the coordinator")
    send(controller, CommandType.NEXT)
    time.sleep(SETTLE)
    assert controller.state == "STOPPED"
    assert queued(controller) == ['B', 'C']


@pytest.mark.parametrize('titles', ['A', 'AB', 'ABC'])
@pytest.mark.parametrize('repeat', [False, True])
@pytest.mark.parametrize('failure', [{'play_error': REJECTED}, {'dead_stream': True}])
def test_short_queue_is_kept_without_duplicates(controller, sonos, failure, repeat, titles):
    controller.repeat = repeat
    vars(sonos).update(failure)
    send(controller, CommandType.ADD_SONGS,
         songs=[{'title': t, 'path': f'http://test/{t}'} for t in titles])
    wait_for(lambda: controller.state == "STOPPED" and not controller.playing)
    assert sorted(queued(controller)) == list(titles)


def test_cleared_songs_do_not_come_back(controller, sonos):
    sonos.dead_stream = True
    play(controller, sonos, 'AB')
    wait_for(lambda: title(controller) == 'B')
    send(controller, CommandType.CLEAR_QUEUE)
    send(controller, CommandType.ADD_SONGS,
         songs=[{'title': t, 'path': f'http://test/{t}'} for t in 'XYZ'])
    wait_for(lambda: controller.state == "STOPPED")
    assert 'A' not in queued(controller)
    assert sorted(queued(controller))[-3:] == ['X', 'Y', 'Z']


@pytest.mark.parametrize('error', [requests.exceptions.ReadTimeout("slow"),
                                   requests.exceptions.HTTPError("503")])
def test_song_that_errors_does_not_block_the_queue(controller, sonos, error):
    """The speaker answers, so this is about the song and must not be retried forever"""
    play(controller, sonos, 'ABC')
    real_play_uri = sonos.play_uri

    def play_uri(uri):
        if '/B' in uri:
            raise error
        real_play_uri(uri)
    sonos.play_uri = play_uri
    send(controller, CommandType.NEXT)
    assert title(controller) == 'C'


@pytest.mark.parametrize('command', [CommandType.PAUSE, CommandType.STOP])
def test_failed_command_keeps_state_while_a_song_plays(controller, sonos, command):
    """A network blip during Pause or Stop leaves the song playing, so the next one must follow"""
    play(controller, sonos, 'AB')
    sonos.error = UNREACHABLE
    send(controller, command)
    sonos.error = None
    assert controller.state == "PLAYING"
    seen_poll(sonos)
    sonos.state = "STOPPED"
    wait_for(lambda: title(controller) == 'B')


def test_pause_just_after_recovery_is_respected(controller, sonos):
    """Real speakers refuse to pause when nothing plays"""
    controller.playing, controller.state = {}, "PLAYING"
    sonos.pause = lambda: (_ for _ in ()).throw(SoCoUPnPException("Transition", "701", ""))
    controller._handle_pause()
    assert controller.state == "PAUSED"


def test_play_that_starts_the_queue_reports_state(controller, sonos):
    states = []
    controller.musicqueue.append({'title': 'A', 'path': 'http://test/A'})
    controller.on_state_changed = lambda data: states.append(data['state'])
    send(controller, CommandType.PLAY)
    assert states == ["PLAYING"]
