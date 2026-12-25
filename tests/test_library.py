"""
Tests for reading the music folder.
"""

import json
import os
import struct

import pytest
import requests

from src.library import URL_PREFIX, MusicFolder, read_song
from tests.test_server import get, serve, server, wait_for  # noqa: F401  (fixtures)

JPEG, PNG = b'\xff\xd8\xff' + b'j' * 50, b'\x89PNG\r\n\x1a\n' + b'p' * 50


def mp3(title=None, artist=None, album=None, albumartist=None, track=None, disc=None, cover=None, seconds=3):
    """A real, silent MP3 file with these tags"""
    def frame(name, data):
        return name + struct.pack('>IH', len(data), 0) + data
    tags = b''.join(frame(name, b'\x01' + value.encode('utf-16')) for name, value in (
        (b'TIT2', title), (b'TPE1', artist), (b'TALB', album), (b'TPE2', albumartist),
        (b'TRCK', track and str(track)), (b'TPOS', disc and str(disc))) if value)
    if cover:
        tags += frame(b'APIC', b'\x00image/jpeg\x00\x03\x00' + cover)
    size = len(tags)
    header = b'ID3\x03\x00\x00' + bytes(size >> shift & 127 for shift in (21, 14, 7, 0)) if tags else b''
    return header + tags + (b'\xff\xfb\x90\x64' + bytes(413)) * int(seconds * 38.28 + 1)


@pytest.fixture
def folder(tmp_path):
    """MusicFolder with put(path, content); does not run its thread"""
    root, data = tmp_path / 'music', tmp_path / 'data'
    root.mkdir()
    data.mkdir()

    def make():
        music = MusicFolder(str(root), lambda: str(data), lambda library: music.libraries.append(library),
                            lambda status: music.states.append(status))
        music.libraries, music.states, music.data = [], [], data
        music._load_cache()
        return music

    def put(path, content=None, **tags):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(mp3(**tags) if content is None else content)
        return root / path
    music = make()
    music.put, music.make = put, make
    return music


def albums(music):
    """[(album, artist, [songs])] in the order of their names"""
    return sorted((album['title'], album['artist'], [track['song'] for track in album['tracks'].values()])
                  for album in music.published.db.values())


def test_albums_from_tags(folder):
    folder.put('x/b.mp3', title='Two', artist='Björk', album='Début', albumartist='Björk', track=2)
    folder.put('y/a.mp3', title='One', artist='Björk & Co', album='Début', albumartist='Björk', track='1/9')
    folder.put('y/c.mp3', title='Other', artist='Someone', album='Début', albumartist='Someone')
    folder.scan()
    assert albums(folder) == [('Début', 'Björk', ['One', 'Two']), ('Début', 'Someone', ['Other'])]
    track = next(iter(folder.published.db[folder.published.albums['Début'][0]]['tracks'].values()))
    assert (track['artist'], track['length'], track['path']) == ('Björk & Co', 3, [URL_PREFIX + 'y/a.mp3'])


def test_albums_without_album_artist_stay_in_their_folder(folder):
    folder.put('Hits/1.mp3', title='A', artist='X', album='Best Of')
    folder.put('Hits/2.mp3', title='B', artist='Y', album='Best Of')
    folder.put('Z/1.mp3', title='C', artist='Z', album='Best Of')
    folder.scan()
    assert albums(folder) == [('Best Of', 'Various Artists', ['A', 'B']), ('Best Of', 'Z', ['C'])]


def test_albums_without_tags(folder):
    folder.put('Nina/Live/02 - Second.mp3')
    folder.put('Nina/Live/01. First.mp3')
    folder.put('Loose.mp3')
    folder.put('99 Luftballons.mp3')
    folder.scan()
    assert albums(folder) == [('Live', 'Nina', ['First', 'Second']),
                              ('Other Songs', 'Unknown Artist', ['Luftballons', 'Loose'])]


def test_several_discs_are_one_album(folder):
    folder.put('Opera/CD 2/01 c.mp3', album='Opera', artist='O', title='c', track=1)
    folder.put('Opera/CD 1/02 b.mp3', album='Opera', artist='O', title='b', track=2)
    folder.put('Opera/CD 1/01 a.mp3', album='Opera', artist='O', title='a', track=1)
    folder.put('Live/CD1 - Studio/01 a.mp3', album='L', title='s')
    folder.put('Live/CD2 - Stage/01 a.mp3', album='L', title='t')
    folder.put('Tagged/3.mp3', album='T', albumartist='T', title='z', track=1, disc=2)
    folder.put('Tagged/1.mp3', album='T', albumartist='T', title='y', track=5, disc=1)
    folder.scan()
    assert albums(folder) == [('L', 'Unknown Artist', ['s', 't']), ('Opera', 'O', ['a', 'b', 'c']), ('T', 'T', ['y', 'z'])]


def test_what_is_not_music_is_ignored(folder):
    for path in ('.hidden/a.mp3', '@eaDir/a.mp3', '#recycle/a.mp3', '._a.mp3', 'notes.txt', 'video.mp4'):
        folder.put(path)
    folder.put('empty.mp3', b'')
    folder.put('#1 Hits/a.mp3')
    folder.put('$uicideboy$/b.mp3')
    folder.scan()
    assert [title for title, *_ in albums(folder)] == ['#1 Hits', '$uicideboy$']


def test_damaged_files_do_not_stop_the_others(folder):
    folder.put('a/bad.mp3', b'ID3\x03\x00\x00\x7f\x7f\x7f\x7f' + b'garbage' * 10)
    folder.put('a/bad.flac', b'fLaC\xff\xff\xff')
    folder.put('a/raw.aac', b'\xff\xf1' + bytes(500))
    folder.put('a/good.mp3', title='Good')
    folder.scan()
    # Sonos may play what the tag reader does not understand, and skips the rest
    assert set(albums(folder)[0][2]) == {'Good', 'raw', 'bad'}
    assert folder.status()['error'] == ''


def test_links_in_a_circle_end(folder):
    folder.put('a/song.mp3')
    os.symlink(folder.root, os.path.join(folder.root, 'a', 'again'))
    folder.scan()
    assert folder.status()['songs'] == 1


def test_covers(folder, monkeypatch):
    folder.put('inside/1.mp3', album='Inside', cover=JPEG)
    folder.put('beside/1.mp3', album='Beside', cover=JPEG)
    folder.put('beside/Folder.PNG', PNG)
    folder.put('discs/CD1/1.mp3', album='Discs')
    folder.put('discs/cover.jpg', JPEG)
    folder.put('none/1.mp3', album='None')
    folder.put('wrong/1.mp3', album='Wrong')
    folder.put('wrong/cover.jpg', b'<script>alert(1)</script>')
    folder.put('both/1.mp3', album='Both', cover=JPEG)
    folder.put('both/cover.jpg', b'broken')
    folder.put('huge/1.mp3', album='Huge')
    folder.put('huge/cover.jpg', JPEG + bytes(1000))
    folder_limit = 1000
    folder.scan()
    keys = {title: key[0] for title, key in folder.published.albums.items()}
    assert folder.cover(keys['Inside']) == (JPEG, 'image/jpeg')
    assert folder.cover(keys['Beside']) == (PNG, 'image/png')
    assert folder.cover(keys['Discs']) == (JPEG, 'image/jpeg')
    assert folder.cover(keys['Both']) == (JPEG, 'image/jpeg')
    monkeypatch.setattr('src.library.MAX_COVER', folder_limit)
    assert folder.cover(keys['Huge']) is None
    assert folder.cover(keys['None']) is None and folder.cover(keys['Wrong']) is None and folder.cover('1') is None
    assert folder.published.db[keys['None']]['thumbfile'] is None


def reads(monkeypatch):
    """Names of the files that are read from now on"""
    names = []
    monkeypatch.setattr('src.library.read_song', lambda path: names.append(os.path.basename(path)) or read_song(path))
    return names


def test_only_changes_are_read_also_after_a_restart(folder, monkeypatch):
    folder.put('a/1.mp3', title='One')
    changed = folder.put('a/2.mp3', title='Two')
    gone = folder.put('b/3.mp3', title='Three')
    folder.scan()
    names = reads(monkeypatch)
    folder.scan()
    assert (names, len(folder.libraries)) == ([], 1)    # Nothing new, nothing to tell

    restarted = folder.make()
    assert restarted.libraries == folder.libraries      # Before looking at the folder
    changed.write_bytes(mp3(title='New Title', seconds=5))
    gone.unlink()
    folder.put('a/4.mp3', title='Four')
    restarted.scan()
    assert sorted(names) == ['2.mp3', '4.mp3']
    assert albums(restarted) == [('a', 'Unknown Artist', ['One', 'New Title', 'Four'])]


def test_keys_stay_the_same(folder):
    folder.put('a/1.mp3', title='One', album='A', albumartist='B')
    folder.scan()
    song, album = next(iter(folder.published.songkey.items()))
    folder.put('a/0.mp3', title='Zero', album='A', albumartist='B')
    folder.scan()
    assert folder.published.songkey[song] == album


def test_library_stays_while_the_folder_is_away(folder):
    folder.put('a/1.mp3', title='One')
    folder.scan()
    before = folder.published
    os.rename(folder.root, folder.root + '-away')
    folder.scan()
    assert 'not available' in folder.status()['error']
    os.mkdir(folder.root)       # Unmounted, but the empty folder is there
    folder.scan()
    assert 'no music' in folder.status()['error']
    with open(os.path.join(folder.root, '.DS_Store'), 'w'):
        folder.scan()
    assert 'no music' in folder.status()['error']
    assert folder.published is before and len(folder.libraries) == 1
    os.unlink(os.path.join(folder.root, '.DS_Store'))
    os.rmdir(folder.root)
    os.rename(folder.root + '-away', folder.root)
    folder.scan()
    assert folder.status()['error'] == '' and folder.published == before


@pytest.mark.skipif(not hasattr(os, 'geteuid') or os.geteuid() == 0, reason='root can read everything')
def test_part_that_cannot_be_read_stays(folder):
    folder.put('a/1.mp3', title='One')
    folder.put('b/2.mp3', title='Two')
    folder.put('b/cover.jpg', JPEG)
    folder.scan()
    os.chmod(os.path.join(folder.root, 'b'), 0)
    try:
        folder.scan()
    finally:
        os.chmod(os.path.join(folder.root, 'b'), 0o755)
    assert folder.status()['songs'] == 2
    assert folder.cover(folder.published.albums['b'][0]) == (JPEG, 'image/jpeg')


@pytest.mark.parametrize('content', ['', '{', '[]', '{"version": 0}', '{"version": 1, "root": "x"}'])
def test_memory_that_is_not_valid_is_ignored(folder, content):
    folder.put('a/1.mp3', title='One')
    (folder.data / 'library.json').write_text(content)
    music = folder.make()
    music.scan()
    assert music.status()['songs'] == 1
    assert json.loads((folder.data / 'library.json').read_text())['version'] == 1


def test_first_reading_hands_out_music_early(folder, monkeypatch):
    for number in range(20):
        folder.put(f'a/{number}.mp3')
    folder.PUBLISH = 0
    folder.scan()
    sizes = [len(library.songkey) for library in folder.libraries]
    assert len(sizes) > 1 and sizes == sorted(sizes) and sizes[-1] == 20
    assert folder.states[0]['scanning'] and not folder.states[-1]['scanning']


def test_albums_with_the_same_name(folder):
    for name in ('Blue', 'Green'):
        for track in (1, 2):
            folder.put(f'{name}/{track}.mp3', title=f'{name} {track}', album='Weezer', albumartist='Weezer', track=track)
    folder.scan()
    assert albums(folder) == [('Weezer', 'Weezer', ['Blue 1', 'Blue 2']), ('Weezer', 'Weezer', ['Green 1', 'Green 2'])]
    keys = set(folder.published.db)
    folder.put('Red/1.mp3', title='Red 1', album='Weezer', albumartist='Weezer', track=1)
    folder.scan()
    assert keys < set(folder.published.db)      # The others keep their keys


def test_several_albums_in_one_folder(folder):
    for artist in 'XY':
        for track in (1, 2):
            folder.put(f'{artist}{track}.mp3', title=f'{artist}{track}', artist=artist, album='Greatest Hits', track=track)
    for track, artist in enumerate('ABA', 1):
        folder.put(f'mix/{track}.mp3', title=f'm{track}', artist=artist, album='Mix', track=track)
    folder.scan()
    assert albums(folder) == [('Greatest Hits', 'X', ['X1', 'X2']), ('Greatest Hits', 'Y', ['Y1', 'Y2']),
                              ('Mix', 'Various Artists', ['m1', 'm2', 'm3'])]


@pytest.mark.parametrize('first, expected', [((3, 4), 3), ((3,), 1)])
def test_several_albums_in_one_folder_compares_all_artists(folder, first, expected):
    """Only the second and third artist have the same numbers. A single song means that it is a compilation."""
    for artist, tracks in (('A', first), ('B', (1, 2)), ('C', (1, 2))):
        for track in tracks:
            folder.put(f'{artist}{track}.mp3', title=f'{artist}{track}', artist=artist, album='Hits', track=track)
    folder.scan()
    assert len(folder.published.db) == expected


def test_album_artist_on_some_songs_and_two_ways_to_write_accents(folder):
    folder.put('a/1.mp3', title='1', artist='Björk', album='D\u00e9but', albumartist='Björk', track=1)
    folder.put('a/2.mp3', title='2', artist='Guest', album='De\u0301but', track=2)
    folder.scan()
    assert albums(folder) == [('D\u00e9but', 'Björk', ['1', '2'])]


def fail_for(monkeypatch, function, name, error=PermissionError):
    """Let an operation fail for files or folders with this name, as a network drive can"""
    real = getattr(os, function)

    def failing(path, *args, **kwargs):
        if os.path.basename(str(path)) == name:
            raise error(5, 'failed', str(path))
        return real(path, *args, **kwargs)
    monkeypatch.setattr(os, function, failing)


@pytest.mark.parametrize('function, name', [('scandir', 'music'), ('scandir', 'a'), ('stat', '1.mp3')])
def test_nothing_is_lost_when_the_drive_fails(folder, monkeypatch, function, name):
    folder.put('a/1.mp3', title='One')
    folder.put('b/2.mp3', title='Two')
    folder.scan()
    with monkeypatch.context() as patch:
        fail_for(patch, function, name)
        folder.scan()
    assert folder.status()['songs'] == 2
    assert folder.make().published == folder.published


def test_changed_song_that_cannot_be_read_stays(folder, monkeypatch):
    song = folder.put('a/1.mp3', title='One')
    folder.scan()
    song.write_bytes(mp3(title='Newer', seconds=8))

    def failing(path):
        raise PermissionError(path)
    with monkeypatch.context() as patch:
        patch.setattr('src.library.read_song', failing)
        folder.scan()
        assert albums(folder)[0][2] == ['One']
    folder.scan()       # And is read as soon as that works again
    assert albums(folder)[0][2] == ['Newer']


def test_edits_that_keep_size_or_time_are_noticed(folder):
    song = folder.put('a/1.mp3', title='One')
    folder.scan()
    times = os.stat(song)
    while os.stat(song).st_ctime == times.st_ctime:     # Linux only counts it in steps of some ms
        song.write_bytes(mp3(title='Two'))
        os.utime(song, ns=(times.st_atime_ns, times.st_mtime_ns))
    folder.scan()
    assert albums(folder)[0][2] == ['Two']


def test_state_has_time_change_time_and_size(folder):
    song = folder.put('a/1.mp3')
    folder.scan()
    info = os.stat(song)
    assert folder.files['a/1.mp3'][0] == (info.st_mtime, info.st_ctime, info.st_size)


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='needs named pipes')
def test_only_real_files_are_opened(folder):
    folder.put('a/1.mp3')
    os.mkfifo(os.path.join(folder.root, 'a', 'pipe.mp3'))       # Reading it would wait forever
    folder.scan()
    assert folder.status()['songs'] == 1


def test_name_that_is_not_valid_is_skipped(folder):
    folder.put('a/1.mp3')
    try:
        with open(os.path.join(os.fsencode(folder.root), b'a', b'bad \xff.mp3'), 'wb') as f:
            f.write(mp3())
    except OSError:
        pytest.skip('This file system only has valid names')
    folder.scan()
    assert folder.status()['songs'] == 1


def test_new_cover_is_remembered(folder):
    folder.put('a/1.mp3')
    folder.scan()
    folder.put('a/cover.png', PNG)
    folder.scan()
    restarted = folder.make()
    assert restarted.cover(restarted.published.albums['a'][0]) == (PNG, 'image/png')


def test_memory_of_another_folder_is_not_used(folder):
    folder.put('a/1.mp3')
    folder.scan()
    memory = folder.data / 'library.json'
    memory.write_text(json.dumps({**json.loads(memory.read_text()), 'root': '/elsewhere'}))
    assert folder.make().libraries == []


def test_looks_for_changes_by_itself(folder):
    folder.RESCAN = 0.05
    folder.put('a/1.mp3')
    folder.start()
    wait_for(lambda: folder.status()['songs'] == 1)
    folder.put('a/2.mp3')
    wait_for(lambda: folder.status()['songs'] == 2)


# With the server. Its fixture uses the media folder of this file.

@pytest.fixture
def media(tmp_path, tmp_path_factory, monkeypatch):
    """A music folder without a Plex export"""
    monkeypatch.setenv('DATAPATH', str(tmp_path_factory.mktemp('data')))
    monkeypatch.delenv('LIBRARY', raising=False)
    (tmp_path / 'Art ist' / 'Al#bum?').mkdir(parents=True)
    (tmp_path / 'Art ist' / 'Al#bum?' / '01 100% Ünö.mp3').write_bytes(
        mp3(title='Ünö', artist='Art', album='Al', cover=JPEG))
    (tmp_path / 'media').mkdir()        # Same name as DROPPREFIX
    (tmp_path / 'media' / 'trap.mp3').write_bytes(mp3(title='Trap', artist='T', album='M', seconds=9))
    return tmp_path


@pytest.fixture
def ready(server, get):  # noqa: F811
    wait_for(lambda: get('/library')['songs'] == 2 and not get('/library')['scanning'])
    return server


def test_play_from_a_folder(ready, get, media):  # noqa: F811
    assert {album['title']: album['artist'] for album in get('/albumlist/')} == {'Al': 'Art', 'M': 'T'}
    assert len(get('/albums/recent')) == 2
    song = get('/search/uno')['songs'][0]
    assert get(f"/album/{song['albumkey']}")['title'] == 'Al'
    get(f"/albumadd/{song['albumkey']}")
    wait_for(lambda: get('/playing').get('title') == 'Ünö')
    playing = get('/playing')

    httpd, base = serve(ready, ready.mediahandler)
    try:
        # What Sonos asks for is exactly this file, and the controller notices it
        response = requests.get(base + playing['path'].split(str(ready.MEDIAPORT))[1], timeout=5)
        assert response.content == (media / 'Art ist' / 'Al#bum?' / '01 100% Ünö.mp3').read_bytes()
        assert response.headers['Content-Type'] == 'audio/mpeg'
        assert ready.controller._was_fetched(playing)

        get(f"/addsong/{get('/search/trap')['songs'][0]['key']}?when=now")
        wait_for(lambda: get('/playing')['title'] == 'Trap')
        response = requests.get(base + get('/playing')['path'].split(str(ready.MEDIAPORT))[1], timeout=5)
        assert response.content == (media / 'media' / 'trap.mp3').read_bytes()

        # The cover, on both ports
        cover = '/album-art/' + playing['album_art'].split('/album-art/')[1]
        response = requests.get(base + cover, timeout=5)
        assert (response.content, response.headers['Content-Type']) == (JPEG, 'image/jpeg')
        assert requests.get(base + '/album-art/1.png', timeout=5).status_code == 404
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_music_path_cannot_leave_the_folder(ready):
    httpd, base = serve(ready, ready.mediahandler)
    try:
        import http.client
        for path in ('/_music/../../etc/passwd', '/_music//etc/passwd', '/_music/%2e%2e/%2e%2e/etc/passwd'):
            connection = http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=5)
            connection.request('GET', path)
            assert connection.getresponse().status == 404
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_new_music_is_found_on_request_and_announced(ready, get, media):  # noqa: F811
    import queue
    page = queue.Queue()
    ready.sse_clients.append(page)
    (media / 'new.mp3').write_bytes(mp3(title='Brand New'))
    get('/loaddb')
    wait_for(lambda: get('/search/brand')['total'] == 1)
    wait_for(lambda: not get('/library')['scanning'])
    kinds = [page.get_nowait()['type'] for _ in range(page.qsize())]
    assert 'library_changed' in kinds and 'library_status' in kinds
    assert ready.controller.db is ready.db and ready.controller.db_songkey is ready.db_songkey

    # Looking at the albums must not make them look changed, or all pages load everything again
    get('/albums/recent')
    get('/albums/all')
    ready.music_folder.scan()
    kinds = [page.get_nowait()['type'] for _ in range(page.qsize())]
    assert 'library_changed' not in kinds


def test_album_has_its_cover_right_away(ready, get):  # noqa: F811
    get('/albumadd/' + ready.db_albums['Al'][0])
    wait_for(lambda: get('/playing').get('title') == 'Ünö')
    assert '/album-art/' in get('/playing')['album_art']


def test_folder_that_has_the_name_of_the_music_path(ready, media):
    """Playlists can have songs in it"""
    (media / '_music').mkdir()
    (media / '_music' / 'x.mp3').write_bytes(b'from the playlist')
    httpd, base = serve(ready, ready.mediahandler)
    try:
        assert requests.get(base + '/_music/x.mp3', timeout=5).content == b'from the playlist'
        assert requests.get(base + '/_music/_music/x.mp3', timeout=5).content == b'from the playlist'
    finally:
        httpd.shutdown()
        httpd.server_close()


def export(media):
    data = {'db': {'1': {'title': 'From Plex', 'artist': 'P', 'thumbfile': None, 'added': 1, 'tracks': {}}},
            'db.albums': {'From Plex': ['1']}, 'db.songkey': {}, 'db.added': {'1': '1'}, 'db.artists': {}, 'db.songs': {}}
    for name, content in reversed(data.items()):
        (media / f'{name}.json').write_text(json.dumps(content))


def titles(get):  # noqa: F811
    return [album['title'] for album in get('/albumlist/')]


def test_plex_export_comes_first(ready, get, media):  # noqa: F811
    export(media)
    assert titles(get) == ['From Plex']
    assert get('/library')['source'] == 'plex'
    ready.music_folder.scan()                   # Its thread goes on, but must not replace the export
    (media / 'other.mp3').write_bytes(mp3())
    ready.music_folder.scan()
    assert titles(get) == ['From Plex']
    ready.library_from_folder(ready.music_folder.published)     # Late by a moment
    assert titles(get) == ['From Plex']
    for path in media.glob('db*.json'):         # The drive is away for a moment
        path.unlink()
    assert titles(get) == ['From Plex']


def test_folder_can_be_chosen_despite_an_export(ready, get, media, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ready, 'LIBRARY', 'folder')
    export(media)
    assert sorted(titles(get)) == ['Al', 'M']


class TestWithExport:
    """The export is there from the start"""

    @pytest.fixture
    def media(self, media):
        export(media)
        return media

    def test_folder_is_not_read(self, server, get, tmp_path_factory):  # noqa: F811
        assert titles(get) == ['From Plex']
        assert server.music_folder._thread is None
        assert os.listdir(server.DATAPATH) == []
