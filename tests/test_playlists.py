"""
Tests for playlists: M3U files, changes from several screens, and the PIN.
"""

import json
import os
import socket
import threading

import pytest
import requests

from src.pin import Pin
from src.playlists import Playlists, PlaylistError, format_m3u, parse_m3u, read_m3u, song_path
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
       song('8', path='/_music/bad\udcff.mp3'), song('9', path='http://radio/x', title='A - B', artist=None),
       song('10', path='../outside/x.mp3'), song('11', path='/plex/a%20b.mp3')]


@pytest.mark.parametrize('folder', ['/data/playlists', '/music', '/music/my lists'])
def test_every_song_comes_back_as_it_was(folder):
    read = parse_m3u(format_m3u(ODD, folder, '/music').decode(), folder, '/music')
    assert [{key: value for key, value in entry.items() if key != 'id'} for entry in read] == ODD


@pytest.mark.parametrize('folder, path', [('/data/playlists', '/music/a b/1.mp3'), ('/music', './a b/1.mp3'),
                                          ('/music/lists', './../a b/1.mp3'), ('/music2', '/music/a b/1.mp3')])
def test_other_programs_can_use_the_file(folder, path):
    lines = format_m3u([song('1')], folder, '/music').decode().splitlines()
    assert lines[0] == '#EXTM3U'
    assert lines[2] == '#EXTINF:200,Artist - 1'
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


@pytest.mark.parametrize('comment', ['x', '[]', '{}', '{"path": 5}', '{"path": "/other.mp3"}', '{"path": "/real.mp3", "title": {}}',
                                     '[' * 5000])
def test_broken_comment_falls_back_to_the_line(comment):
    assert parse_m3u(f'#EXTM3U\n#TINYSONOS:{comment}\n/real.mp3')[0]['path'] == '/real.mp3'


def test_cover_key_can_not_be_a_path():
    comment = json.dumps({'path': '/x.mp3', 'akey': '../../secret'})
    assert parse_m3u(f'#TINYSONOS:{comment}\n/x.mp3')[0]['akey'] is None


def test_old_encodings(lists):
    (lists.dir / 'old.m3u').write_bytes('#EXTM3U\n/B\u00fccher.mp3\n'.encode('latin-1'))
    (lists.dir / 'bom.m3u').write_bytes('\ufeff#EXTM3U\n/B\u00fccher.mp3\n'.encode())
    assert [read_m3u(str(lists.dir / file))[0]['path'] for file in ('old.m3u', 'bom.m3u')] == ['/B\u00fccher.mp3'] * 2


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
                                        ('a\x00b\nc', 'a b c'), ('x' * 81, None), ('\u65e5' * 80, None), ('.hidden', 'hidden'), ('\u200b', None), ('con', 'con-'),
                                        ('a\u202eb', 'ab'), ('\U0001f3b8', '\U0001f3b8'), ("Mom's #1 (live)", "Mom's #1 (live)")])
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
    before = (media / 'list.m3u').read_bytes()
    web('/playlists/new', {'name': 'Mine', 'add': {'playlist': 'list.m3u'}})
    assert web('/playlists') == ['Mine.m3u8', 'list.m3u']
    assert [entry['editable'] for entry in web('/playlists/status')['playlists']] == [True, False]
    for action in ('delete', 'rename', 'add'):
        status, answer = web(f'/playlists/{action}', {'file': 'list.m3u', 'name': 'x', 'add': {'song': 'k1'}})
        assert status == 409 and 'Another program' in answer['Error']
    assert (media / 'list.m3u').read_bytes() == before
    assert web('/playlists/show/list.m3u')['songs'][0]['title'] == 'Listed'
    assert web('/playlists/rename', {'file': 'Mine.m3u8', 'name': 'mine'})[1]['file'] == 'mine.m3u8'


def test_other_screens_are_told(server, web, monkeypatch):  # noqa: F811
    events = []
    monkeypatch.setattr(server, 'sse_broadcast', lambda name, data: events.append(name))
    web('/playlists/new', {'name': 'Mine'})
    web('/playlists/new', {'name': 'Mine'})     # Refused
    assert events == ['playlists_changed']


# -- When something is wrong -------------------------------------------------

@pytest.fixture
def blind(lists, monkeypatch):
    """The folder can not be listed, as with a network drive that has a problem"""
    lists.create('Party', [song('1')])
    lists.create('Other', [song('2')])
    real = os.listdir

    def fail(path):
        if str(path) == str(lists.dir):
            raise OSError('Input/output error')
        return real(path)
    monkeypatch.setattr(os, 'listdir', fail)
    return lists


def test_nothing_changes_without_the_list_of_playlists(blind):
    undo = [lambda: blind.create('Party', []), lambda: blind.create('New', []), lambda: blind.rename('Other.m3u8', 'Party'),
            lambda: blind.delete('Party.m3u8'), lambda: blind.add('Party.m3u8', [song('3')])]
    for action in undo:
        with pytest.raises(PlaylistError, match='not available'):
            action()
    assert 'not available' in blind.problem()
    assert blind.files() == []
    assert [entry['title'] for entry in read_m3u(str(blind.dir / 'Party.m3u8'))] == ['1']


def test_new_playlist_never_replaces_a_file(lists, monkeypatch):
    lists.create('Party', [song('1')])
    lists.create('Other', [song('2')])
    before = (lists.dir / 'Party.m3u8').read_bytes()
    monkeypatch.setattr(lists, '_names', lambda: ['Other.m3u8'])    # The list misses one
    for action in (lambda: lists.create('Party', []), lambda: lists.rename('Other.m3u8', 'Party')):
        with pytest.raises(PlaylistError, match='already'):
            action()
    assert (lists.dir / 'Party.m3u8').read_bytes() == before


def test_name_stays_free_if_saving_fails(lists, monkeypatch):
    def fail(*args):
        raise OSError('disk error')
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(PlaylistError, match='could not be saved'):
        lists.create('Mine', [song('1')])
    assert not (lists.dir / 'Mine.m3u8').exists()
    monkeypatch.undo()
    file = lists.create('Mine', [song('1')])['file']
    before = (lists.dir / file).read_bytes()
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(PlaylistError, match='could not be saved'):
        lists.add(file, [song('2')])
    assert (lists.dir / file).read_bytes() == before


@pytest.mark.parametrize('number', [[1], {'a': 1}, '1', None, True, 1.0])
def test_undo_needs_a_number(lists, number):
    file = lists.create('Mine', [song('1')])['file']
    assert lists.delete(file)['undo'] == 1
    with pytest.raises(PlaylistError, match='no longer be undone'):
        lists.undo(number)


def test_undo_of_delete_with_the_same_name_elsewhere(lists):
    lists.create('Rock', [song('1')])
    lists._others = lambda: ['Rock.m3u8']       # Another program made one meanwhile
    lists.undo(lists.delete('Rock.m3u8')['undo'])
    assert titles(lists, 'Rock.m3u8') == ['1']


def test_other_program_moved_a_song(lists):
    file = lists.create('Rock', [song('1'), song('2')])['file']
    path = lists.dir / file
    path.write_text(path.read_text().replace('/a b/1.mp3\n', '/new/one.mp3\n'))
    first, second = lists.read(file)['songs']
    assert first['path'].endswith('/new/one.mp3') and first['title'] == '1'
    assert second['path'] == '/_music/a b/2.mp3'


def test_music_folder_has_another_name_now():
    text = format_m3u([song('1')], '/data/playlists', '/media').decode()
    assert parse_m3u(text, '/data/playlists', '/other')[0]['path'] == '/_music/a b/1.mp3'


def test_accents_can_be_written_in_two_ways(lists):
    lists._others = lambda: ['Cafe\u0301.m3u']
    with pytest.raises(PlaylistError, match='already'):
        lists.create('Caf\u00e9', [])


@pytest.mark.parametrize('length', ['inf', 'nan', '1e999', '-', ''])
def test_odd_length_does_not_block_editing(length):
    assert format_m3u([song('1', length=length)], '/x', '/music').splitlines()[2].startswith(b'#EXTINF:-1,')


def test_song_from_a_playlist_keeps_its_path(web, media):  # noqa: F811
    (media / 'percent.m3u').write_text('#EXTM3U\n/a%20b.mp3\n')
    web('/playlists/new', {'name': 'Mine', 'add': {'playlist': 'percent.m3u'}})
    assert web('/playlists/show/Mine.m3u8')['songs'][0]['path'] == '/a%20b.mp3'


def test_song_path_has_one_slash(server, media):  # noqa: F811
    server.db['1']['tracks']['1']['path'] = ['//a b/1.mp3']
    assert server.library_song('k1')['path'].endswith(f':{server.MEDIAPORT}/a%20b/1.mp3')


def test_unreadable_playlist_gets_an_answer(web, own):
    (own / 'folder.m3u8').mkdir()
    for path in ('/playlist/', '/showplaylist/', '/playlists/show/'):
        assert list(web(path + 'folder.m3u8')) == ['Error']


def test_wrong_pins_count_for_each_device(server, web, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(server.pin, 'refuse', lambda given, device: asked.append((given, device)) or 'no')
    web('/playlists/new', {'name': 'x'}, pin='1234')
    assert asked == [('1234', '127.0.0.1')]


def test_show_with_unusable_pin(server, web, monkeypatch):  # noqa: F811
    web('/playlists/new', {'name': 'Mine'})
    monkeypatch.setattr(server, 'pin', Pin('abc'))
    assert web('/playlists/show/Mine.m3u8')['editable'] is False


@pytest.mark.parametrize('length', ['\u00b2', '-1', 'x', '99999999999'])
def test_strange_length_gets_an_answer(server, own, length):  # noqa: F811
    httpd, _ = serve(server, server.apihandler)
    with socket.create_connection(('127.0.0.1', httpd.server_port), timeout=5) as connection:
        connection.sendall(f'POST /playlists/new HTTP/1.0\r\nContent-Length: {length}\r\n\r\n'.encode('latin-1'))
        assert b' 413 ' in connection.recv(100)
    httpd.shutdown()
    httpd.server_close()


def test_deep_json_gets_an_answer(web, own):
    assert web('/playlists/new', data='[' * 3900, headers={'Content-Type': 'application/json'})[0] == 400


@pytest.mark.parametrize('mounts, path, fine', [
    (['/', '/data'], None, True), (['/'], None, False), (['/', '/data'], '/lists', False), (['/', '/media'], '/media/my/lists', True)])
def test_playlists_must_outlast_the_container(server, monkeypatch, mounts, path, fine):  # noqa: F811
    monkeypatch.setattr(server, 'IN_CONTAINER', True)
    monkeypatch.setattr(os.path, 'ismount', lambda folder: folder in mounts)
    assert server.lasts(path or '/data') is fine


def test_missing_playlistpath_is_not_created(server, web, own, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, 'PLAYLISTPATH', str(own / 'share'))
    assert 'can not write' in web('/playlists/status')['problem']
    assert os.listdir(own) == []
