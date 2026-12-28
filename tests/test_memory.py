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

from src import discovery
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

    def start(self, may_play=True):
        controller = PlaybackController(self.sonos, {}, {}, '10.0.0.1', 54000, str(self.folder))
        controller.POLL_INTERVAL = 0.02
        controller.start()
        memory = self.memory()
        memory.INTERVAL = 0.05
        controller.restore(memory.load(), memory, may_play)
        memory.start()
        self.running.append((controller, memory))
        wait_for(lambda: controller.stats['commands_processed'] == 1)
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


def test_speaker_is_away_at_the_start(house):
    playing_at(house)
    house.kill()
    house.sonos.online = False
    after = house.start()
    assert after.state == 'PLAYING' and [song['title'] for song in after.musicqueue] == ['a', 'b', 'c']
    house.sonos.online = True
    wait_for(lambda: after.playing.get('title') == 'a')


@pytest.mark.parametrize('state, recent', [('PLAYING', True), ('PLAYING', False), ('STOPPED', True)])
def test_queue_without_a_song(house, state, recent):
    """For example while it waits for the media server"""
    found = Remembered(queue=[dict(song, qid=n) for n, song in enumerate(songs('a', 'b'))], state=state, recent=recent)
    controller = PlaybackController(house.sonos, {}, {}, '10.0.0.1', 54000, str(house.folder))
    controller.POLL_INTERVAL = 0.02
    controller.start()
    house.running.append((controller, house.memory()))
    controller.restore(found, house.memory(), True)
    if state == 'PLAYING' and recent:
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
    kitchen.online = False
    assert discovery.find_zone(['kitchen', 'bedroom'], house) is bedroom
    assert discovery.find_zone(['gone'], house) is None
    assert discovery.find_zone(['bath'], lambda: None) is None
    assert discovery.find_zone([], lambda: pytest.fail('searched for nothing')) is None


def test_boot_clock_does_not_go_back():
    boot, first = boot_clock()
    assert boot_clock()[0] == boot and boot_clock()[1] >= first


@pytest.mark.parametrize('zone_answers', [True, False])
def test_server_goes_on_in_the_same_room(house, monkeypatch, caplog, zone_answers):
    playing_at(house)
    house.kill()
    bath, asked = MockSonos('10.0.0.2', song_duration=None), []
    file = house.folder / 'playback.json'
    content = json.loads(file.read_text())
    content['boot'], content['at'] = boot_clock()
    file.write_text(json.dumps(content))
    monkeypatch.setenv('DATAPATH', str(house.folder))
    monkeypatch.setenv('MEDIAPATH', str(house.folder))
    monkeypatch.setenv('MEDIAHOST', '10.0.0.9')
    monkeypatch.setenv('TINYSONOS_CONTAINER', '1')
    monkeypatch.setattr('src.discovery.find_zone', lambda uids: asked.append(uids) or (house.sonos if zone_answers else None))
    monkeypatch.setattr('src.discovery.find_coordinator', lambda: bath)
    monkeypatch.setattr(soco, 'SoCo', lambda ip: bath)
    monkeypatch.delitem(sys.modules, 'server', raising=False)
    import server
    server.log.setLevel(logging.INFO)
    with caplog.at_level(logging.INFO):
        server.restore_queue()
    house.running.append((server.controller, server.queue_memory))
    wait_for(lambda: server.controller.stats['commands_processed'] == 1)
    sys.modules.pop('server', None)
    assert asked == [['test_uid']] and titles(server.controller) == ['a', 'b', 'c']
    # In another room, nothing starts by itself
    assert server.controller.state == ('PLAYING' if zone_answers else 'PAUSED')
    assert house.sonos.was_called_with('play_uri', 'http://10.0.0.9:54000/a.mp3') == zone_answers
    assert not bath.get_call_count('play_uri')
    # This folder is not in a volume
    assert any('add -v tinysonos:' in record.message for record in caplog.records)


# Runs server.py as a program, with a simulated speaker and on free ports
PROGRAM = """
import http.server, runpy, sys
sys.path.insert(0, '.')
import soco
import src.discovery, src.zone
from tests.mock_sonos import MockSonos
speaker = MockSonos('127.0.0.1', song_duration=None)
src.zone.reachable = lambda speaker, timeout=2.0: True
src.discovery.find_coordinator = lambda: speaker
src.discovery.find_zone = lambda uids: speaker if uids == ['test_uid'] else None
soco.SoCo = lambda ip: speaker
ports = {8001: int(sys.argv[1]), 54000: 0}
class Server(http.server.HTTPServer):
    def __init__(self, address, handler):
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
        wait_for(lambda: get('/state'), timeout=20)
        return program

    program = start()
    try:
        get('/playlist/list.m3u')
        wait_for(lambda: get('/queuedepth') == {'queuedepth': 2})
        playing, queue = get('/playing'), get('/queue')
        saved = tmp_path / 'data' / 'queue.json'
        wait_for(lambda: saved.exists() and len(json.loads(saved.read_text())['queue']) == 2)
        wait_for(lambda: 'PLAYING' in (tmp_path / 'data' / 'playback.json').read_text())
        program.send_signal(signal.SIGKILL)
        program.wait(timeout=5)
        program = start()
        wait_for(lambda: get('/state')['state'] == 'PLAYING')
        assert playing and get('/playing') == playing and get('/queue') == queue
    finally:
        program.kill()
        program.wait(timeout=5)
