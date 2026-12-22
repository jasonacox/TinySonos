"""
Tests for editing the queue, playing now or next, and going to a position in a song.
"""

import time

import pytest

from src.commands import CommandType
from tests.test_monitor import (REJECTED, SETTLE, controller, offline, play, queued, seen_poll, send,  # noqa: F401
                                sonos, title, wait_for)
from tests.test_server import get, media, server  # noqa: F401  (fixtures)

REMOVE, MOVE, PLAY, UNDO = (CommandType.QUEUE_REMOVE, CommandType.QUEUE_MOVE,
                            CommandType.QUEUE_PLAY, CommandType.QUEUE_UNDO)


def qid(controller, name, nth=0):  # noqa: F811
    return [song['qid'] for song in controller.get_queue() if song['title'] == name][nth]


def add(controller, titles, when=None):  # noqa: F811
    send(controller, CommandType.ADD_SONGS, when=when,
         songs=[{'title': t, 'path': f'http://test/{t}'} for t in titles])


def test_remove_and_undo(controller, sonos):  # noqa: F811
    play(controller, sonos, 'ABCD')
    entry = qid(controller, 'C')
    send(controller, REMOVE, qid=entry)
    assert queued(controller) == ['B', 'D']
    send(controller, REMOVE, qid=entry)     # A second tap changes nothing, also not the undo
    send(controller, UNDO)
    assert queued(controller) == ['B', 'C', 'D']
    send(controller, UNDO)
    assert queued(controller) == ['B', 'C', 'D']
    assert (title(controller), sonos.get_call_count('play_uri')) == ('A', 1)


def test_the_same_song_twice_is_two_entries(controller, sonos):  # noqa: F811
    play(controller, sonos, 'ABCB')
    send(controller, REMOVE, qid=qid(controller, 'B', nth=1))
    assert queued(controller) == ['B', 'C']


def test_undo_after_the_queue_went_on(controller, sonos):  # noqa: F811
    play(controller, sonos, 'ABCD')
    send(controller, REMOVE, qid=qid(controller, 'D'))
    send(controller, CommandType.NEXT)
    send(controller, CommandType.NEXT)
    send(controller, UNDO)
    assert (title(controller), queued(controller)) == ('C', ['D'])


def test_clear_and_undo(controller, sonos):  # noqa: F811
    play(controller, sonos, 'ABCD')
    send(controller, CommandType.CLEAR_QUEUE)
    assert queued(controller) == []
    send(controller, CommandType.CLEAR_QUEUE)   # Nothing to clear, so the first one can still be undone
    add(controller, 'E')
    send(controller, UNDO)
    assert queued(controller) == ['B', 'C', 'D', 'E']


@pytest.mark.parametrize('position, expected', [(0, 'DBC'), (1, 'BDC'), (2, 'BCD'), (99, 'BCD')])
def test_move(controller, sonos, position, expected):  # noqa: F811
    play(controller, sonos, 'ABCD')
    send(controller, MOVE, qid=qid(controller, 'D'), position=position)
    assert queued(controller) == list(expected)


def test_play_from_the_queue_keeps_the_others(controller, sonos):  # noqa: F811
    play(controller, sonos, 'ABCD')
    send(controller, PLAY, qid=qid(controller, 'C'))
    assert (title(controller), queued(controller)) == ('C', ['B', 'D'])
    seen_poll(sonos)
    sonos.state = "STOPPED"
    wait_for(lambda: title(controller) == 'B')


@pytest.mark.parametrize('repeat, expected', [(False, 'YZBC'), (True, 'YZBCAX')])
def test_add_and_play_now(controller, sonos, repeat, expected):  # noqa: F811
    controller.repeat = repeat
    play(controller, sonos, 'ABC')
    add(controller, 'XYZ', when='now')
    assert (title(controller), queued(controller)) == ('X', list(expected))
    assert sonos.state == "PLAYING"


def test_add_to_play_next(controller, sonos):  # noqa: F811
    play(controller, sonos, 'ABC')
    add(controller, 'XY', when='next')
    assert (title(controller), queued(controller)) == ('A', ['X', 'Y', 'B', 'C'])


@pytest.mark.parametrize('when', [None, 'next', 'now'])
def test_add_starts_when_nothing_plays(controller, sonos, when):  # noqa: F811
    add(controller, 'AB', when=when)
    assert (title(controller), queued(controller)) == ('A', ['B'])


@pytest.mark.parametrize('command', [CommandType.PAUSE, CommandType.STOP])
def test_only_play_now_ends_a_pause(controller, sonos, command):  # noqa: F811
    play(controller, sonos, 'AB')
    send(controller, command)
    add(controller, 'X', when='next')
    send(controller, MOVE, qid=qid(controller, 'B'), position=0)
    time.sleep(SETTLE)
    assert (title(controller), sonos.state == "PLAYING") == ('A', False)
    send(controller, PLAY, qid=qid(controller, 'X'))
    assert (title(controller), sonos.state) == ('X', "PLAYING")


def test_edit_while_the_speaker_is_gone(controller, sonos):  # noqa: F811
    play(controller, sonos, 'ABCD')
    offline(sonos)
    send(controller, CommandType.NEXT)
    send(controller, REMOVE, qid=qid(controller, 'B'))
    offline(sonos, False)
    wait_for(lambda: title(controller) == 'C')


def test_play_now_after_songs_that_could_not_be_fetched(controller, sonos):  # noqa: F811
    controller.MEDIA_RETRY = 60
    sonos.play_error = REJECTED
    add(controller, 'AB')
    sonos.play_error = None
    add(controller, 'X', when='now')
    assert (title(controller), queued(controller)) == ('X', ['A', 'B'])


# Position in the song

def test_seek(controller, sonos):  # noqa: F811
    positions = []
    controller.on_position_changed = positions.append
    play(controller, sonos, 'AB')
    send(controller, CommandType.SEEK, seconds=95)
    assert ('seek', '0:01:35') in sonos.call_log
    assert positions == [{'position': 95}]
    time.sleep(SETTLE)
    assert (title(controller), controller.state) == ('A', "PLAYING")


def test_seek_back_from_the_end_does_not_end_the_song(controller, sonos):  # noqa: F811
    sonos.current_track_info.update(position='0:02:59', duration='0:03:00')
    play(controller, sonos, 'AB')
    send(controller, CommandType.SEEK, seconds=0)
    sonos.state = "TRANSITIONING"
    time.sleep(SETTLE)
    sonos.current_track_info['position'] = '0:00:01'
    sonos.state = "PLAYING"
    seen_poll(sonos)
    assert title(controller) == 'A'


def test_seek_leaves_another_app_alone(controller, sonos):  # noqa: F811
    play(controller, sonos, 'AB')
    sonos.current_uri = 'x-sonos-spotify:other'
    send(controller, CommandType.SEEK, seconds=10)
    assert sonos.get_call_count('seek') == 0


def test_seek_while_stopped_counts_for_play(controller, sonos):  # noqa: F811
    play(controller, sonos, 'AB')
    send(controller, CommandType.STOP)
    send(controller, CommandType.SEEK, seconds=61)
    assert sonos.get_call_count('seek') == 0
    send(controller, CommandType.PLAY)
    assert (sonos.call_log[-1] == ('seek', '0:01:01') or ('seek', '0:01:01') in sonos.call_log)
    assert (title(controller), sonos.state) == ('A', "PLAYING")


def test_seek_without_a_song(controller, sonos):  # noqa: F811
    send(controller, CommandType.SEEK, seconds=5)
    assert sonos.get_call_count('seek') == 0


# Over HTTP

def test_endpoints(server, get):  # noqa: F811
    def names():
        return [song['title'] for song in get('/queue')]
    get('/albumadd/1')
    wait_for(lambda: names() == ['Song 2'])
    get('/addsong/k1?when=next')
    wait_for(lambda: names() == ['Song 1', 'Song 2'])
    entries = [song['qid'] for song in get('/queue')]
    assert get(f'/queue/move/{entries[1]}/0') == {'Response': 'OK'}
    wait_for(lambda: names() == ['Song 2', 'Song 1'])
    get(f'/queue/remove/{entries[1]}')
    wait_for(lambda: names() == ['Song 1'])
    get('/queue/undo')
    wait_for(lambda: names() == ['Song 2', 'Song 1'])
    get(f'/queue/play/{entries[0]}')
    wait_for(lambda: names() == ['Song 2'] and get('/playing')['title'] == 'Song 1')
    get('/playlist/list.m3u?when=now')
    wait_for(lambda: get('/playing')['title'] == 'Listed')
    get('/albumadd/1?when=now')
    wait_for(lambda: get('/playing')['title'] == 'Song 1' and names() == ['Song 2', 'Song 2'])
    get('/seek/30')
    wait_for(lambda: ('seek', '0:00:30') in server.sonos.call_log)


@pytest.mark.parametrize('path', ['/queue/remove/1', '/queue/play/x', '/queue/move/1', '/queue/move/1/-1',
                                  '/queue/remove/', '/seek/', '/seek/-5', '/seek/1.5', '/seek/x', '/seek/12345678'])
def test_wrong_requests_get_an_error(get, path):  # noqa: F811
    assert 'Error' in get(path)
