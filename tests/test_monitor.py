"""
Tests for the playback monitor: what happens on the speaker, seen through the
running controller and monitor threads.
"""

import time

import pytest
import requests
from soco.exceptions import SoCoUPnPException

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
WRONG_TYPE = SoCoUPnPException("Illegal MIME-Type", "714", "")


def queued(controller):
    return [song['title'] for song in controller.get_queue()]


def offline(sonos, value=True):
    sonos.online, sonos.error = not value, UNREACHABLE if value else None


@pytest.mark.parametrize('repeat', [False, True])
def test_queue_survives_unreachable_speaker(controller, sonos, repeat):
    """The queue is kept, and playback continues when the speaker is back"""
    controller.repeat = repeat
    play(controller, sonos, 'ABC')
    offline(sonos)
    send(controller, CommandType.NEXT)
    time.sleep(SETTLE)
    assert queued(controller) == (['B', 'C', 'A'] if repeat else ['B', 'C'])
    assert controller.get_playing() == {}

    offline(sonos, False)
    wait_for(lambda: title(controller) == 'B')
    assert queued(controller) == (['C', 'A', 'B'] if repeat else ['C'])


def test_songs_added_while_unreachable_play_later(controller, sonos):
    offline(sonos)
    send(controller, CommandType.ADD_ALBUM, album_id='1')
    assert queued(controller) == ['Album song']
    offline(sonos, False)
    wait_for(lambda: title(controller) == 'Album song')


@pytest.mark.parametrize('command, state', [(CommandType.STOP, "STOPPED"),
                                            (CommandType.PAUSE, "PAUSED")])
def test_stop_while_unreachable_is_respected(controller, sonos, command, state):
    play(controller, sonos, 'ABC')
    offline(sonos)
    send(controller, CommandType.NEXT)
    send(controller, command)
    offline(sonos, False)
    sonos.state = "STOPPED"
    time.sleep(SETTLE)
    assert controller.state == state
    assert queued(controller) == ['B', 'C']

    send(controller, CommandType.PLAY)
    assert title(controller) == 'B'


@pytest.mark.parametrize('titles', ['A', 'AB', 'ABCDEF'])
@pytest.mark.parametrize('repeat', [False, True])
@pytest.mark.parametrize('failure', [{'play_error': REJECTED}, {'dead_stream': True}])
def test_unreachable_media_server_is_retried(controller, sonos, failure, repeat, titles):
    """Sonos never asks for the files: keep every song in order and try until it works"""
    controller.MEDIA_RETRY = POLL * 5
    controller.repeat = repeat
    vars(sonos).update(failure)
    send(controller, CommandType.ADD_SONGS,
         songs=[{'title': t, 'path': f'http://test/{t}'} for t in titles])
    wait_for(lambda: not controller.playing and controller.state == "PLAYING")
    assert queued(controller) == list(titles)
    time.sleep(SETTLE * 3)  # Several more tries

    vars(sonos).update({name: None for name in failure})
    wait_for(lambda: sonos.state == "PLAYING" and title(controller))
    if title(controller) != 'A':
        # The server came back after A had failed in this round: A is next
        seen_poll(sonos)
        sonos.state = "STOPPED"
        wait_for(lambda: title(controller) == 'A')


def test_stop_ends_media_retries(controller, sonos):
    controller.MEDIA_RETRY = POLL
    sonos.play_error = REJECTED
    send(controller, CommandType.ADD_SONGS, songs=[{'title': 'A', 'path': 'http://test/A'}])
    send(controller, CommandType.STOP)
    sonos.play_error = None
    time.sleep(SETTLE)
    assert (controller.state, queued(controller)) == ("STOPPED", ['A'])


@pytest.mark.parametrize('repeat', [False, True])
@pytest.mark.parametrize('kind', ['rejected', 'dead', 'wrong type'])
def test_bad_files_are_skipped(controller, sonos, kind, repeat, tmp_path):
    """Any number of files that Sonos fetched but cannot play, also at the end of the queue"""
    (tmp_path / 'song.mp3').touch()
    controller.mediapath = str(tmp_path)
    controller.repeat = repeat
    real_play_uri = sonos.play_uri

    def play_uri(uri):
        if uri.split('/')[-1][0].islower():
            if kind == 'wrong type':
                raise WRONG_TYPE
            controller.note_media_request('/' + uri.split('/')[-1])
            if kind == 'rejected':
                raise REJECTED
            real_play_uri(uri)
            sonos.state = "STOPPED"
        else:
            real_play_uri(uri)
    sonos.play_uri = play_uri
    play(controller, sonos, 'AbcdeFg')
    sonos.state = "STOPPED"
    wait_for(lambda: title(controller) == 'F', timeout=10)
    seen_poll(sonos)
    sonos.state = "STOPPED"
    if repeat:
        wait_for(lambda: title(controller) == 'A')
        assert queued(controller) == ['F', 'A']
    else:
        wait_for(lambda: controller.state == "STOPPED")
        assert queued(controller) == []


def test_unmounted_library_is_not_a_bad_file(controller, sonos, tmp_path):
    """The media server answers, but the share behind it is gone"""
    controller.mediapath = str(tmp_path)
    real_play_uri = sonos.play_uri

    def play_uri(uri):
        controller.note_media_request('/' + uri.split('/')[-1])
        raise REJECTED
    sonos.play_uri = play_uri
    controller.MEDIA_RETRY = POLL * 5
    send(controller, CommandType.ADD_SONGS, songs=[{'title': 'A', 'path': 'http://test/A'}])
    time.sleep(SETTLE)
    assert queued(controller) == ['A']
    sonos.play_uri = real_play_uri
    wait_for(lambda: title(controller) == 'A')


def test_cleared_songs_do_not_come_back(controller, sonos):
    sonos.dead_stream = True
    play(controller, sonos, 'AB')
    wait_for(lambda: title(controller) == 'B')
    send(controller, CommandType.CLEAR_QUEUE)
    send(controller, CommandType.ADD_SONGS,
         songs=[{'title': t, 'path': f'http://test/{t}'} for t in 'XYZ'])
    wait_for(lambda: not controller.playing)
    assert 'A' not in queued(controller)


@pytest.mark.parametrize('command', [CommandType.PAUSE, CommandType.STOP])
def test_lost_pause_or_stop_is_sent_again(controller, sonos, command):
    """Pause or Stop lost in a network blip is sent again, and nothing starts by itself"""
    play(controller, sonos, 'AB')
    offline(sonos)
    send(controller, command)
    expected = controller.state
    assert expected != "PLAYING"
    offline(sonos, False)
    assert sonos.state == "PLAYING"
    wait_for(lambda: sonos.state in ("STOPPED", "PAUSED_PLAYBACK"))
    time.sleep(SETTLE)
    assert (controller.state, title(controller)) == (expected, 'A')


def test_resent_pause_does_not_undo_a_resume(controller, sonos):
    play(controller, sonos, 'AB')
    offline(sonos)
    send(controller, CommandType.PAUSE)
    offline(sonos, False)
    wait_for(lambda: sonos.state == "PAUSED_PLAYBACK")
    seen_poll(sonos)
    sonos.state = "PLAYING"  # From the Sonos app
    wait_for(lambda: controller.state == "PLAYING")
    time.sleep(SETTLE)
    assert sonos.state == "PLAYING"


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


def test_next_song_follows_without_a_gap(controller, sonos):
    """At the end of a song one STOPPED poll is enough, and no extra stop is sent"""
    controller.POLL_INTERVAL = 0.5
    sonos.current_track_info.update(position='0:02:59', duration='0:03:00')
    play(controller, sonos, 'AB')
    sonos.reset_call_log()
    ended = time.monotonic()
    sonos.state = "STOPPED"
    wait_for(lambda: sonos.state == "PLAYING")
    assert time.monotonic() - ended < 0.2
    assert sonos.get_call_count('stop') == 0


def test_slow_start_is_not_a_failure(controller, sonos):
    """Sonos can take the command, time out on the answer, and play"""
    play(controller, sonos, 'ABC')
    real_play_uri = sonos.play_uri

    def play_uri(uri):
        real_play_uri(uri)
        raise requests.exceptions.ReadTimeout("slow")
    sonos.play_uri = play_uri
    send(controller, CommandType.NEXT)
    time.sleep(SETTLE)
    assert (title(controller), queued(controller)) == ('B', ['C'])


def test_stop_in_the_middle_of_a_song_is_confirmed(controller, sonos):
    sonos.current_track_info.update(position='0:01:00', duration='0:03:00')
    play(controller, sonos, 'AB')
    sonos.state = "STOPPED"
    seen_poll(sonos, polls=1)
    sonos.state = "PLAYING"
    time.sleep(SETTLE)
    assert title(controller) == 'A'


def test_songs_stuck_at_zero_did_not_start(controller, sonos):
    """Sonos can report PLAYING for a file it never gets; that must not use up the queue"""
    controller.MEDIA_RETRY = 60
    sonos.current_track_info['position'] = '0:00:00'
    play(controller, sonos, 'ABCD')
    for _ in range(3):
        sonos.state = "STOPPED"
        playing = title(controller)
        wait_for(lambda: title(controller) != playing)
        if title(controller):
            seen_poll(sonos)
    assert controller.get_playing() == {}
    assert queued(controller) == ['A', 'B', 'C', 'D']


def test_unfetched_song_gets_one_more_try(controller, sonos):
    """b is never fetched although the media server works: skip it after its second try"""
    tries = []
    real_play_uri = sonos.play_uri

    def play_uri(uri):
        tries.append(uri.split('/')[-1][0])
        if '/b' in uri:
            raise REJECTED
        real_play_uri(uri)
    sonos.play_uri = play_uri
    play(controller, sonos, 'AbCDE')
    for expected in 'CDE':
        sonos.state = "STOPPED"
        wait_for(lambda: title(controller) == expected)
        seen_poll(sonos)
    assert tries == ['A', 'b', 'C', 'b', 'D', 'E']


@pytest.mark.parametrize('repeat', [False, True])
def test_position_goes_back_to_zero_at_the_end(controller, sonos, repeat, tmp_path):
    """Seen on real speakers: PLAYING at 0:00 for a moment before STOPPED"""
    (tmp_path / 'song.mp3').touch()
    controller.mediapath = str(tmp_path)
    controller.repeat = repeat
    track = sonos.current_track_info
    track.update(position='0:00:01', duration='0:00:12')
    play(controller, sonos, 'AB')
    controller.note_media_request('/A x.mp3')
    track['position'] = '0:00:11'
    seen_poll(sonos)
    track['position'] = '0:00:00'
    seen_poll(sonos)
    controller.POLL_INTERVAL = 0.5
    ended = time.monotonic()
    sonos.state = "STOPPED"
    wait_for(lambda: title(controller) == 'B')
    assert time.monotonic() - ended < 0.3
    assert queued(controller) == (['A', 'B'] if repeat else [])


def test_song_that_stops_before_its_end_did_start(controller, sonos, tmp_path):
    """A song that played for a while is never mistaken for a bad file"""
    (tmp_path / 'song.mp3').touch()
    controller.mediapath = str(tmp_path)
    controller.repeat = True
    track = sonos.current_track_info
    track.update(position='0:01:00', duration='0:03:00')
    play(controller, sonos, 'AB')
    controller.note_media_request('/A x.mp3')
    track['position'] = '0:00:00'
    seen_poll(sonos)
    sonos.state = "STOPPED"
    wait_for(lambda: title(controller) == 'B')
    assert 'A' in queued(controller)
