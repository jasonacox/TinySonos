"""
Tests for playlists: M3U files, changes from several screens, and the PIN.
"""

import json
import os
import threading

import pytest
import requests

from src.pin import Pin
from src.playlists import Playlists, PlaylistError, format_m3u, parse_m3u, song_path
from tests.test_server import media, serve, server, wait_for  # noqa: F401  (fixtures)


def song(name, **more):
    return {'path': f'/_music/a b/{name}.mp3', 'title': name, 'artist': 'Artist', 'album': 'Album',
            'albumartist': None, 'length': 200, 'akey': '7', 'skey': f'k{name}', **more}


@pytest.fixture
def lists(tmp_path):
    """Playlists in a folder next to the music"""
    (tmp_path / 'own').mkdir()
    changes = []
    result = Playlists(lambda: str(tmp_path / 'own'), str(tmp_path / 'music'), lambda: ['Theirs.m3u'], lambda: changes.append(1))
    result.changes, result.dir = changes, tmp_path / 'own'
    return result


def titles(lists, file):
    return [entry['title'] for entry in lists.read(file)['songs']]


# -- M3U files ---------------------------------------------------------------

ODD = [song('1', title='A - B - C', artist='X - Y'), song('2', title='Line\nbreak', path='/_music/new\nline.mp3'),
       song('3', title='\u2028 \x85 \u00fc \u65e5\u672c', path='/_music/\u2028\x85#%.mp3'), song('4', title=None, artist=None, length='3:20'),
       song('5', length=None, akey=None, skey=None), song('6', path='/_music/ space .mp3'), song('7', path='/_music/#1.mp3'),
       song('8', path='/_music/bad\udcff.mp3')]


@pytest.mark.parametrize('folder', ['/data/playlists', '/music', '/music/my lists'])
def test_every_song_comes_back_as_it_was(folder):
    read = parse_m3u(format_m3u(ODD, folder, '/music').decode(), folder, '/music')
    assert [{key: value for key, value in entry.items() if key != 'id'} for entry in read] == ODD


@pytest.mark.parametrize('folder, path', [('/data/playlists', '/music/a b/1.mp3'), ('/music', './a b/1.mp3'),
                                          ('/music/lists', './../a b/1.mp3'), ('/music2', '/music/a b/1.mp3')])
def test_other_programs_can_use_the_file(folder, path):
    lines = format_m3u([song('1')], folder, '/music').decode().splitlines()
    assert lines[0] == '#EXTM3U'
    assert lines[1] == '#EXTINF:200,Artist - 1'
    assert lines[-1] == path
    assert all(line.startswith('#') for line in lines[:-1])


@pytest.mark.parametrize('line, path', [
    ('/volume1/x.mp3', '/volume1/x.mp3'), ('x.mp3', '/_music/lists/x.mp3'), ('../a/x.mp3', '/_music/a/x.mp3'),
    ('..a/x.mp3', '/_music/lists/..a/x.mp3'), ('../../secret.mp3', '../../secret.mp3'), ('http://radio/x', 'http://radio/x'),
    ('C:\\x.mp3', 'C:\\x.mp3')])
def test_paths_can_be_relative_to_the_playlist(line, path):
    assert parse_m3u('#EXTM3U\n' + line, '/music/lists', '/music')[0]['path'] == path


def test_files_of_other_programs():
    text = '#EXTM3U\r\n#EXTINF:12,Artist - Song - Live\r\n#PLEX ALBUM=33,SONG=38\r\n#EXTALB:Album\r\n/x.mp3\r\n\r\n#EXTINF:broken\r\n#other\r\n/y.mp3'
    first, second = parse_m3u(text)
    assert first == {'id': 0, 'length': '12', 'title': 'Song - Live', 'path': '/x.mp3', 'album': 'Album', 'artist': 'Artist',
                     'albumartist': None, 'skey': 38, 'akey': 33}
    assert (second['id'], second['path'], second['artist']) == (1, '/y.mp3', None)
    assert [entry['path'] for entry in parse_m3u('/without/header.mp3\n/2.mp3')] == ['/without/header.mp3', '/2.mp3']


def test_only_line_ends_end_a_line():
    assert [entry['path'] for entry in parse_m3u('/a\u2028b\x85c\x0bd.mp3\r\n/2.mp3')] == ['/a\u2028b\x85c\x0bd.mp3', '/2.mp3']


@pytest.mark.parametrize('comment', ['x', '[]', '{}', '{"path": 5}', '{"path": "http://x"}', '{"path": "/x", "title": {}}'])
def test_broken_comment_falls_back_to_the_line(comment):
    assert parse_m3u(f'#EXTM3U\n#TINYSONOS:{comment}\n/real.mp3')[0]['path'] == '/real.mp3'


def test_cover_key_can_not_be_a_path():
    comment = json.dumps({'path': '/x.mp3', 'akey': '../../secret'})
    assert parse_m3u(f'#TINYSONOS:{comment}\n/x.mp3')[0]['akey'] is None


def test_old_encodings(lists):
    (lists.dir / 'old.m3u').write_bytes('#EXTM3U\n/B\u00fccher.mp3\n'.encode('latin-1'))
    (lists.dir / 'bom.m3u').write_bytes('\ufeff#EXTM3U\n/B\u00fccher.mp3\n'.encode())
    assert [lists.read(file)['songs'][0]['path'] for file in ('old.m3u', 'bom.m3u')] == ['/B\u00fccher.mp3'] * 2


def test_path_from_queue():
    assert song_path('http://10.0.0.1:54000/_music/a%20b/%23%3F1.mp3') == '/_music/a b/#?1.mp3'


# -- Changes -----------------------------------------------------------------

def test_create_add_and_sort(lists):
    assert lists.create('  Dinner   music ', [song('1')]) == {'file': 'Dinner music.m3u8', 'added': 1}
    lists.add('Dinner music.m3u8', [song('2'), song('3')])
    rev = lists.read('Dinner music.m3u8')['rev']
    lists.move('Dinner music.m3u8', rev, 2, 0)
    assert titles(lists, 'Dinner music.m3u8') == ['3', '1', '2']
    lists.move('Dinner music.m3u8', lists.read('Dinner music.m3u8')['rev'], 0, 2)
    assert titles(lists, 'Dinner music.m3u8') == ['1', '2', '3']
    assert len(lists.changes) == 4
    assert os.listdir(lists.dir) == ['Dinner music.m3u8']


@pytest.mark.parametrize('name, file', [('AC/DC', 'AC-DC'), ('../../x', '-..-x'), ('..', None), ('', None), (None, None), ('.', None),
                                        ('a\x00b\nc', 'a b c'), ('x' * 81, None), ('\u65e5' * 80, None), ('.hidden', 'hidden')])
def test_names_are_safe_file_names(lists, name, file):
    if file:
        assert lists.create(name, [])['file'] == file + '.m3u8'
        assert os.listdir(lists.dir) == [file + '.m3u8']
    else:
        with pytest.raises(PlaylistError):
            lists.create(name, [])
        assert os.listdir(lists.dir) == []


@pytest.mark.parametrize('name', ['Rock', 'rock', 'theirs', 'Theirs'])
def test_names_are_used_once(lists, name):
    lists.create('Rock', [song('1')])
    with pytest.raises(PlaylistError, match='already'):
        lists.create(name, [])
    lists.create('Other', [])
    if name != 'Rock':
        with pytest.raises(PlaylistError, match='already'):
            lists.rename('Other.m3u8', name)
    assert titles(lists, 'Rock.m3u8') == ['1']


def test_rename(lists):
    lists.create('rock', [song('1')])
    assert lists.rename('rock.m3u8', 'Rock') == {'file': 'Rock.m3u8'}
    assert lists.files() == ['Rock.m3u8']
    assert lists.rename('Rock.m3u8', 'Rock') == {'file': 'Rock.m3u8'}
    assert titles(lists, 'Rock.m3u8') == ['1']


def test_delete_and_undo(lists):
    lists.create('Rock', [song('1')])
    before = (lists.dir / 'Rock.m3u8').read_bytes()
    undo = lists.delete('Rock.m3u8')['undo']
    assert lists.files() == []
    assert lists.undo(undo) == {'file': 'Rock.m3u8'}
    assert (lists.dir / 'Rock.m3u8').read_bytes() == before
    with pytest.raises(PlaylistError, match='no longer'):
        lists.undo(undo)


def test_undo_of_delete_does_not_replace_a_new_playlist(lists):
    lists.create('Rock', [song('1')])
    undo = lists.delete('Rock.m3u8')['undo']
    lists.create('Rock', [song('2')])
    with pytest.raises(PlaylistError, match='already'):
        lists.undo(undo)
    assert titles(lists, 'Rock.m3u8') == ['2']


def test_undo_of_remove_keeps_later_changes(lists):
    lists.create('Rock', [song('1'), song('2')])
    undo = lists.remove('Rock.m3u8', lists.read('Rock.m3u8')['rev'], 0)['undo']
    lists.add('Rock.m3u8', [song('3')])
    with pytest.raises(PlaylistError, match='changed since'):
        lists.undo(undo)
    assert titles(lists, 'Rock.m3u8') == ['2', '3']
    undo = lists.remove('Rock.m3u8', lists.read('Rock.m3u8')['rev'], 1)['undo']
    lists.undo(undo)
    assert titles(lists, 'Rock.m3u8') == ['2', '3']


def test_undo_memory_is_limited(lists):
    lists.create('Rock', [])
    undos = []
    for _ in range(lists.UNDO + 1):
        undos.append(lists.delete('Rock.m3u8')['undo'])
        lists.create('Rock', [])
    lists.delete('Rock.m3u8')
    with pytest.raises(PlaylistError, match='no longer'):
        lists.undo(undos[0])
    lists.undo(undos[-1])


def test_second_screen_can_not_hit_the_wrong_song(lists):
    lists.create('Rock', [song('1'), song('2'), song('3')])
    seen = lists.read('Rock.m3u8')['rev']
    lists.remove('Rock.m3u8', seen, 0)
    for action in (lambda: lists.remove('Rock.m3u8', seen, 0), lambda: lists.move('Rock.m3u8', seen, 0, 1)):
        with pytest.raises(PlaylistError, match='another screen'):
            action()
    assert titles(lists, 'Rock.m3u8') == ['2', '3']


@pytest.mark.parametrize('index', [-1, 2, None, '0', True, 0.0])
def test_only_songs_of_the_playlist(lists, index):
    lists.create('Rock', [song('1'), song('2')])
    rev = lists.read('Rock.m3u8')['rev']
    with pytest.raises(PlaylistError):
        lists.remove('Rock.m3u8', rev, index)
    with pytest.raises(PlaylistError):
        lists.move('Rock.m3u8', rev, 0, index)
    assert titles(lists, 'Rock.m3u8') == ['1', '2']


def test_only_own_playlists_are_changed(lists):
    outside = lists.dir.parent / 'outside.m3u8'
    outside.write_text('#EXTM3U\n/1.mp3\n')
    for file in ('../outside.m3u8', str(outside), 'Theirs.m3u', '', None, [], {}):
        for action in (lambda: lists.delete(file), lambda: lists.add(file, [song('1')]), lambda: lists.rename(file, 'x'),
                       lambda: lists.remove(file, '', 0)):
            with pytest.raises(PlaylistError):
                action()
    assert outside.read_text() == '#EXTM3U\n/1.mp3\n'
    assert lists.changes == []


def test_failed_write_keeps_the_playlist(lists, monkeypatch):
    lists.create('Rock', [song('1')])
    before = (lists.dir / 'Rock.m3u8').read_bytes()

    def full(fd):
        raise OSError('No space left on device')
    monkeypatch.setattr(os, 'fsync', full)
    with pytest.raises(PlaylistError, match='could not be saved'):
        lists.add('Rock.m3u8', [song('2')])
    assert (lists.dir / 'Rock.m3u8').read_bytes() == before
    assert lists.files() == ['Rock.m3u8']


def test_size_limit(lists, monkeypatch):
    monkeypatch.setattr('src.playlists.MAX_SONGS', 2)
    lists.create('Rock', [song('1'), song('2')])
    with pytest.raises(PlaylistError, match='2 songs'):
        lists.add('Rock.m3u8', [song('3')])
    assert titles(lists, 'Rock.m3u8') == ['1', '2']


def test_no_change_is_lost_with_many_screens(lists):
    lists.create('Rock', [])
    threads = [threading.Thread(target=lambda n=n: [lists.add('Rock.m3u8', [song(f'{n}-{i}')]) for i in range(5)]) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(titles(lists, 'Rock.m3u8')) == sorted(f'{n}-{i}' for n in range(8) for i in range(5))


# -- PIN ---------------------------------------------------------------------

def test_no_pin_allows_everything():
    for pin in (None, '', ' '):
        assert not Pin(pin).needed and Pin(pin).valid
        assert Pin(pin).refuse(None, 'a') is None


@pytest.mark.parametrize('pin', ['123', 'abcd', '12 34', '\u0661\u0662\u0663\u0664', '1' * 13])
def test_unusable_pin_locks_instead_of_opening(pin):
    checker = Pin(pin)
    assert checker.needed and not checker.valid
    assert checker.refuse(pin, 'a') == 'Wrong PIN'


def test_wrong_pins_have_to_wait(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr('src.pin.time.monotonic', lambda: now[0])
    pin = Pin('1234')
    assert pin.refuse(None, 'a') == 'Enter the PIN'
    for _ in range(4):
        assert pin.refuse('0000', 'a') == 'Wrong PIN'
    assert pin.refuse('1234', 'a') is None      # Starts the count again
    for _ in range(5):
        assert pin.refuse('0000', 'a') == 'Wrong PIN'
    assert 'Wait' in pin.refuse('1234', 'a')
    assert pin.refuse('1234', 'b') is None      # Other devices are not affected
    now[0] += 61
    assert pin.refuse('1234', 'a') is None


# -- Requests ----------------------------------------------------------------

@pytest.fixture
def own(server, tmp_path_factory, monkeypatch):  # noqa: F811
    folder = tmp_path_factory.mktemp('own')
    monkeypatch.setattr(server, 'PLAYLISTPATH', str(folder))
    return folder


@pytest.fixture
def web(server, own):  # noqa: F811
    """GET a path, or POST a change to it"""
    httpd, base = serve(server, server.apihandler)

    def call(path, change=None, pin=None, **options):
        if change is None and not options:
            return requests.get(base + path, timeout=5).json()
        headers = {'X-TinySonos-PIN': pin} if pin else {}
        answer = requests.post(base + path, timeout=5, **{'headers': headers, **(options or {'json': change})})
        return answer.status_code, answer.json()
    yield call
    httpd.shutdown()
    httpd.server_close()


def test_from_library_to_playlist_to_speaker(server, web, own):  # noqa: F811
    assert web('/playlists/new', {'name': 'Mine', 'add': {'song': 'k2'}}) == (200, {'Response': 'OK', 'file': 'Mine.m3u8', 'added': 1})
    assert web('/playlists/add', {'file': 'Mine.m3u8', 'add': {'album': '1'}})[1]['added'] == 2
    assert web('/playlists/add', {'file': 'Mine.m3u8', 'add': {'playlist': 'list.m3u'}})[1]['added'] == 1
    assert web('/playlists') == ['Mine.m3u8', 'list.m3u']
    status = web('/playlists/status')
    assert status == {'playlists': [{'file': 'Mine.m3u8', 'editable': True}, {'file': 'list.m3u', 'editable': False}],
                      'editing': True, 'problem': '', 'pin': False}
    shown = web('/playlists/show/Mine.m3u8')
    assert [(entry['title'], entry['known']) for entry in shown['songs']] == [('Song 2', True), ('Song 1', True), ('Song 2', True), ('Listed', False)]
    assert shown['editable'] and shown['rev']
    assert web('/showplaylist/Mine.m3u8')[0]['title'] == 'Song 2'
    server.adapter.shuffle = False
    assert web('/playlist/Mine.m3u8') == {'Response': 'Added 4 Songs'}
    wait_for(lambda: web('/playing').get('title') == 'Song 2')
    assert web('/playing')['path'].endswith('/a%20b/2.mp3')
    wait_for(lambda: [entry['title'] for entry in web('/queue')] == ['Song 1', 'Song 2', 'Listed'])


def test_save_the_queue(server, web):  # noqa: F811
    assert web('/playlists/new', {'name': 'Q', 'add': {'queue': True}}) == (409, {'Error': 'The queue is empty'})
    web('/albumadd/1')
    wait_for(lambda: web('/playing').get('title') == 'Song 1' and len(web('/queue')) == 1)
    assert web('/playlists/new', {'name': 'Q', 'add': {'queue': True}})[1]['added'] == 2
    shown = web('/playlists/show/Q.m3u8')['songs']
    assert [(entry['title'], entry['path']) for entry in shown] == [('Song 1', '/a b/1.mp3'), ('Song 2', '/a b/2.mp3')]
    qid = web('/queue')[0]['qid']
    assert web('/playlists/add', {'file': 'Q.m3u8', 'add': {'queued': qid}})[1]['added'] == 1


@pytest.mark.parametrize('add', [{}, [], 'x', {'song': 'none'}, {'album': '99'}, {'queued': 99}, {'playlist': 'none.m3u'},
                                 {'playlist': '../list.m3u'}, {'other': 1}, {'song': 'k1', 'album': '1'}])
def test_unknown_music_is_not_added(web, own, add):
    web('/playlists/new', {'name': 'Mine'})
    status, answer = web('/playlists/add', {'file': 'Mine.m3u8', 'add': add})
    assert (status, list(answer)) == (409, ['Error'])
    assert web('/playlists/show/Mine.m3u8')['songs'] == []


def test_files_of_others_stay_as_they_are(web, media):  # noqa: F811
    before = (media / 'list.m3u').read_bytes()
    assert web('/playlists/delete', {'file': 'list.m3u'})[0] == 409
    assert web('/playlists/add', {'file': 'list.m3u', 'add': {'song': 'k1'}})[0] == 409
    assert web('/playlists/new', {'name': 'List'})[0] == 409
    assert (media / 'list.m3u').read_bytes() == before
    assert web('/playlists/show/list.m3u')['editable'] is False


@pytest.mark.parametrize('options, status', [
    ({'data': '{"name": "x"}', 'headers': {'Content-Type': 'text/plain'}}, 415),
    ({'data': {'name': 'x'}}, 415), ({'data': '{', 'headers': {'Content-Type': 'application/json'}}, 400),
    ({'json': [1]}, 400), ({'json': {'name': 'x' * 5000}}, 413)])
def test_requests_that_are_refused(web, own, options, status):
    assert web('/playlists/new', **options)[0] == status
    assert os.listdir(own) == []


def test_get_changes_nothing(web, own):
    web('/playlists/new', {'name': 'Mine'})
    requests_before = os.listdir(own)
    for action in ('delete', 'new', 'undo'):
        try:
            web(f'/playlists/{action}')
        except ValueError:
            pass
    assert os.listdir(own) == requests_before
    assert web('/playlists/none', {'x': 1})[0] == 404


def test_pin_protects_changes_only(server, web, own, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, 'pin', Pin('2468'))
    routes = list(server.PLAYLIST_CHANGES)
    assert len(routes) == 7
    for route in routes:
        assert web(route, {'name': 'x'}) == (403, {'Error': 'Enter the PIN', 'pin': True})
    assert web('/playlists/new', {'name': 'x'}, pin='1111') == (403, {'Error': 'Wrong PIN', 'pin': True})
    assert os.listdir(own) == []
    assert web('/playlists/new', {'name': 'x'}, pin='2468')[0] == 200
    assert web('/playlists/status')['pin'] is True
    assert '2468' not in json.dumps([web('/playlists/status'), web('/stats')])
    assert web('/playlist/list.m3u') == {'Response': 'Added 1 Songs'}


def test_unusable_pin_is_explained(server, web, monkeypatch):  # noqa: F811
    web('/playlists/new', {'name': 'Mine'})
    monkeypatch.setattr(server, 'pin', Pin('abc'))
    status = web('/playlists/status')
    assert status['editing'] is False and '4 to 12 digits' in status['problem']
    assert not any(entry['editable'] for entry in status['playlists'])


def test_container_without_a_volume_does_not_pretend_to_keep_playlists(server, web, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, 'PLAYLISTPATH', None)
    monkeypatch.setattr(server, 'IN_CONTAINER', True)
    monkeypatch.setattr(server, 'find_datapath', lambda: '/data')
    monkeypatch.setattr(os.path, 'ismount', lambda path: False)
    assert '-v tinysonos:/data' in web('/playlists/status')['problem']
    status, answer = web('/playlists/new', {'name': 'Mine'})
    assert status == 409 and '-v tinysonos:/data' in answer['Error']
    assert web('/playlists') == ['list.m3u']
    monkeypatch.setattr(server, 'find_datapath', lambda: None)
    assert 'DATAPATH' in web('/playlists/status')['problem']


def test_playlists_are_kept_in_the_data_folder(server, web, tmp_path_factory, monkeypatch):  # noqa: F811
    data = tmp_path_factory.mktemp('data')
    monkeypatch.setattr(server, 'PLAYLISTPATH', None)
    monkeypatch.setattr(server, 'DATAPATH', str(data))
    assert web('/playlists/new', {'name': 'Mine'})[0] == 200
    assert os.listdir(data / 'playlists') == ['Mine.m3u8']


def test_same_folder_for_both(server, web, media, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, 'PLAYLISTPATH', str(media))
    assert web('/playlists') == ['list.m3u']
    assert web('/playlists/rename', {'file': 'list.m3u', 'name': 'LIST'})[1]['file'] == 'LIST.m3u'
    assert web('/playlists/rename', {'file': 'LIST.m3u', 'name': 'New'})[1]['file'] == 'New.m3u'
    assert web('/playlists/show/New.m3u')['songs'][0]['title'] == 'Listed'


def test_other_screens_are_told(server, web, monkeypatch):  # noqa: F811
    events = []
    monkeypatch.setattr(server, 'sse_broadcast', lambda name, data: events.append(name))
    web('/playlists/new', {'name': 'Mine'})
    web('/playlists/new', {'name': 'Mine'})     # Refused
    assert events == ['playlists_changed']
