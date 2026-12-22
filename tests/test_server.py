"""
Tests for server.py over HTTP (no Sonos hardware needed).
"""

import json
import sys
import threading
import time

import pytest
import requests
import soco

from tests.mock_sonos import MockSonos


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


def test_startup_without_speaker_exits(monkeypatch):
    monkeypatch.setattr('src.discovery.find_coordinator', lambda: None)
    monkeypatch.delitem(sys.modules, 'server', raising=False)
    with pytest.raises(SystemExit) as error:
        import server  # noqa: F401
    assert error.value.code == 1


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
