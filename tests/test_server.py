"""
Tests for server.py over HTTP (no Sonos hardware needed).
"""

import http.client
import json
import re
import socket
import sys
import threading
import time
from pathlib import Path

import pytest
import requests
import soco

from tests.mock_sonos import MockSonos
from tests.test_zone import Group, Speaker


@pytest.fixture
def media(tmp_path):
    """Media folder with a music database, a playlist and one song file"""
    tracks = {str(n): {'song': f'Song {n}', 'artist': 'Artist', 'length': '3:00', 'key': f'k{n}',
                       'path': [f'/a b/{n}.mp3']} for n in (1, 2)}
    files = {
        'db': {'1': {'key': 1, 'title': 'Album', 'artist': 'Artist', 'thumbfile': '',
                     'added': 1, 'tracks': tracks}},
        'db.songkey': {'k1': ['1'], 'k2': ['1']},
        'db.added': {'1': '1'}, 'db.albums': {'Album': ['1']}, 'db.artists': {}, 'db.songs': {},
    }
    for name, content in files.items():
        (tmp_path / f'{name}.json').write_text(json.dumps(content))
    (tmp_path / 'a b').mkdir()
    (tmp_path / 'a b' / '1.mp3').write_bytes(b'0123456789')
    (tmp_path / 'list.m3u').write_text('#EXTM3U\n#EXTINF:10,Artist - Listed\n/a b/1.mp3\n')
    return tmp_path


@pytest.fixture
def server(monkeypatch, media):
    sonos = MockSonos(song_duration=None)
    monkeypatch.setenv('MEDIAPATH', str(media))
    monkeypatch.setenv('M3UPATH', str(media))
    monkeypatch.setattr('src.discovery.find_coordinator', lambda: sonos)
    monkeypatch.setattr('src.discovery.discover_speakers', lambda: [sonos])
    monkeypatch.setattr(soco, 'SoCo', lambda ip: sonos)
    monkeypatch.delitem(sys.modules, 'server', raising=False)
    import server
    server.load_db()
    yield server
    server.controller.stop()
    sys.modules.pop('server', None)


def serve(server, handler):
    """Run a handler on a free port; returns the HTTP server and its base URL."""
    httpd = server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f'http://127.0.0.1:{httpd.server_port}'


@pytest.fixture
def get(server):
    """GET a path from the API and return the decoded JSON"""
    httpd, base = serve(server, server.apihandler)
    yield lambda path: requests.get(base + path, timeout=5).json()
    httpd.shutdown()
    httpd.server_close()


def wait_for(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


def test_album_add_plays_from_loaded_database(server, get):
    assert get('/albumadd/1') == {'Response': 'Added 2 Songs'}
    wait_for(lambda: get('/playing').get('title') == 'Song 1')
    assert get('/playing')['path'] == (
        f'http://{server.MEDIAHOST}:{server.MEDIAPORT}/a%20b/1.mp3')
    wait_for(lambda: [song['title'] for song in get('/queue')] == ['Song 2'])
    assert get('/queuedepth') == {'queuedepth': 1}


@pytest.mark.parametrize('path, title', [('/addsong/k2', 'Song 2'), ('/playlist/list.m3u', 'Listed')])
def test_adding_music_starts_playback(get, path, title):
    assert get(path)['Response'].startswith('Added 1 Song')
    wait_for(lambda: get('/playing').get('title') == title)


def test_playback_controls_update_state(get):
    get('/albumadd/1')
    wait_for(lambda: get('/state')['state'] == 'PLAYING')
    for path, state in [('/pause', 'PAUSED'), ('/play', 'PLAYING'), ('/stop', 'STOPPED')]:
        get(path)
        wait_for(lambda: get('/state')['state'] == state)
    get('/next')
    wait_for(lambda: get('/playing').get('title') == 'Song 2')


def test_settings(get):
    get('/volume/33')
    wait_for(lambda: get('/state')['volume'] == 33)
    get('/toggle/repeat')
    get('/toggle/shuffle')
    wait_for(lambda: get('/state')['repeat'] and get('/state')['shuffle'])
    get('/queue/clear')
    assert get('/stats')['tinysonos']


def test_speakers(get):
    speakers = get('/speakers')
    assert speakers['Test Speaker']['coordinator'] is True
    assert speakers['Test Speaker']['state'] is True


def test_no_speakers_answer(server, get, monkeypatch):
    """The current zone is kept when discovery finds nothing"""
    monkeypatch.setattr(server, 'find_coordinator', lambda: None)
    monkeypatch.setattr(server, 'discover_speakers', lambda: [])
    zone = server.zone
    server.sonos.online = False
    assert get('/rescan') == {'Response': 'OK', 'zone': zone}
    assert get('/speakers') == {}
    assert get('/state')['zone'] == zone


def test_rescan_keeps_a_zone_that_answers(server, get, monkeypatch):
    other = MockSonos(ip_address='10.0.0.2')
    monkeypatch.setattr(server, 'find_coordinator', lambda: other)
    before = server.zone
    assert get('/rescan') == {'Response': 'OK', 'zone': before}


def test_rescan_moves_playback_if_the_zone_is_gone(server, get, monkeypatch):
    other = MockSonos(ip_address='10.0.0.2', song_duration=None)
    get('/albumadd/1')
    wait_for(lambda: get('/playing').get('title') == 'Song 1')
    monkeypatch.setattr(server, 'find_coordinator', lambda: other)
    monkeypatch.setattr(soco, 'SoCo', lambda ip: other)
    server.sonos.online = False
    assert get('/rescan') == {'Response': 'OK', 'zone': '10.0.0.2'}
    wait_for(lambda: other.state == 'PLAYING')
    assert server.controller.sonos is other
    assert get('/playing')['title'] == 'Song 1'


def test_setzone_to_a_dead_speaker_changes_nothing(server, get, monkeypatch):
    dead = MockSonos(ip_address='10.0.0.2')
    dead.online = False
    monkeypatch.setattr(soco, 'SoCo', lambda ip: dead)
    before = server.zone, server.sonos
    assert 'does not answer' in get('/setzone/10.0.0.2')['Error']
    assert (server.zone, server.sonos) == before
    assert server.controller.sonos is before[1]


@pytest.fixture
def silence(monkeypatch, media, tmp_path):
    """Starts a server when no speaker answers yet. Speakers added to the list are found."""
    house, servers = [], []
    monkeypatch.setenv('MEDIAPATH', str(media))
    monkeypatch.setenv('DATAPATH', str(tmp_path / 'data'))
    monkeypatch.setattr('src.discovery.discover_speakers', lambda *args: list(house))
    monkeypatch.setattr(soco, 'SoCo', lambda ip: next(speaker for speaker in house if speaker.ip_address == ip))

    def start(zone=(), queue=None, state='STOPPED', playing=None, patience=0.5):
        if zone:
            (tmp_path / 'data').mkdir()
            songs = [{'title': title, 'path': f'http://x/{title}.mp3', 'qid': n + 1} for n, title in enumerate(queue or [])]
            for name, content in (('queue', {'media': 'http://x', 'playing': playing or {}, 'queue': songs}),
                                  ('playback', {'state': state, 'repeat': False, 'shuffle': False, 'qid': (playing or {}).get('qid'),
                                                'position': '0:01:00' if playing else '', 'zone': list(zone)})):
                (tmp_path / 'data' / f'{name}.json').write_text(json.dumps({'version': 1, **content}))
        monkeypatch.delitem(sys.modules, 'server', raising=False)
        import server
        look = server.look_for_speakers
        server.look_for_speakers = lambda: look(patience=patience, interval=0.1)
        server.load_db()
        server.restore_queue()
        servers.append((server, serve(server, server.apihandler)))
        base = servers[-1][1][1]
        return server, lambda path: requests.get(base + path, timeout=5).json()
    yield house, start
    for server, (httpd, _) in servers:
        httpd.shutdown()
        httpd.server_close()
        server.queue_memory.stop()
        server.controller.stop()
    sys.modules.pop('server', None)


def speaker_at(ip, uid):
    speaker = MockSonos(ip, player_name=uid, song_duration=None)
    speaker.uid = uid
    return speaker


def test_page_opens_without_a_speaker(silence, caplog):
    house, start = silence
    server, get = start()
    assert any('No Sonos speakers found' in record.message for record in caplog.records)
    assert get('/state') == {'state': 'STOPPED', 'zone': None, 'repeat': False, 'shuffle': False, 'volume': None, 'waiting': False}
    assert get('/speakers') == {} and 'uri' not in get('/current')
    assert get('/rescan') == {'Response': 'OK', 'zone': None}
    assert get('/albumlist/')[0]['title'] == 'Album'
    for path in ('/volumeup', '/play', '/pause', '/stop', '/next', '/prev', '/disconnect', '/seek/5'):
        assert get(path) == {'Response': 'OK'}
    # What is added waits, however long it takes
    get('/albumadd/1')
    wait_for(lambda: get('/state')['waiting'])
    get('/queue/clear')
    wait_for(lambda: not get('/state')['waiting'])      # Nothing is left to start
    get('/queue/undo')
    wait_for(lambda: get('/state')['waiting'])
    assert any('no speaker was found yet' in record.message for record in caplog.records)
    time.sleep(0.8)
    assert get('/queuedepth') == {'queuedepth': 2}
    kitchen = speaker_at('10.0.0.5', 'kitchen')
    house.append(kitchen)
    wait_for(lambda: kitchen.get_call_count('play_uri') == 1)
    wait_for(lambda: get('/playing').get('title') == 'Song 1')
    assert get('/state')['zone'] == '10.0.0.5' and get('/state')['volume'] == 50 and not get('/state')['waiting']
    kitchen.join = None     # It leads the zone already
    assert 'Error' not in get('/speaker_join/10.0.0.5')['Response']
    assert get('/speakers')['kitchen']['state'] is True


def test_music_that_waits_is_only_for_the_room_of_the_last_run(silence):
    house, start = silence
    server, get = start(zone=['bath'], queue=['a', 'b'])
    get('/play')
    wait_for(lambda: get('/state')['state'] == 'PLAYING')
    kitchen, bath = speaker_at('10.0.0.5', 'kitchen'), speaker_at('10.0.0.6', 'bath')
    house.append(kitchen)
    time.sleep(0.8)     # Also after the time for the last run is over
    assert get('/rescan')['zone'] is None and server.controller.needs_speaker()
    assert list(get('/speakers')) == ['kitchen'] and not get('/speakers')['kitchen']['state']
    house.append(bath)
    wait_for(lambda: bath.get_call_count('play_uri') == 1)
    assert get('/state')['zone'] == '10.0.0.6' and not kitchen.get_call_count('play_uri')


@pytest.mark.parametrize('command', ['/speaker_join/10.0.0.5', '/setzone/10.0.0.5'])
def test_someone_picks_the_first_speaker(silence, command):
    house, start = silence
    server, get = start(zone=['bath'], queue=['a', 'b'])
    get('/play')
    wait_for(lambda: get('/state')['state'] == 'PLAYING')
    kitchen = speaker_at('10.0.0.5', 'kitchen')
    house.append(kitchen)
    assert get(command)['Response'] == 'OK'
    wait_for(lambda: kitchen.get_call_count('play_uri') == 1)


def test_another_room_is_used_if_nothing_waits(silence):
    """The room of the last run comes first, as long as someone has not used the other one"""
    house, start = silence
    server, get = start(zone=['bath'], queue=['a', 'b'], patience=10)
    kitchen, bath = speaker_at('10.0.0.5', 'kitchen'), speaker_at('10.0.0.6', 'bath')
    house.append(kitchen)
    wait_for(lambda: get('/state')['zone'] == '10.0.0.5')
    house.append(bath)
    wait_for(lambda: get('/state')['zone'] == '10.0.0.6')
    time.sleep(0.3)
    assert get('/state')['state'] == 'STOPPED' and get('/queuedepth') == {'queuedepth': 2}
    assert not kitchen.get_call_count('play_uri') and not bath.get_call_count('play_uri')


def test_time_for_the_last_room_starts_with_the_first_speaker(silence):
    """All speakers can be away for long, for example until the router is back"""
    house, start = silence
    server, get = start(zone=['bath'], queue=['a'], patience=2)
    time.sleep(2.3)
    house.append(speaker_at('10.0.0.5', 'kitchen'))
    wait_for(lambda: get('/state')['zone'] == '10.0.0.5')
    time.sleep(0.4)
    house.append(speaker_at('10.0.0.6', 'bath'))
    wait_for(lambda: get('/state')['zone'] == '10.0.0.6')


def test_everywhere_keeps_all_rooms(silence, monkeypatch):
    """The page joins one speaker after the other, faster than the controller changes to the first one"""
    house, start = silence
    server, get = start()
    joined = []
    for ip, name in (('10.0.0.5', 'kitchen'), ('10.0.0.7', 'living'), ('10.0.0.8', 'office')):
        speaker = speaker_at(ip, name)
        speaker.join = lambda leader, name=name: joined.append((name, leader.uid))
        house.append(speaker)
    with monkeypatch.context() as slow:
        slow.setattr(server.controller, 'needs_speaker', lambda: True)
        for speaker in list(house):
            assert 'Error' not in str(get(f'/speaker_join/{speaker.ip_address}'))
    assert joined == [('living', 'kitchen'), ('office', 'kitchen')]


@pytest.mark.parametrize('stopped', [False, True])
def test_play_waits_for_the_paused_song(silence, stopped):
    house, start = silence
    server, get = start(zone=['bath'], state='PAUSED', playing={'title': 'p', 'path': 'http://x/p.mp3', 'qid': 9})
    wait_for(lambda: get('/state')['state'] == 'PAUSED')
    get('/play')
    wait_for(lambda: get('/state')['state'] == 'PLAYING')
    if stopped:     # From the start then, as after any other stop
        get('/stop')
        wait_for(lambda: get('/state')['state'] == 'STOPPED')
        get('/play')
        wait_for(lambda: get('/state')['state'] == 'PLAYING')
    bath, seeks = speaker_at('10.0.0.6', 'bath'), []
    bath.seek = lambda position: seeks.append(position)
    house.append(bath)
    wait_for(lambda: bath.get_call_count('play_uri') == 1)
    wait_for(lambda: get('/playing').get('title') == 'p')
    assert seeks == ([] if stopped else ['0:01:00'])


def test_paused_song_that_waits_keeps_its_position_over_a_restart(silence):
    house, start = silence
    server, get = start(zone=['bath'], state='PAUSED', queue=['a'], playing={'title': 'p', 'path': 'http://x/p.mp3', 'qid': 9})
    get('/toggle/repeat')
    get('/play')
    wait_for(lambda: get('/state')['waiting'])
    time.sleep(0.3)
    server.queue_memory.stop()
    server.controller.stop()
    server, get = start()
    wait_for(lambda: get('/state')['waiting'])      # Goes on by itself
    assert get('/playing')['title'] == 'p' and [song['title'] for song in get('/queue')] == ['a', 'p']
    bath, seeks = speaker_at('10.0.0.6', 'bath'), []
    bath.seek = lambda position: seeks.append(position)
    house.append(bath)
    wait_for(lambda: seeks == ['0:01:00'], 15)
    assert bath.get_call_count('play_uri') == 1


@pytest.mark.parametrize('cleared', [False, True])
def test_music_added_without_a_speaker_starts_after_another_restart(silence, caplog, cleared):
    house, start = silence
    server, get = start()
    get('/albumadd/1')
    wait_for(lambda: get('/state')['state'] == 'PLAYING')
    time.sleep(0.3)
    server.queue_memory.stop()
    server.controller.stop()
    server, get = start()
    wait_for(lambda: get('/state')['waiting'])
    get('/queue/clear')
    wait_for(lambda: not get('/state')['waiting'])
    if cleared:
        house.append(speaker_at('10.0.0.5', 'kitchen'))
        wait_for(lambda: get('/state')['zone'])
        time.sleep(0.3)
        assert get('/state')['state'] == 'STOPPED'      # Nothing is left to start
        return
    get('/queue/undo')
    time.sleep(0.3)
    assert not any('does not answer' in record.message for record in caplog.records)     # There is none to ask yet
    kitchen = speaker_at('10.0.0.5', 'kitchen')
    house.append(kitchen)
    wait_for(lambda: kitchen.get_call_count('play_uri') == 1, 15)


def test_first_speaker_is_only_used_once(silence):
    """The search can find two at the same moment, or someone picks a room meanwhile"""
    house, start = silence
    house.append(speaker_at('10.0.0.5', 'kitchen'))
    server, get = start()
    server.controller.speaker_found(speaker_at('10.0.0.6', 'bath'))
    wait_for(lambda: server.controller.stats['commands_processed'] >= 2)
    assert server.controller.sonos is house[0]


def test_other_app_is_stopped_after_the_speakers_were_grouped(server, get, monkeypatch):
    """The controller does not follow changes while it is stopped"""
    groups = []
    kitchen, living = Speaker('kitchen', groups), Speaker('living', groups)
    groups += [Group(kitchen, [kitchen]), Group(living, [living])]
    monkeypatch.setattr(soco, 'SoCo', lambda ip: {'kitchen': kitchen, 'living': living}[ip])
    server.controller.sonos = kitchen
    server.zone_changed(kitchen)
    kitchen.join(living)
    living.state, living.current_uri = 'PLAYING', 'x-spotify:1'
    assert get('/location')['sonos_state'] == 'PLAYING'
    assert get('/disconnect') == {'Response': 'OK'}
    assert living.state == 'STOPPED'


def test_network_that_starts_later(server, monkeypatch, caplog):
    tries = []

    class Socket(socket.socket):
        def connect(self, address):
            tries.append(address)
            if len(tries) < 3:
                raise OSError(101, 'Network unreachable')

        def getsockname(self):
            return ('10.0.0.1', 1)
    monkeypatch.setattr(server.socket, 'socket', Socket)
    assert server.detect_ip_address(interval=0) == '10.0.0.1'
    assert sum('Waiting for the network' in record.message for record in caplog.records) == 1


def raw(server, path):
    httpd, base = serve(server, server.apihandler)
    try:
        return requests.get(base + path, timeout=5)
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize('path', ['/nothing', '/old.html', '/queue/undo/x', '/state?x=1', '/../server.py', '/queue/'])
def test_unknown_addresses(server, path):
    errors = server.serverstats['errors']
    answer = raw(server, path)
    assert (answer.status_code, answer.text) == (404, '404 Error')
    wait_for(lambda: server.serverstats['errors'] == errors + 1)


def test_a_speaker_that_fails_gives_an_error(server, monkeypatch):
    """Not JSON, so that programs which only read JSON notice it as well"""
    def fails(self):
        raise requests.exceptions.ConnectionError('gone')
    monkeypatch.setattr(type(server.sonos.group), 'volume', property(fails))
    answer = raw(server, '/state')
    assert (answer.status_code, answer.text) == (500, '500 Error')


def test_errors_are_counted(server):
    for path, count in (('/addsong/none', 1), ('/speaker_unjoin/x', 1), ('/state', 0), ('/search/Error', 0), ('/', 0)):
        errors, gets = server.serverstats['errors'], server.serverstats['gets']
        if path == '/speaker_unjoin/x':
            server.sonos.unjoin = None      # Fails
        assert raw(server, path).status_code == 200
        wait_for(lambda: server.serverstats['gets'] == gets + 1)
        assert server.serverstats['errors'] == errors + count


def test_every_documented_address_is_answered(server):
    text = (Path(__file__).parent.parent / 'API.md').read_text()
    documented = {re.sub(r'\{.*', '', path) for path in re.findall(r'^#### GET (/\S+)', text, re.MULTILINE)}
    answered = {*server.GET, *server.GET_BELOW, *server.GET_ADDING, '/events', '/album-art/'}
    assert len(documented) > 40 and documented <= answered
    assert answered - documented <= {'/listm3u', '/queue/undo', '/queue/undo/', '/queue/remove/', '/queue/play/', '/queue/move/'}


def test_library(get):
    assert get('/playlists') == ['list.m3u']
    assert get('/showplaylist/list.m3u')[0]['title'] == 'Listed'
    assert get('/album/1')['title'] == 'Album'
    assert get('/album/999') is None
    assert get('/albumlist/al')[0]['tracks'] == 2
    assert get('/albums/recent')[0]['songs'] == 2
    assert get('/albums/all')[0]['songs'] == 2


def test_media_server_drops_prefix_and_supports_ranges(server):
    httpd, base = serve(server, server.mediahandler)
    try:
        response = requests.get(f'{base}/media/a%20b/1.mp3', headers={'Range': 'bytes=2-4'}, timeout=5)
        assert (response.status_code, response.content) == (206, b'234')
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_events_stream_reports_state_changes(server):
    httpd, base = serve(server, server.apihandler)
    try:
        with requests.get(f'{base}/events', stream=True, timeout=5) as stream:
            assert stream.headers['Content-Type'] == 'text/event-stream'
            lines = stream.iter_lines(chunk_size=1, decode_unicode=True)
            assert any(line == 'event: connected' for line in lines)
            requests.get(f'{base}/toggle/repeat', timeout=5)
            assert any(line == 'event: playback_state' for line in lines)
            assert json.loads(next(lines).removeprefix('data: '))['repeat'] is True
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize('route', ['/showplaylist/', '/playlist/'])
@pytest.mark.parametrize('name', ['../secret.txt', '../secret.m3u', '%2e%2e/secret.m3u', 'x/../../secret.m3u', '{root}/secret.m3u',
                                  'db.json', 'none.m3u', '', '..', 'a%00.m3u'])
def test_only_playlists_of_the_folder_can_be_read(server, media, monkeypatch, route, name):
    inside = media / 'lists'
    inside.mkdir()
    monkeypatch.setattr(server, 'M3UPATH', str(inside))
    for file in ('secret.txt', 'secret.m3u'):
        (media / file).write_text('#EXTM3U\n/secret\n')
    (inside / 'db.json').write_text('{}\n/secret\n')
    httpd, _ = serve(server, server.apihandler)
    connection = http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=5)
    connection.request('GET', route + name.format(root=media))     # requests would clean up the path
    assert json.loads(connection.getresponse().read()) == {'Error': 'Playlist not found'}
    httpd.shutdown()
    httpd.server_close()
    assert server.adapter.get_queue_copy() == []


def test_playlist_in_a_subfolder(server, media, get):
    (media / 'more').mkdir()
    (media / 'more' / 'x.m3u8').write_text('#EXTM3U\n#EXTINF:10,Artist - Deep\n/a b/1.mp3\n')
    assert get('/showplaylist/more/x.m3u8')[0]['title'] == 'Deep'


def test_albums_are_found_by_the_start_of_their_title(get):
    assert get('/albumlist/AL')[0]['title'] == 'Album' and get('/albumlist/lb') == []


def test_playlist_is_shuffled(server, media, get, monkeypatch):
    (media / 'list.m3u').write_text('/1.mp3\n/2.mp3\n/3.mp3\n')
    monkeypatch.setattr(server.random, 'shuffle', lambda songs: songs.reverse())
    get('/toggle/shuffle')
    wait_for(lambda: get('/state')['shuffle'])
    get('/playlist/list.m3u')
    wait_for(lambda: get('/playing').get('path', '').endswith('/3.mp3'))


def test_volume_of_one_speaker(server, get):
    for wanted, volume in (('20', 20), ('up', 21), ('down', 20), ('mute', 0)):
        assert get(f'/speaker_vol/192.168.1.100/{wanted}') == {'Response': 'OK'}
        assert server.sonos.volume == volume


@pytest.mark.parametrize('address', ['/volume/', '/speaker_vol/192.168.1.100/'])
def test_a_volume_that_does_not_exist_changes_nothing(server, get, address):
    before = get('/state')['volume']
    for wanted in ('abc', '-1', '2.5', ''):
        assert get(address + wanted) == {'Error': 'The volume must be a number, up, down or mute'}
    get('/volume/up')       # The controller works in order: the others would have come first
    wait_for(lambda: get('/state')['volume'] != before)
    assert get('/state')['volume'] == before + 1


def test_missing_playlist_folder_leaves_the_albums(server, get, monkeypatch):
    monkeypatch.setattr(server, 'M3UPATH', '/does/not/exist')
    assert get('/playlists') == []
    assert len(get('/albumlist/')) == 1


def test_playlists_are_in_the_music_folder_by_default(monkeypatch, media):
    sonos = MockSonos(song_duration=None)
    monkeypatch.setenv('MEDIAPATH', str(media))
    monkeypatch.delenv('M3UPATH', raising=False)
    monkeypatch.setattr('src.discovery.find_coordinator', lambda: sonos)
    monkeypatch.delitem(sys.modules, 'server', raising=False)
    import server
    try:
        assert server.M3UPATH == str(media)
    finally:
        server.controller.stop()
        sys.modules.pop('server', None)
