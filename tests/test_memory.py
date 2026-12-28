"""
Tests for keeping the queue through a restart.
"""

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time

import pytest
import requests
import soco
from soco.exceptions import SoCoUPnPException

from src import changes, discovery
from src.commands import CommandType, create_command
from src.controller import PlaybackController
from src.memory import QueueMemory, Remembered, boot_clock
from tests.mock_sonos import MockSonos

MEDIA = 'http://10.0.0.1:54000'


def wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


def songs(*names):
    return [{'title': name, 'path': f'{MEDIA}/{name}.mp3', 'album_art': f'{MEDIA}/album-art/1.png'} for name in names]


class House:
    """A folder and a speaker that stay, while TinySonos is started again and again"""

    def __init__(self, folder):
        self.folder, self.sonos = folder, MockSonos(song_duration=None)
        self.now, self.boot, self.media, self.running = 1000.0, 'boot 1', MEDIA, []

    def memory(self):
        return QueueMemory(lambda: str(self.folder), lambda: self.media, lambda: (self.boot, self.now))

    def start(self, may_play=True, missing=(), settled=True):
        controller = PlaybackController(self.sonos, {}, {}, '10.0.0.1', 54000, str(self.folder))
        controller.POLL_INTERVAL = 0.02
        controller.GO_ON_RETRY = 0.05
        controller.start()
        memory = self.memory()
        memory.INTERVAL = 0.05
        controller.restore(memory.load(), memory, may_play, missing)
        memory.start()
        self.running.append((controller, memory))
        wait_for(lambda: controller.stats['commands_processed'] == 1)
        if settled:
            wait_for(lambda: not controller._going_on and controller._epoch % 2 == 0)
        return controller

    def kill(self, seconds=20):
        """Like docker rm -f: what is not in the files by now is lost"""
        controller, memory = self.running[-1]
        wait_for(lambda: self.saved(controller, memory))
        controller.stop()
        with memory._changed:
            memory._songs = None        # Writes nothing any more
        memory.stop()
        self.now += seconds
        self.sonos.stop()               # Its buffer ran out
        self.sonos.current_track_info['position'] = '0:00:07'     # Says nothing any more
        self.sonos.reset_call_log()

    @staticmethod
    def saved(controller, memory):
        playback = memory._written.get(memory.PLAYBACK_FILE) or {}
        written = memory._written.get(memory.QUEUE_FILE)
        position = controller._resume_at if controller._resume_at is not None else \
            controller._position if controller.state != 'STOPPED' else None
        return (written and written[1] == controller.musicqueue and written[0] is controller.playing
                and playback.get('state') == controller.state and playback.get('repeat') == controller.repeat
                and playback.get('shuffle') == controller.shuffle and playback.get('position') == (position or ''))

    def commands(self):
        return [call for call in self.sonos.call_log if call[0] in ('play_uri', 'seek', 'play', 'stop', 'pause')]


@pytest.fixture
def house(tmp_path):
    house = House(tmp_path)
    yield house
    for controller, memory in house.running:
        controller.stop()
        memory.stop()


def send(controller, kind, **data):
    before = controller.stats['commands_processed']
    controller.command_queue.put(create_command(kind, **data))
    wait_for(lambda: controller.stats['commands_processed'] > before)


def playing_at(house, position='0:01:30', names=('a', 'b', 'c')):
    controller = house.start()
    send(controller, CommandType.ADD_SONGS, songs=songs(*names))
    house.sonos.current_track_info['position'] = position
    wait_for(lambda: controller._position == position)
    return controller


def titles(controller):
    return [controller.playing.get('title')] + [song['title'] for song in controller.musicqueue]


def test_music_goes_on_after_an_update(house):
    before = playing_at(house)
    qids = [song['qid'] for song in [before.playing, *before.musicqueue]]
    house.kill()
    after = house.start()
    assert titles(after) == ['a', 'b', 'c'] and after.state == 'PLAYING'
    assert [song['qid'] for song in [after.playing, *after.musicqueue]] == qids     # Open pages use these
    assert house.commands() == [('play_uri', f'{MEDIA}/a.mp3'), ('seek', '0:01:30')]
    send(after, CommandType.ADD_SONGS, songs=songs('d'))
    assert after.musicqueue[-1]['qid'] > max(qids)
    house.sonos.state = 'STOPPED'       # The song ends, and the queue goes on
    wait_for(lambda: after.playing.get('title') == 'b')


@pytest.mark.parametrize('change', ['long ago', 'computer started again', 'clock went back', 'other room'])
def test_music_does_not_start_by_itself(house, change):
    playing_at(house)
    house.kill(seconds={'long ago': 601, 'clock went back': -30}.get(change, 20))
    if change == 'computer started again':
        house.boot = 'boot 2'
    after = house.start(may_play=change != 'other room')
    time.sleep(0.1)
    assert titles(after) == ['a', 'b', 'c'] and after.state == 'PAUSED'
    assert house.commands() == []
    send(after, CommandType.PLAY)       # It goes on where it was
    assert house.commands() == [('play_uri', f'{MEDIA}/a.mp3'), ('seek', '0:01:30')]
    assert after.state == 'PLAYING'


def test_paused_song_stays_paused_through_two_restarts(house):
    before = playing_at(house)
    send(before, CommandType.PAUSE)
    house.kill()
    assert house.start().state == 'PAUSED'
    house.kill()
    after = house.start()
    assert after.state == 'PAUSED' and house.commands() == []
    send(after, CommandType.PLAY)
    assert house.commands() == [('play_uri', f'{MEDIA}/a.mp3'), ('seek', '0:01:30')]


def test_stopped_song_starts_from_its_beginning(house):
    before = playing_at(house)
    send(before, CommandType.STOP)
    house.kill()
    after = house.start()
    assert after.state == 'STOPPED' and house.commands() == []
    send(after, CommandType.PLAY)
    assert house.commands() == [('play_uri', f'{MEDIA}/a.mp3')]


def test_jump_while_paused_is_remembered(house):
    before = playing_at(house)
    send(before, CommandType.STOP)
    send(before, CommandType.SEEK, seconds=62)
    house.kill()
    send(house.start(), CommandType.PLAY)
    assert ('seek', '0:01:02') in house.commands()


@pytest.mark.parametrize('uri, state, expected', [
    ('spotify:song', 'PLAYING', 'PAUSED'),                  # Someone uses the speakers for something else
    ('spotify:song', 'TRANSITIONING', 'PAUSED'),
    (f'{MEDIA}/a.mp3', 'PAUSED_PLAYBACK', 'PAUSED'),        # Paused in the Sonos app
    ('spotify:song', 'PAUSED_PLAYBACK', 'PLAYING'),
])
def test_what_happened_to_the_speaker_meanwhile(house, uri, state, expected):
    playing_at(house)
    house.kill()
    house.sonos.current_uri, house.sonos.state = uri, state
    after = house.start()
    assert after.state == expected and titles(after) == ['a', 'b', 'c']
    assert bool(house.commands()) == (expected == 'PLAYING')


def test_song_that_still_plays_goes_on_where_the_speaker_is(house):
    playing_at(house)
    house.kill()
    house.sonos.state = 'PLAYING'
    house.sonos.current_track_info['position'] = '0:01:41'
    house.start()
    assert house.commands() == [('play_uri', f'{MEDIA}/a.mp3'), ('seek', '0:01:41')]


@pytest.mark.parametrize('uri, expected', [('', 'PLAYING'), ('spotify:song', 'PAUSED')])
def test_speaker_is_away_at_the_start(house, uri, expected):
    playing_at(house)
    house.kill()
    house.sonos.online = False
    after = house.start(settled=False)
    time.sleep(0.15)
    assert titles(after) == ['a', 'b', 'c'] and after._going_on and house.commands() == []
    wait_for(lambda: house.memory().load().state == 'PLAYING')      # For another restart meanwhile
    assert house.memory().load().clock == ('boot 1', 1000.0)
    if uri:
        house.sonos.current_uri, house.sonos.state = uri, 'PLAYING'
    house.sonos.online = True
    wait_for(lambda: not after._going_on and after._epoch % 2 == 0)
    assert after.state == expected and titles(after) == ['a', 'b', 'c']
    assert house.commands() == ([('play_uri', f'{MEDIA}/a.mp3'), ('seek', '0:01:30')] if expected == 'PLAYING' else [])


def test_speaker_comes_back_too_late(house):
    playing_at(house)
    house.kill()
    house.sonos.online = False
    after = house.start(settled=False)
    house.now += 600
    wait_for(lambda: not after._going_on)
    house.sonos.online = True
    time.sleep(0.15)
    assert after.state == 'PAUSED' and house.commands() == []
    send(after, CommandType.PLAY)
    assert ('seek', '0:01:30') in house.commands()


@pytest.mark.parametrize('kind', [CommandType.PAUSE, CommandType.STOP])
def test_pause_ends_the_waiting(house, kind):
    playing_at(house)
    house.kill()
    house.sonos.online = False
    after = house.start(settled=False)
    send(after, kind)
    house.sonos.online = True
    time.sleep(0.15)
    assert after.state != 'PLAYING' and not house.sonos.get_call_count('play_uri')


@pytest.mark.parametrize('error', [requests.exceptions.ReadTimeout(), requests.exceptions.ConnectionError()])
@pytest.mark.parametrize('method', ['get_current_transport_info', 'play_uri'])
def test_one_failed_request_does_not_skip_the_song(house, monkeypatch, method, error):
    playing_at(house)
    house.kill()
    works, failed = getattr(house.sonos, method), []

    def fails_once(*args):
        if not failed:
            failed.append(1)
            raise error
        return works(*args)
    monkeypatch.setattr(house.sonos, method, fails_once)
    after = house.start()
    assert after.state == 'PLAYING' and titles(after) == ['a', 'b', 'c']
    assert ('seek', '0:01:30') in house.commands()


def test_song_that_sonos_refuses_after_a_restart(house, monkeypatch):
    playing_at(house)
    house.kill()
    works = house.sonos.play_uri

    def refuse(uri):
        if uri.endswith('a.mp3'):
            raise SoCoUPnPException('Illegal MIME-Type', '714', '')
        works(uri)
    monkeypatch.setattr(house.sonos, 'play_uri', refuse)
    after = house.start()
    wait_for(lambda: after.playing.get('title') == 'b', timeout=10)


def test_resumed_with_a_button_on_the_speaker(house):
    before = playing_at(house)
    send(before, CommandType.PAUSE)
    house.kill()
    after = house.start()
    for loaded in ('PAUSED_PLAYBACK', 'STOPPED'):       # Both happen after the stream was cut
        house.sonos.state = loaded
        time.sleep(0.06)
    house.sonos.current_track_info['position'] = '0:03:00'
    house.sonos.state = 'PLAYING'
    wait_for(lambda: after.state == 'PLAYING' and after._position == '0:03:00')
    wait_for(lambda: house.memory().load().position == '0:03:00')
    send(after, CommandType.SEEK, seconds=20)
    assert house.commands() == [('seek', '0:00:20')]


def test_position_is_known_at_once(house):
    """Without waiting for the next look at the speaker, because the next restart can come first"""
    controller = PlaybackController(house.sonos, {}, {}, '10.0.0.1', 54000, str(house.folder))
    controller._continue_song(songs('a')[0], '0:01:30')
    assert controller._position == '0:01:30'


def test_jump_is_saved_at_once(house):
    controller = playing_at(house)
    memory = house.running[-1][1]
    memory.INTERVAL = 60
    time.sleep(0.1)     # Its last short wait
    house.sonos.current_track_info['position'] = '0:02:00'
    send(controller, CommandType.SEEK, seconds=100)
    wait_for(lambda: house.memory().load().position in ('0:01:40', '0:02:00'), timeout=2)


def test_room_answers_later(house):
    """After a power cut, the computer can be faster than the speakers"""
    playing_at(house)
    house.kill()
    kitchen, bath = house.sonos, MockSonos('10.0.0.2', song_duration=None)
    bath.uid = 'bath'
    house.sonos = bath
    after = house.start(missing=['test_uid', 'other'], settled=False)
    time.sleep(0.15)
    assert after.state == 'PAUSED' and not bath.get_call_count('play_uri') and after.misses_zone()
    assert house.memory().load().zone == ['test_uid', 'other']      # Still, for the next run
    changed = []
    after.on_zone_changed = changed.append
    after.zone_found(kitchen, True)
    wait_for(lambda: after.state == 'PLAYING')
    assert after.sonos is kitchen and changed == [kitchen] and ('seek', '0:01:30') in kitchen.call_log
    assert not after.misses_zone() and not bath.get_call_count('play_uri')
    wait_for(lambda: house.memory().load().zone[0] == 'test_uid')


@pytest.mark.parametrize('choice', ['play', 'zone'])
def test_someone_picks_another_room_first(house, monkeypatch, choice):
    playing_at(house)
    house.kill()
    kitchen, bath = house.sonos, MockSonos('10.0.0.2', song_duration=None)
    house.sonos = bath
    after = house.start(missing=['test_uid'], settled=False)
    monkeypatch.setattr(soco, 'SoCo', lambda ip: bath)
    send(after, *([CommandType.PLAY] if choice == 'play' else [CommandType.SWITCH_ZONE]), **({'zone_ip': '10.0.0.2'} if choice == 'zone' else {}))
    assert not after.misses_zone()
    send(after, CommandType._ZONE_FOUND, speaker=kitchen, may_play=True)
    assert after.sonos is bath and not kitchen.get_call_count('play_uri')


def test_room_that_a_stranger_leads_now_waits(house):
    playing_at(house)
    house.kill()
    kitchen, house.sonos = house.sonos, MockSonos('10.0.0.2', song_duration=None)
    after = house.start(missing=['test_uid'], settled=False)
    send(after, CommandType._ZONE_FOUND, speaker=kitchen, may_play=False)
    time.sleep(0.1)
    assert after.sonos is kitchen and after.state == 'PAUSED' and not kitchen.get_call_count('play_uri')


@pytest.mark.parametrize('repeat', [False, True])
def test_killed_just_after_the_next_song_was_sent(house, repeat):
    before = playing_at(house)
    if repeat:
        send(before, CommandType.TOGGLE_REPEAT)
    house.kill()
    house.sonos.current_uri, house.sonos.state = f'{MEDIA}/b.mp3', 'PLAYING'
    house.sonos.current_track_info['position'] = '0:00:02'
    after = house.start()
    assert titles(after) == (['b', 'c', 'b'] if repeat else ['b', 'c']) and after.state == 'PLAYING'
    assert house.commands() == [('play_uri', f'{MEDIA}/b.mp3'), ('seek', '0:00:02')]


@pytest.mark.parametrize('state, expected', [('PLAYING', 'PLAYING'), ('PAUSED_PLAYBACK', 'PAUSED')])
def test_other_address_while_the_speaker_has_the_song(house, state, expected):
    playing_at(house)
    house.kill()
    house.media, house.sonos.state = 'http://10.0.0.99:54001', state
    assert house.start().state == expected


def test_pages_hear_of_the_restored_queue(house):
    playing_at(house)
    house.kill()
    controller = PlaybackController(house.sonos, {}, {}, '10.0.0.1', 54000, str(house.folder))
    heard, memory = {}, house.memory()
    controller.on_track_changed = lambda data: heard.update(track=data['title'])
    controller.on_queue_changed = lambda data: heard.update(queue=data['queuedepth'])
    controller.on_state_changed = lambda data: heard.update(state=data['state'])
    controller.running, before = True, controller._epoch
    controller._handle_restore({'remembered': memory.load(), 'memory': memory, 'may_play': False, 'missing': ()})
    assert heard == {'track': 'a', 'queue': 2, 'state': 'PAUSED'}
    assert controller._epoch == before + 2      # What the monitor saw before does not count


def test_new_ids_are_higher_than_restored_ones(house):
    """Also if the clock of the computer went back"""
    high = int(time.time() * 1000) + 10**9
    controller = PlaybackController(house.sonos, {}, {}, '10.0.0.1', 54000, str(house.folder))
    controller._handle_restore({'remembered': Remembered(queue=[dict(songs('a')[0], qid=high)]),
                                'memory': house.memory(), 'may_play': False, 'missing': ()})
    controller._handle_add_song(songs('b')[0])
    assert [song['qid'] for song in controller.musicqueue] == [high, high + 1]


@pytest.mark.parametrize('state, away', [('PLAYING', 20), ('PLAYING', 601), ('STOPPED', 20)])
def test_queue_without_a_song(house, state, away):
    """For example while it waits for the media server"""
    found = Remembered(queue=[dict(song, qid=n) for n, song in enumerate(songs('a', 'b'))], state=state, clock=('boot 1', house.now - away))
    controller = PlaybackController(house.sonos, {}, {}, '10.0.0.1', 54000, str(house.folder))
    controller.POLL_INTERVAL = 0.02
    controller.start()
    house.running.append((controller, house.memory()))
    controller.restore(found, house.memory(), True)
    if state == 'PLAYING' and away < 600:
        wait_for(lambda: titles(controller) == ['a', 'b'])
    else:
        time.sleep(0.15)
        assert controller.state == 'STOPPED' and not controller.playing and len(controller.musicqueue) == 2


def test_repeat_and_shuffle_and_the_repeated_song(house):
    before = house.start()
    send(before, CommandType.TOGGLE_REPEAT)
    send(before, CommandType.TOGGLE_SHUFFLE)
    send(before, CommandType.ADD_SONGS, songs=songs('a', 'b'))
    assert titles(before) == ['a', 'b', 'a']
    house.kill()
    after = house.start()
    assert after.repeat and after.shuffle and titles(after) == ['a', 'b', 'a']
    assert after.musicqueue[1] is after.playing     # Or skipping a bad file would leave it in the queue


def test_empty_queue_is_remembered_as_well(house):
    before = playing_at(house)
    send(before, CommandType.CLEAR_QUEUE)
    house.kill()
    assert titles(house.start()) == ['a']


def test_songs_that_wait_for_another_try_are_kept(house):
    controller = playing_at(house)
    controller._unfetched = [dict(songs('x')[0], qid=1)]
    wait_for(lambda: json.loads((house.folder / 'queue.json').read_text())['queue'][0]['title'] == 'x')
    assert [song['title'] for song in house.memory().load().queue] == ['x', 'b', 'c']


def test_other_address_of_this_computer(house):
    playing_at(house)
    house.kill()
    house.media = 'http://10.0.0.99:54001'
    after = house.start()
    assert after.playing['path'] == 'http://10.0.0.99:54001/a.mp3'
    assert after.musicqueue[0]['album_art'] == 'http://10.0.0.99:54001/album-art/1.png'


@pytest.mark.parametrize('name', ['queue.json', 'playback.json'])
@pytest.mark.parametrize('content', [b'', b'{"version": 1, "queue": [', b'\xff\xfe', b'[]', b'null',
                                     b'{"version": 2, "state": "PLAYING", "playing": {"title": "z", "path": "x", "qid": 1}}',
                                     b'{"version": 1, "queue": 5, "playing": 7, "zone": 3, "state": [], "at": "x", "position": 4}',
                                     b'{"version": 1, "queue": [1, {}, {"path": 3, "qid": 1}, {"path": "x", "qid": "y"}, {"path": "x", "qid": true}]}',
                                     b'[' * 100000])
def test_damaged_files(house, name, content):
    playing_at(house)
    house.kill()
    (house.folder / name).write_bytes(content)
    after = house.start()
    if name == 'queue.json':
        assert not after.playing and not after.musicqueue and after.state == "STOPPED"
        send(after, CommandType.ADD_SONGS, songs=songs('new'))
        assert after.playing['title'] == 'new'
    else:
        assert titles(after) == ['a', 'b', 'c'] and after.state == 'PAUSED' and house.commands() == []


@pytest.mark.parametrize('content', [b'{"version": 2, "queue": [1]}', b'nonsense', None])
def test_unusable_queue_is_kept_aside(house, content):
    playing_at(house)
    house.kill()
    file = house.folder / 'queue.json'
    if content:
        file.write_bytes(content)
    elif os.getuid():       # root may read everything
        content = file.read_bytes()
        file.chmod(0)
    after = house.start()
    send(after, CommandType.ADD_SONGS, songs=songs('new'))
    aside = house.folder / 'queue.json.bad'
    if content:
        aside.chmod(0o600)
        assert aside.read_bytes() == content


def test_file_is_complete_or_the_old_one(tmp_path, monkeypatch):
    file, synced, works = tmp_path / 'file', [], os.fsync
    monkeypatch.setattr(os, 'fsync', lambda number: synced.append(os.fstat(number).st_size) or works(number))
    changes.write_file(str(file), b'first')
    assert file.read_bytes() == b'first' and synced == [5]

    def power_cut(*args):
        assert file.read_bytes() == b'first'
        raise OSError('gone')
    monkeypatch.setattr(os, 'replace', power_cut)
    with pytest.raises(OSError):
        changes.write_file(str(file), b'second')
    assert file.read_bytes() == b'first'


def test_file_of_another_user(house, monkeypatch, caplog):
    controller = playing_at(house)

    def refuse(*args):
        raise PermissionError(1, 'Operation not permitted', 'queue.json.new')
    monkeypatch.setattr('src.memory.write_file', refuse)
    send(controller, CommandType.PAUSE)
    wait_for(lambda: any('queue.json.new' in record.message and '--user' in record.message for record in caplog.records))


def test_stop_writes_what_is_left(house):
    memory = house.memory()
    memory.start()
    a = dict(songs('a')[0], qid=1)
    memory.note(a, [], 'PAUSED', False, False, '0:00:01', house.sonos, ())
    wait_for(lambda: memory.PLAYBACK_FILE in memory._written)
    memory.note(a, [], 'PAUSED', False, False, '0:00:09', house.sonos, ())      # No reason to write at once
    assert house.memory().load().position == '0:00:01'
    memory.stop()
    assert house.memory().load().position == '0:00:09'


def test_position_of_another_song_is_not_used(house):
    """The two files are written one after the other"""
    playing_at(house)
    house.kill()
    file = house.folder / 'queue.json'
    content = json.loads(file.read_text())
    content['playing'], content['queue'] = content['queue'][0], content['queue'][1:]
    file.write_text(json.dumps(content))
    house.start()
    assert house.commands() == [('play_uri', f'{MEDIA}/b.mp3')]


def test_full_disk_and_missing_folder(house, monkeypatch, caplog):
    controller = playing_at(house)

    def full(*args):
        raise OSError(28, 'No space left on device')
    with monkeypatch.context() as patch:
        patch.setattr('src.memory.write_file', full)
        send(controller, CommandType.ADD_SONGS, songs=songs('d'))
        time.sleep(0.3)
        assert controller.musicqueue[-1]['title'] == 'd'
    assert sum('could not be saved' in record.message for record in caplog.records) == 1
    wait_for(lambda: [song['title'] for song in house.memory().load().queue] == ['b', 'c', 'd'])     # Without another change
    nowhere = QueueMemory(lambda: None, lambda: MEDIA)
    assert nowhere.load() == Remembered()
    nowhere.start()
    nowhere.note({}, [], 'STOPPED', False, False, '', house.sonos, ())
    nowhere.stop()
    assert sum('could not be saved' in record.message for record in caplog.records) == 1


def test_slow_disk_does_not_hold_up_the_music(house, monkeypatch):
    controller = house.start()
    monkeypatch.setattr('src.memory.write_file', lambda *args: time.sleep(1))
    started = time.monotonic()
    send(controller, CommandType.ADD_SONGS, songs=songs('a', 'b', 'c'))
    send(controller, CommandType.NEXT)
    send(controller, CommandType.NEXT)
    assert controller.playing['title'] == 'c' and time.monotonic() - started < 0.8


def test_writes_only_what_changed(house, monkeypatch):
    controller = playing_at(house)
    wait_for(lambda: house.saved(controller, house.running[-1][1]))
    written = []
    monkeypatch.setattr('src.memory.write_file', lambda path, content: written.append(os.path.basename(path)))
    house.now += 1
    wait_for(lambda: written == ['playback.json'])      # It still plays
    send(controller, CommandType.PAUSE)
    wait_for(lambda: written == ['playback.json'] * 2)
    house.now += 1
    time.sleep(0.2)
    assert written == ['playback.json'] * 2             # Nothing happens while it is paused


def test_zone_is_remembered(house):
    controller = playing_at(house)
    controller._keeper.members = {'kitchen': None, 'test_uid': None}
    wait_for(lambda: house.memory().load().zone == ['test_uid', 'kitchen'])


def test_find_zone():
    kitchen, bath, bedroom = MockSonos('1'), MockSonos('2'), MockSonos('3')
    kitchen.uid, bath.uid, bedroom.uid = 'kitchen', 'bath', 'bedroom'
    bath.group = kitchen.group
    house = lambda: {kitchen, bath, bedroom}
    assert discovery.find_zone(['bath'], house) is kitchen
    assert discovery.find_zone(['gone', 'bedroom'], house) is bedroom
    # A group that a stranger leads comes last
    assert discovery.find_zone(['bath', 'bedroom'], house) is bedroom
    kitchen.online = False
    assert discovery.find_zone(['kitchen', 'bedroom'], house) is bedroom
    # SoCo does not always know the group
    kitchen.group, bath.group.coordinator = None, None
    assert discovery.find_zone(['kitchen', 'bath', 'bedroom'], house) is bedroom
    assert discovery.find_coordinator(lambda: [kitchen, bath, bedroom]) is bedroom
    assert discovery.find_coordinator(lambda: [kitchen]) is None
    assert discovery.find_zone(['gone'], house) is None
    assert discovery.find_zone(['bath'], lambda: None) is None
    assert discovery.find_zone([], lambda: pytest.fail('searched for nothing')) is None


def test_boot_clock():
    boot, first = boot_clock()
    assert boot_clock()[0] == boot and boot_clock()[1] >= first
    assert len(boot) == 36 or sys.platform not in ('linux', 'darwin')


def test_unknown_start_of_the_computer(house):
    """For example on Windows: music never goes on by itself"""
    house.boot = ''
    playing_at(house)
    house.kill()
    after = house.start()
    assert after.state == 'PAUSED' and titles(after) == ['a', 'b', 'c'] and house.commands() == []


@pytest.mark.parametrize('room', ['answers', 'answers later', 'is led by a stranger', 'is not needed any more'])
def test_server_goes_on_in_the_same_room(house, monkeypatch, caplog, room):
    playing_at(house)
    house.kill()
    bath, asked = MockSonos('10.0.0.2', song_duration=None), []
    bath.uid = 'bath'
    file = house.folder / 'playback.json'
    content = json.loads(file.read_text())
    content['boot'], content['at'] = boot_clock()
    file.write_text(json.dumps(content))
    monkeypatch.setenv('DATAPATH', str(house.folder))
    monkeypatch.setenv('MEDIAPATH', str(house.folder))
    monkeypatch.setenv('MEDIAHOST', '10.0.0.9')
    monkeypatch.setenv('TINYSONOS_CONTAINER', '1')
    monkeypatch.setattr('src.discovery.find_zone', lambda uids: asked.append(uids) or (
        bath if room == 'is led by a stranger' else house.sonos if room == 'answers' or len(asked) > 1 else None))
    monkeypatch.setattr('src.discovery.find_coordinator', lambda: bath)
    monkeypatch.setattr(soco, 'SoCo', lambda ip: bath)
    monkeypatch.delitem(sys.modules, 'server', raising=False)
    import server
    server.log.setLevel(logging.INFO)
    look = server.look_for_zone
    server.look_for_zone = lambda: look(patience=5, interval=0.2)
    with caplog.at_level(logging.INFO):
        server.restore_queue()
        if room == 'is not needed any more':        # Someone presses Play in the other one
            server.adapter.enqueue_play()
    house.running.append((server.controller, server.queue_memory))
    wait_for(lambda: server.controller.stats['commands_processed'] >= 1)
    if room != 'is led by a stranger':
        wait_for(lambda: server.controller.state == 'PLAYING')
    else:
        time.sleep(0.2)
    assert server.zone == server.controller.sonos.ip_address
    sys.modules.pop('server', None)
    if room == 'is not needed any more':
        time.sleep(0.4)
        assert len(asked) == 1 and bath.get_call_count('play_uri') == 1 and server.controller.sonos is bath
        return
    assert asked == [['test_uid']] * (2 if room == 'answers later' else 1)
    assert titles(server.controller) == ['a', 'b', 'c']
    assert server.controller.state == ('PAUSED' if room == 'is led by a stranger' else 'PLAYING')
    assert house.sonos.was_called_with('play_uri', 'http://10.0.0.9:54000/a.mp3') == (room != 'is led by a stranger')
    assert not bath.get_call_count('play_uri')
    # This folder is not in a volume
    assert any('add -v tinysonos:' in record.message for record in caplog.records)


# Runs server.py as a program, with a simulated speaker and on free ports
PROGRAM = """
import http.server, runpy, signal, sys
signal.signal(signal.SIGINT, signal.default_int_handler)     # Ignored if the tests run in the background of a shell
sys.path.insert(0, '.')
import requests, soco
requests.get = lambda *args, **kwargs: None      # At the end it asks the real ports, which others can use
import src.controller, src.discovery, src.zone
from tests.mock_sonos import MockSonos
speaker = MockSonos('127.0.0.1', song_duration=None)
src.zone.reachable = lambda speaker, timeout=2.0: True
src.discovery.find_coordinator = lambda: speaker
src.discovery.find_zone = lambda uids: speaker if uids == ['test_uid'] else None
soco.SoCo = lambda ip: speaker
ports = {8001: int(sys.argv[1]), 54000: 0}
restored, restore = [], src.controller.PlaybackController.restore
src.controller.PlaybackController.restore = lambda *args, **kwargs: restored.append(restore(*args, **kwargs))
class Server(http.server.HTTPServer):
    def __init__(self, address, handler):
        assert restored or address[1] != 8001       # The queue comes before anyone can add to it
        super().__init__(('127.0.0.1', ports[address[1]]), handler)
http.server.HTTPServer = Server
runpy.run_path('server.py', run_name='__main__')
"""


def test_program_is_killed_in_the_middle_of_a_song(tmp_path):
    (tmp_path / 'list.m3u').write_text('/a.mp3\n/b.mp3\n/c.mp3\n')
    with socket.socket() as free:
        free.bind(('127.0.0.1', 0))
        port = free.getsockname()[1]
    environment = {**os.environ, 'MEDIAPATH': str(tmp_path), 'DATAPATH': str(tmp_path / 'data'), 'MEDIAHOST': '127.0.0.1'}
    for name in ('M3UPATH', 'DROPPREFIX'):
        environment.pop(name, None)

    def get(path):
        try:
            return requests.get(f'http://127.0.0.1:{port}{path}', timeout=5).json()
        except requests.exceptions.ConnectionError:
            return {}

    def start():
        program = subprocess.Popen([sys.executable, '-c', PROGRAM, str(port)], env=environment,
                                   cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        programs.append(program)
        wait_for(lambda: get('/state'), timeout=20)
        return program

    programs = []
    try:
        program = start()
        get('/playlist/list.m3u')
        wait_for(lambda: get('/queuedepth') == {'queuedepth': 2})
        playing, queue = get('/playing'), get('/queue')
        saved = tmp_path / 'data' / 'queue.json'
        wait_for(lambda: saved.exists() and len(json.loads(saved.read_text())['queue']) == 2)
        wait_for(lambda: 'PLAYING' in (tmp_path / 'data' / 'playback.json').read_text())
        program.send_signal(signal.SIGKILL)
        program.wait(timeout=5)
        start()
        wait_for(lambda: get('/state')['state'] == 'PLAYING')
        assert playing and get('/playing') == playing and get('/queue') == queue
        # When it is stopped from the keyboard, it writes what is left
        file = tmp_path / 'data' / 'playback.json'
        wait_for(lambda: json.loads(file.read_text())['at'])
        time.sleep(0.3)
        before = json.loads(file.read_text())['at']
        programs[-1].send_signal(signal.SIGINT)
        wait_for(lambda: json.loads(file.read_text())['at'] > before, timeout=3)
    finally:
        for program in programs:
            program.kill()
            program.wait(timeout=5)
