"""
Tests for adding, deleting and correcting music in the page.
"""

import errno
import io
import json
import os
import shutil
import socket
import threading
import time
from collections import namedtuple

import pytest
import requests

from src.changes import ChangeError, FileError, file_name
from src.edits import Edits
from src.pin import Pin
from src.library import MAX_COVER, MusicFolder
from src.uploads import MAX_SONG, RESERVE, Uploads
from tests.test_library import JPEG, PNG, albums, folder, mp3  # noqa: F401  (fixtures)
from tests.test_server import media, serve, server, wait_for  # noqa: F401  (fixtures)


@pytest.fixture
def uploads(folder):  # noqa: F811
    """Uploads into a music folder. update() does what the thread of the library does."""
    result = Uploads(folder, lambda: None)
    result.library, result.root = folder, folder.root

    def add(name, content=None, into='', again=False, **tags):
        data = mp3(**tags) if content is None else content
        return result.add(io.BytesIO(data), len(data), name, into, again)
    result.send = add
    folder.scan()
    return result


def files(root):
    """All files below a folder, without the mark of the drive"""
    return sorted(os.path.relpath(os.path.join(place, name), root) for place, _, names in os.walk(root)
                  for name in names if name != Uploads.MARK)


def tracks(library, title):
    """Paths of the songs of an album"""
    key = library.published.albums[title][0]
    return [track['path'][0][len('/_music/'):] for track in library.published.db[key]['tracks'].values()]


# -- Adding ------------------------------------------------------------------

def test_songs_find_their_place(uploads):
    paths = [uploads.send(*args, **tags)['path'] for args, tags in (
        (('1.mp3',), dict(title='A', artist='X', album='Al: bum', albumartist='AC/DC')),
        (('2.mp3',), dict(title='B', artist='Y', album='Hits')),
        (('3.mp3',), dict(title='C')),
        (('4.mp3', None, 'Nina/Live/CD 1'), dict(title='D')),
        (('5.mp3', None, 'CD 2'), dict(title='E', album='Box')))]
    assert paths == ['TinySonos/AC-DC/Al- bum/1.mp3', 'TinySonos/Hits/2.mp3', 'TinySonos/Other Songs/3.mp3',
                     'TinySonos/Nina/Live/CD 1/4.mp3', 'TinySonos/Box/CD 2/5.mp3']
    uploads.library.update()
    assert albums(uploads.library) == [('Al: bum', 'AC/DC', ['A']), ('Box', 'Unknown Artist', ['E']), ('Hits', 'Y', ['B']),
                                       ('Live', 'Nina', ['D']), ('Other Songs', 'Unknown Artist', ['C'])]


@pytest.mark.parametrize('name, into, path', [
    ('../../x.mp3', '../../etc', 'TinySonos/etc/-..-x.mp3'), ('/x.mp3', '/', 'TinySonos/Other Songs/-x.mp3'),
    ('.mp3.mp3', '.hidden', 'TinySonos/hidden/mp3.mp3'), ('\x00\n.MP3', '#recycle', 'TinySonos/#recycle-/Song.MP3'),
    ('a\udcff.mp3', '\u202eab', 'TinySonos/ab/a.mp3'), ('é.mp3', 'a/b/c/d/e', 'TinySonos/b/c/d/e/é.mp3'),
    ('\U0001f3b5' * 200 + '.mp3', 'x' * 500, 'TinySonos/' + 'x' * 80 + '/' + '\U0001f3b5' * 45 + '.mp3')])
def test_names_stay_inside_and_are_safe(uploads, name, into, path):
    assert uploads.send(name, into=into)['path'] == path
    assert files(uploads.root) == [path]


@pytest.mark.parametrize('name', ['x.m3u', 'x.html', 'db.json', 'mp3', 'x.mp3.exe', ''])
def test_only_music(uploads, name):
    with pytest.raises(ChangeError, match='not a music file'):
        uploads.send(name)
    assert files(uploads.root) == []


def test_nothing_is_replaced(uploads):
    uploads.library.put('TinySonos/Other Songs/x.mp3', b'mine')
    assert uploads.send('x.mp3', title='1')['path'] == 'TinySonos/Other Songs/x (2).mp3'
    assert uploads.send('x.mp3', title='2')['path'] == 'TinySonos/Other Songs/x (3).mp3'
    with open(os.path.join(uploads.root, 'TinySonos/Other Songs/x.mp3'), 'rb') as f:
        assert f.read() == b'mine'


def test_same_file_is_noticed(uploads):
    tags = dict(title='A', artist='X', album='Y')
    uploads.library.put('own/a.mp3', **tags)
    uploads.library.scan()
    assert uploads.send('other name.mp3', **tags) == {'result': 'same'}
    assert uploads.send('b.mp3', title='B')['result'] == 'added'
    assert uploads.send('b.mp3', title='B') == {'result': 'same'}       # Not in the library yet
    assert files(uploads.root) == ['TinySonos/Other Songs/b.mp3', 'own/a.mp3']


def test_another_file_of_the_same_song(uploads):
    tags = dict(artist='X', album='Y', track=1)
    uploads.send('a.mp3', title='A', **tags)
    better = mp3(title='a', cover=JPEG, **tags)
    assert uploads.send('b.mp3', better) == {'result': 'similar'}
    assert uploads.send('b.mp3', better, again=True)['result'] == 'added'
    for other in (dict(title='A', artist='X', album='Y', track=2), dict(title='A', artist='X', album='Z', track=1),
                  dict(title='A', artist='X', album='Y', track=1, seconds=30), dict(title='A', artist='X', album='Y', track=1, disc=2)):
        assert uploads.send('c.mp3', **other)['result'] == 'added'
    assert uploads.send('d.mp3', title='Untagged')['result'] == uploads.send('d.mp3', title='Untagged', seconds=2)['result'] == 'added'


def test_deleted_song_can_be_added_again(uploads):
    path = uploads.send('a.mp3', title='A', artist='X', album='Y')['path']
    uploads.delete([path])
    assert uploads.send('a.mp3', title='A', artist='X', album='Y')['path'] == path
    assert uploads.send('b.mp3', title='A', artist='X', album='Y', cover=JPEG)['result'] == 'similar'
    uploads.library.update()
    uploads.delete([path])      # The library learns about it a little later
    assert uploads.send('b.mp3', title='A', artist='X', album='Y', cover=JPEG)['result'] == 'added'


def test_interrupted_upload_leaves_nothing(uploads):
    with pytest.raises(ChangeError, match='interrupted'):
        uploads.add(io.BytesIO(b'x' * 1000), 2000, 'x.mp3', '', False)
    with pytest.raises(ChangeError, match='empty'):
        uploads.send('x.mp3', b'')
    assert files(uploads.root) == []


def test_unfinished_upload_is_not_music(uploads):
    uploads.library.put('TinySonos/.upload-1.mp3')
    uploads.library.scan()
    assert not uploads.library.files
    old = uploads.library.put('TinySonos/.upload-2.mp3')
    os.utime(old, (time.time() - 2 * 86400,) * 2)
    uploads.check(1)
    assert files(uploads.root) == ['TinySonos/.upload-1.mp3']


def test_full_disk(uploads, monkeypatch):
    usage = namedtuple('usage', 'free')
    monkeypatch.setattr(shutil, 'disk_usage', lambda path: usage(RESERVE + 100))
    uploads.check(100)
    for size in (101, 10 ** 15):
        with pytest.raises(ChangeError, match='not enough space on the disk: 500 MB must stay free'):
            uploads.check(size)
    with pytest.raises(ChangeError, match='not enough space'):
        uploads.send('x.mp3')
    assert files(uploads.root) == []
    small = Uploads(uploads.library, lambda: None, reserve=0)
    small.check(RESERVE + 100)
    with pytest.raises(ChangeError, match='on the disk$'):
        small.check(RESERVE + 101)


@pytest.mark.parametrize('text, space', [(None, RESERVE), ('', RESERVE), ('0', 0), ('200', 200_000_000), ('-1', RESERVE), ('2 GB', RESERVE)])
def test_setting_of_the_space_to_keep(server, text, space):  # noqa: F811
    assert server.space_to_keep(text) == space


@pytest.mark.parametrize('number, text', [(28, 'not enough space'), (5, 'could not write')])
def test_failed_write_leaves_nothing(uploads, monkeypatch, number, text):
    def fail(*args):
        raise OSError(number, 'failed')
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(ChangeError, match=text):
        uploads.send('x.mp3')
    assert files(uploads.root) == []


def test_many_devices_at_the_same_time(uploads):
    results = []

    def work(number):
        for i in range(8):
            results.append(uploads.send('song.mp3', title=f'{number} {i}')['result'])
            results.append(uploads.send('shared.mp3', title=f'shared {i}')['result'])
    threads = [threading.Thread(target=work, args=(number,)) for number in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ['added'] * 48 + ['same'] * 32
    uploads.library.update()
    assert len(uploads.library.published.songkey) == 48 == len(files(uploads.root))


def test_cover_of_an_uploaded_folder(uploads):
    path = uploads.send('1.mp3', into='A/B', title='A')['path']
    assert uploads.add_cover(io.BytesIO(PNG), len(PNG), path) == {'result': 'added'}
    assert uploads.add_cover(io.BytesIO(PNG), len(PNG), path) == {'result': 'same'}
    uploads.library.update()
    key = next(iter(uploads.library.published.db))
    assert uploads.library.cover(key) == (PNG, 'image/png')
    other = uploads.send('2.mp3', into='C', title='B')['path']
    for data, length, beside in ((b'<html>', 6, other), (JPEG, 900, other), (JPEG, len(JPEG), '../x'), (JPEG, len(JPEG), 'own/1.mp3')):
        with pytest.raises(ChangeError):
            uploads.add_cover(io.BytesIO(data), length, beside)
    assert files(uploads.root) == ['TinySonos/A/B/1.mp3', 'TinySonos/A/B/cover.png', 'TinySonos/C/2.mp3']


def test_only_songs_on_their_way_are_remembered(uploads):
    uploads.library.put('own/1.mp3')
    uploads.library.scan()
    first = uploads.send('1.mp3', b'one', into='A')['path']
    uploads.library.update()
    second = uploads.send('2.mp3', b'two', into='B')['path']
    assert list(uploads._placed) == [second]
    assert uploads.send('x.mp3', b'one')['result'] == 'same' == uploads.send('x.mp3', b'two')['result']
    # A cover can come before and after the library has the song
    for path in (first, second):
        assert uploads.add_cover(io.BytesIO(PNG), len(PNG), path) == {'result': 'added'}
    with pytest.raises(ChangeError, match='not added here'):
        uploads.add_cover(io.BytesIO(PNG), len(PNG), 'own/1.mp3')
    uploads.delete([second])
    assert not uploads._placed


# -- Deleting ----------------------------------------------------------------

def test_delete_and_undo(uploads):
    paths = [uploads.send(f'{n}.mp3', into='A/B', title=str(n))['path'] for n in (1, 2)]
    uploads.add_cover(io.BytesIO(JPEG), len(JPEG), paths[0])
    uploads.library.update()
    before = files(uploads.root)
    one = uploads.delete(paths[:1])['undo']
    uploads.library.update()
    assert tracks(uploads.library, 'B') == paths[1:]
    assert os.path.exists(os.path.join(uploads.root, 'TinySonos/A/B/cover.jpg'))
    two = uploads.delete(paths[1:])['undo']
    uploads.library.update()
    assert uploads.library.published.db == {} == uploads.library.images
    assert not os.path.exists(os.path.join(uploads.root, 'TinySonos/A'))
    assert Uploads(uploads.library, lambda: None).undo(two) == {}       # Also after a restart
    uploads.undo(one)
    uploads.library.update()
    assert files(uploads.root) == before and tracks(uploads.library, 'B') == paths
    assert uploads.library.cover(next(iter(uploads.library.published.db))) == (JPEG, 'image/jpeg')
    with pytest.raises(ChangeError):
        uploads.undo(one)


def test_deleting_everything_empties_the_library(uploads):
    path = uploads.send('1.mp3')['path']
    uploads.library.update()
    uploads.delete([path])
    uploads.library.update()
    uploads.library.scan()
    assert uploads.library.published.db == {} and uploads.library.error == ''


def test_only_own_music_can_be_deleted(uploads):
    uploads.library.put('mine/1.mp3')
    path = uploads.send('1.mp3', title='x')['path']
    for paths in (['mine/1.mp3'], [path, 'mine/1.mp3'], ['TinySonos'], [], ['TinySonosX/1.mp3']):
        with pytest.raises(ChangeError, match='Only music'):
            uploads.delete(paths)
    assert files(uploads.root) == [path, 'mine/1.mp3']


def test_other_files_in_the_folder_stay(uploads):
    path = uploads.send('1.mp3', into='A')['path']
    uploads.library.put('TinySonos/A/notes.txt', b'mine')
    uploads.delete([path])
    assert 'TinySonos/A/notes.txt' in files(uploads.root)


def test_all_covers_go_with_the_last_song(uploads):
    path = uploads.send('1.mp3', into='A')['path']
    # The library knows the first one. More can only be put there by hand.
    for name, data in (('Folder.png', PNG), ('cover.jpg', JPEG), ('cover.png', PNG)):
        uploads.library.put(f'TinySonos/A/{name}', data)
    uploads.library.scan()
    before, image = files(uploads.root), uploads.library.images['TinySonos/A']
    undo = uploads.delete([path])['undo']
    uploads.library.update()
    assert not os.path.exists(os.path.join(uploads.root, 'TinySonos/A')) and not uploads.library.images
    uploads.undo(undo)
    uploads.library.update()
    assert files(uploads.root) == before and uploads.library.images['TinySonos/A'] == image


def test_folder_with_the_name_of_a_cover_stays(uploads):
    path = uploads.send('1.mp3', into='A')['path']
    uploads.library.put('TinySonos/A/cover.jpg/notes.txt', b'mine')
    uploads.delete([path])
    assert 'TinySonos/A/cover.jpg/notes.txt' in files(uploads.root)


def test_failed_delete_changes_nothing(uploads, monkeypatch):
    paths = [uploads.send(f'{n}.mp3', into='A', title=str(n))['path'] for n in (1, 2)]
    rename = os.rename

    def fail(source, target):
        if source.endswith('2.mp3'):
            raise OSError(5, 'failed')
        rename(source, target)
    monkeypatch.setattr(os, 'rename', fail)
    with pytest.raises(ChangeError):
        uploads.delete(paths)
    assert files(uploads.root) == paths
    assert os.listdir(os.path.join(uploads.root, 'TinySonos', '.deleted')) == []


@pytest.mark.parametrize('number', [None, 5, '', '..', '../..', '1/2', [], {}, '٣', '7'])
def test_undo_of_something_else(uploads, number):
    uploads.send('1.mp3')
    with pytest.raises(ChangeError):
        uploads.undo(number)


def test_undo_does_not_replace_new_music(uploads):
    path = uploads.send('1.mp3', title='old')['path']
    undo = uploads.delete([path])['undo']
    uploads.send('1.mp3', title='new')
    with pytest.raises(ChangeError, match='could not be restored'):
        uploads.undo(undo)
    assert len([name for name in files(uploads.root) if name.endswith('1.mp3')]) == 2     # The old one is kept


def test_deleted_music_is_removed_after_a_while(uploads):
    path = uploads.send('1.mp3')['path']
    undo = uploads.delete([path])['undo']
    uploads.check(1)
    trash = os.path.join(uploads.root, 'TinySonos', '.deleted')
    assert os.listdir(trash) == [undo]
    os.rename(os.path.join(trash, undo), os.path.join(trash, str(int(undo) - 31 * 86400 * 1000)))
    uploads.check(1)
    assert os.listdir(trash) == []


def test_folder_that_became_empty_takes_music(uploads):
    """The only song was deleted, and removed for good later"""
    path = uploads.send('1.mp3')['path']
    uploads.library.update()
    undo = uploads.delete([path])['undo']
    uploads.library.scan()
    uploads.library.update()
    assert uploads.library.error == ''
    shutil.rmtree(os.path.join(uploads.root, 'TinySonos', '.deleted', undo))
    assert uploads.send('2.mp3')['result'] == 'added'


def test_restart_after_everything_was_deleted(uploads):
    """The library is saved a little later, so it can still have the song"""
    path = uploads.send('1.mp3', title='A')['path']
    uploads.library.update()
    uploads.library._save_cache()
    undo = uploads.delete([path])['undo']
    library = uploads.library.make()
    library.scan()
    after = Uploads(library, lambda: None)
    assert path in library.files and after.problem() == ''
    os.rename(uploads.root, uploads.root + '-away')
    os.makedirs(os.path.join(uploads.root, 'TinySonos'))
    assert 'not available' in after.problem()
    with open(os.path.join(uploads.root, 'TinySonos', Uploads.MARK), 'w') as f:
        f.write('another drive')
    assert 'not available' in after.problem()
    shutil.rmtree(uploads.root)
    os.rename(uploads.root + '-away', uploads.root)
    assert after.undo(undo) == {}


def test_nothing_is_added_before_the_library_is_loaded(uploads, monkeypatch):
    """Its drive can be away, and only the library tells"""
    uploads.send('1.mp3')
    uploads.library.update()
    uploads.library._save_cache()
    os.rename(uploads.root, uploads.root + '-away')
    os.mkdir(uploads.root)
    monkeypatch.setattr(MusicFolder, '_load_cache', lambda self: None)
    library = uploads.library.make()
    after = Uploads(library, lambda: None)
    with pytest.raises(ChangeError, match='still starting'):
        after.add(io.BytesIO(mp3()), len(mp3()), '2.mp3', '', False)
    monkeypatch.undo()
    library.on_library = lambda new: library.libraries.append(after.problem())      # The page asks as soon as it hears of it
    library._load_cache()
    assert library.libraries == ['The music folder is not available.'] and os.listdir(uploads.root) == []


def test_two_first_uploads_agree_on_the_mark(uploads, monkeypatch):
    read, both = uploads._read, threading.Barrier(2)

    def slow(path):
        result = read(path)
        try:
            both.wait(.2)       # Without a lock, both see that there is no mark
        except threading.BrokenBarrierError:
            pass
        return result
    monkeypatch.setattr(uploads, '_check', lambda: None)
    monkeypatch.setattr(uploads, '_read', slow)
    signs = []
    token = uploads.__class__._sign.__globals__['secrets'].token_hex
    monkeypatch.setattr('src.uploads.secrets.token_hex', lambda size: signs.append(size) or token(size))
    threads = [threading.Thread(target=uploads.send, args=(f'{n}.mp3',), kwargs={'title': str(n)}) for n in (1, 2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert signs.count(16) == 1 and len(files(uploads.root)) == 2


def test_mark_that_can_not_be_kept(uploads):
    """Without a folder for data, the drive is known until the next start"""
    uploads.library.cache_file = None
    path = uploads.send('1.mp3')['path']
    uploads.library.update()
    uploads.delete([path])
    assert uploads.problem() == ''
    other = Uploads(uploads.library, lambda: None)
    assert 'not available' in other.problem()
    uploads.library.files = {}
    mark = os.path.join(uploads.root, 'TinySonos', Uploads.MARK)
    before = Uploads._read(mark)
    other.add(io.BytesIO(mp3()), len(mp3()), '2.mp3', '', False)       # Takes over the mark that is there
    assert before and Uploads._read(mark) == before
    assert other.problem() == '' and uploads.problem() == ''


def test_without_its_drive_nothing_changes(uploads):
    """The place of a drive is an empty folder while the drive is away"""
    path = uploads.send('1.mp3', title='A')['path']
    undo = uploads.delete([uploads.send('2.mp3', title='B')['path']])['undo']
    uploads.library.update()
    os.rename(uploads.root, uploads.root + '-away')
    os.mkdir(uploads.root)
    for change in (lambda: uploads.send('3.mp3'), lambda: uploads.delete([path]), lambda: uploads.undo(undo), lambda: uploads.check(1)):
        with pytest.raises(ChangeError, match='not available'):
            change()
    assert os.listdir(uploads.root) == []
    os.rmdir(uploads.root)
    os.rename(uploads.root + '-away', uploads.root)
    assert uploads.undo(undo) == {}


def test_reply_that_got_lost(uploads, monkeypatch):
    """A network drive can move a file and still report an error"""
    replace, rename = os.replace, os.rename

    def lost(move):
        def moved(source, target):
            move(source, target)
            raise FileNotFoundError(errno.ENOENT, 'reply lost')
        return moved
    monkeypatch.setattr(os, 'replace', lost(replace))
    monkeypatch.setattr(os, 'rename', lost(rename))
    path = uploads.send('1.mp3', title='only copy')['path']
    assert files(uploads.root) == [path]
    undo = uploads.delete([path])['undo']
    assert uploads.undo(undo) == {}
    assert files(uploads.root) == [path] and os.path.getsize(os.path.join(uploads.root, path))


def test_undo_works_after_a_crash_in_undo(uploads, monkeypatch):
    path = uploads.send('1.mp3', title='x')['path']
    undo = uploads.delete([path])['undo']
    with monkeypatch.context() as patch:
        patch.setattr(os, 'replace', lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            uploads.undo(undo)
    assert os.path.getsize(os.path.join(uploads.root, path)) == 0
    assert uploads.undo(undo) == {} and os.path.getsize(os.path.join(uploads.root, path))


def test_delete_that_stops_midway_can_be_undone(uploads, monkeypatch):
    paths = [uploads.send(f'{n}.mp3', into='A', title=str(n))['path'] for n in (1, 2, 3)]
    rename = os.rename

    def fail(source, target):
        if not source.endswith('1.mp3'):
            raise OSError(errno.EIO, 'gone')
        rename(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(os, 'rename', fail)
        with pytest.raises(ChangeError, match='could not write'):
            uploads.delete(paths)       # Everything is back
        assert files(uploads.root) == paths
        patch.setattr(os, 'replace', fail)
        patch.setattr(uploads, '_restore', lambda *_: False)
        answer = uploads.delete(paths)
    assert answer['partly'] and len(files(uploads.root)) == 3
    assert uploads.undo(answer['undo']) == {} and files(uploads.root) == paths


def test_delete_of_what_is_gone(uploads):
    path = uploads.send('1.mp3')['path']
    os.remove(os.path.join(uploads.root, path))
    uploads.library.put('own.mp3')
    uploads.library.scan()
    with pytest.raises(ChangeError, match='no longer there'):
        uploads.delete([path])


def test_other_cover_does_not_stop_undo(uploads):
    first = uploads.send('1.mp3', into='A', title='1')['path']
    uploads.add_cover(io.BytesIO(PNG), len(PNG), first)
    uploads.library.update()
    undo = uploads.delete([first])['undo']
    uploads.library.update()
    second = uploads.send('2.mp3', into='A', title='2')['path']
    uploads.add_cover(io.BytesIO(PNG), len(PNG), second)
    uploads.library.update()
    assert uploads.undo(undo) == {}
    assert files(os.path.join(uploads.root, 'TinySonos', 'A')) == ['1.mp3', '2.mp3', 'cover.png']


def test_clock_that_was_not_set(uploads, monkeypatch):
    path = uploads.send('1.mp3')['path']
    with monkeypatch.context() as patch:
        patch.setattr(time, 'time', lambda: 3 * 86400.)
        undo = uploads.delete([path])['undo']
    uploads.check(1)
    assert uploads.undo(undo) == {}


def test_path_is_the_one_on_the_drive(uploads, monkeypatch):
    """Many drives take "Back in Black" for "Back In Black" and keep the first one"""
    paths = [uploads.send(name, into=into, title=name)['path'] for name, into in (('1.mp3', 'Back In Black'), ('2.mp3', 'Back in Black'))]
    assert files(uploads.root) == sorted(paths)
    drive = {'': ['TinySonos'], 'TinySonos': ['Other', 'BACK In Black'], 'TinySonos/BACK In Black': ['1.mp3']}
    monkeypatch.setattr(os, 'listdir', lambda path: drive[os.path.relpath(path, uploads.root).replace('.', '')])
    assert uploads._on_disk('TinySonos/Back in Black/1.mp3') == 'TinySonos/BACK In Black/1.mp3'


def test_new_song_has_no_corrections_of_another(uploads, edits):
    uploads._taken = edits.has
    path = uploads.send('track01.mp3', title='Old')['path']
    uploads.library.update()
    edits.change({path: {'title': 'Corrected', 'artist': 'Wrong'}})
    undo = uploads.delete([path])['undo']
    uploads.library.update()
    assert uploads.undo(undo) == {} and path in edits.songs()       # The same song keeps them
    undo = uploads.delete([path])['undo']
    assert uploads.send('track01.mp3', title='New')['path'] == path.replace('01', '01 (2)')
    uploads.library.scan()

    def names():
        return sorted(track['song'] for album in uploads.library.published.db.values() for track in album['tracks'].values())
    assert names() == ['New'] and uploads.undo(undo) == {}
    uploads.library.update()
    assert names() == ['Corrected', 'New']
    assert edits.has(path.upper()) and not edits.has('x' + path)
    again = Edits(edits._folder, lambda: None)
    assert again.has(path.upper())      # Also after a restart
    again.change({path: {'title': '', 'artist': ''}})
    assert not again.has(path)


def test_limits_of_files(uploads, monkeypatch):
    monkeypatch.setattr('src.uploads.MAX_SONG', 100)
    with pytest.raises(FileError, match='too large'):
        uploads.add(io.BytesIO(b'x' * 101), 101, 'x.mp3', '', False)
    path = uploads.send('1.mp3', b'x' * 100)['path']
    with pytest.raises(ChangeError, match='too large'):
        uploads.add_cover(io.BytesIO(PNG), MAX_COVER + 1, path)

    class Full(io.BytesIO):
        def write(self, data):
            raise OSError(errno.ENOSPC, 'full')
    real = open

    def opened(name, mode='r', **more):
        if str(name).endswith('cover.png') and mode == 'xb':
            real(name, mode).close()        # A part of it is there already
            return Full()
        return real(name, mode, **more)
    monkeypatch.setattr('builtins.open', opened)
    with pytest.raises(ChangeError, match='not enough space'):
        uploads.add_cover(io.BytesIO(PNG), len(PNG), path)
    monkeypatch.undo()
    assert files(uploads.root) == [path]


# -- Library -----------------------------------------------------------------

def test_library_takes_over_single_files(folder):  # noqa: F811
    folder.put('a/1.mp3', title='One', album='A')
    folder.start()
    wait_for(lambda: folder.published and len(folder.published.songkey) == 1 and not folder.scanning)
    find = folder._find
    folder._find = lambda: pytest.fail('looked at the whole folder')
    folder.put('a/2.mp3', title='Two', album='A')
    folder.changed(['a/2.mp3'])
    wait_for(lambda: len(folder.published.songkey) == 2)
    folder._find = find


def test_changes_are_remembered(folder, monkeypatch):  # noqa: F811
    monkeypatch.setattr(folder, 'SAVE', .05)
    monkeypatch.setattr(folder, 'PAUSE', 0)
    folder.start()
    wait_for(lambda: not folder.scanning)
    folder.put('a/2.mp3', title='Two')
    folder.changed(['a/2.mp3'])
    wait_for(lambda: list(folder.make().files) == ['a/2.mp3'])


def test_rescan_still_looks_at_the_whole_folder(folder):  # noqa: F811
    folder.start()
    wait_for(lambda: not folder.scanning)
    folder.put('a/2.mp3', title='Two')
    folder.rescan()
    wait_for(lambda: folder.published and len(folder.published.songkey) == 1)


# -- Corrections -------------------------------------------------------------

@pytest.fixture
def edits(folder, tmp_path):  # noqa: F811
    result = Edits(lambda: str(tmp_path / 'data'), lambda: None)
    result.library = folder
    folder.edits = result.songs
    return result


def test_corrections_are_kept_apart(folder, edits, tmp_path):  # noqa: F811
    path = folder.put('x/1.mp3', title='Wrnog', artist='X', album='Y')
    before = path.read_bytes()
    folder.scan()
    edits.change({'x/1.mp3': {'title': 'Wrong', 'album': 'Z'}})
    folder.update()
    assert albums(folder) == [('Z', 'X', ['Wrong'])]
    assert path.read_bytes() == before
    again = Edits(lambda: str(tmp_path / 'data'), lambda: None)
    assert again.songs() == {'x/1.mp3': {'title': 'Wrong', 'album': 'Z'}}
    edits.change({'x/1.mp3': {'title': '', 'album': ''}})
    folder.update()
    assert albums(folder) == [('Y', 'X', ['Wrnog'])] and edits.songs() == {}


def test_correcting_one_album_leaves_the_other_in_the_folder(folder, edits):  # noqa: F811
    for artist in 'XY':
        for n in (1, 2):
            folder.put(f'f/{artist}{n}.mp3', title=f'{artist}{n}', artist=artist, album='Hits', track=n)
    folder.scan()
    edits.change({f'f/X{n}.mp3': {'albumartist': 'Xavier', 'artist': 'Xavier'} for n in (1, 2)})
    folder.update()
    assert albums(folder) == [('Hits', 'Xavier', ['X1', 'X2']), ('Hits', 'Y', ['Y1', 'Y2'])]


def test_new_cover_has_a_new_address(folder, edits):  # noqa: F811
    folder.put('x/1.mp3', title='A', album='Y', cover=JPEG)
    folder.scan()
    album = next(iter(folder.published.db.values()))
    key = next(iter(folder.published.db))
    assert album['thumbfile'] == f'/album-art/{key}.png' and 'owncover' not in album
    seen = {album['thumbfile']}
    for image in (PNG, JPEG + b'2'):
        edits.set_cover(['x/1.mp3'], image)
        folder.update()
        album = folder.published.db[key]
        assert album['owncover'] and album['thumbfile'] not in seen
        seen.add(album['thumbfile'])
        assert folder.cover(key)[0] == image == folder.cover(album['thumbfile'][11:-4])[0]
    assert all(folder.cover(path[11:-4]) for path in seen)      # Songs in the queue still have a previous one
    (folder.data / 'covers' / 'family.jpg').write_bytes(b'mine')
    again = Edits(lambda: str(folder.data), lambda: None)       # After a restart
    assert again.songs() and sorted(os.listdir(folder.data / 'covers')) == sorted(['family.jpg', edits._songs['x/1.mp3']['cover']])
    edits.change({'x/1.mp3': {'cover': ''}})
    folder.update()
    assert folder.cover(key)[0] == JPEG
    with pytest.raises(ChangeError, match='up to 20 MB'):
        edits.set_cover(['x/1.mp3'], PNG + b'x' * MAX_COVER)
    with pytest.raises(ChangeError):
        edits.set_cover(['x/1.mp3'], b'<svg onload=alert(1)>')


@pytest.mark.parametrize('content', ['', '{', '[]', '{"songs": []}', '{"songs": {"a": 5}}'])
def test_damaged_corrections_are_not_replaced(folder, edits, content):  # noqa: F811
    (folder.data / 'edits.json').write_text(content)
    assert 'can not be read' in edits.problem() and edits.songs() == {}
    with pytest.raises(ChangeError):
        edits.change({'a': {'title': 'b'}})
    with pytest.raises(ChangeError):
        edits.set_cover(['a'], JPEG)
    assert (folder.data / 'edits.json').read_text() == content


def test_failed_save_keeps_the_corrections(folder, edits, monkeypatch):  # noqa: F811
    edits.change({'a': {'title': 'b'}})

    def fail(*args):
        raise OSError(28, 'full')
    monkeypatch.setattr(os, 'replace', fail)
    with pytest.raises(ChangeError, match='could not be saved'):
        edits.change({'a': {'title': 'c'}})
    monkeypatch.undo()
    assert edits.songs() == {'a': {'title': 'b'}}
    assert json.loads((folder.data / 'edits.json').read_text())['songs'] == {'a': {'title': 'b'}}


# -- Requests ----------------------------------------------------------------

@pytest.fixture
def web(server, media, tmp_path_factory, monkeypatch):  # noqa: F811
    """The server with uploads and a folder instead of a Plex export"""
    data = tmp_path_factory.mktemp('data')
    for name in media.glob('*.json'):
        name.unlink()
    (media / 'own').mkdir()
    (media / 'own' / '1.mp3').write_bytes(mp3(title='Mine', artist='Me', album='Home'))
    monkeypatch.setattr(server, 'DATAPATH', str(data))
    monkeypatch.setattr(server, 'LIBRARY', 'folder')
    monkeypatch.setattr(server, 'UPLOADS', True)
    server.set_library({}, {}, {}, {}, {}, {})
    monkeypatch.setattr(server.music_folder, 'PAUSE', 0)
    server.load_db()
    httpd, base = serve(server, server.apihandler)

    def post(path, data=None, body=None, **headers):
        if body is None:
            return requests.post(base + path, json=data, headers=headers, timeout=5)
        return requests.post(base + path, data=body, headers={'Content-Type': 'application/octet-stream', **headers}, timeout=5)
    post.get = lambda path: requests.get(base + path, timeout=5).json()
    post.base, post.media, post.data = base, media, data
    post.album = lambda title: next((entry['key'] for entry in post.get('/albumlist/') if entry['title'] == title), None)
    wait_for(lambda: post.album('Home'))
    yield post
    httpd.shutdown()
    httpd.server_close()


def test_from_upload_to_speaker(server, web):  # noqa: F811
    song = mp3(title='New', artist='Someone', album='Fresh')
    assert web('/music/check', {'size': len(song)}).json() == {'Response': 'OK'}
    answer = web('/music/upload?name=n%C3%A9w%20%23%26.mp3&folder=In%20box', body=song).json()
    assert answer == {'Response': 'OK', 'result': 'added', 'path': 'TinySonos/In box/néw #&.mp3'}
    assert web('/music/foldercover?beside=' + requests.utils.quote(answer['path']), body=JPEG).json()['result'] == 'added'
    wait_for(lambda: (web.get(f"/album/{web.album('Fresh')}") or {}).get('thumbfile'))
    assert web('/music/upload?name=x.mp3', body=song).json()['result'] == 'same'
    assert web('/music/upload?name=a%2Bb.mp3', body=mp3(title='P')).json()['path'].endswith('/a+b.mp3')
    assert web.get(f"/albumadd/{web.album('Fresh')}") == {'Response': 'Added 1 Songs'}
    wait_for(lambda: web.get('/playing').get('title') == 'New')
    httpd, base = serve(server, server.mediahandler)
    path = web.get('/playing')['path'].split(f':{server.MEDIAPORT}')[1]
    assert requests.get(base + path, timeout=5).content == song
    httpd.shutdown()
    httpd.server_close()


def test_correct_delete_and_undo(server, web):  # noqa: F811
    web('/music/upload?name=1.mp3', body=mp3(title='A', artist='Beatels', album='Hlep'))
    wait_for(lambda: web.album('Hlep'))
    song = web.get('/album/' + web.album('Hlep'))['tracks']['1']['key']
    web('/playlists/new', {'name': 'P', 'add': {'song': song}})
    assert web('/music/edit', {'album': web.album('Hlep'), 'title': ' Help! ', 'artist': 'Beatles'}).json() == {'Response': 'OK'}
    wait_for(lambda: web.album('Help!'))
    album = web.get('/album/' + web.album('Help!'))
    assert (album['artist'], album['tracks']['1']['artist'], album['tracks']['1']['key']) == ('Beatles', 'Beatles', song)
    assert web('/music/edit', {'song': song, 'title': 'B'}).status_code == 200
    wait_for(lambda: web.get('/search/B')['total'] == 1)
    for shown in (web.get('/playlists/show/P.m3u8')['songs'], web.get('/showplaylist/P.m3u8')):
        assert (shown[0]['title'], shown[0]['artist'], shown[0]['album'], shown[0]['akey']) == ('B', 'Beatles', 'Help!', web.album('Help!'))
    assert web('/music/cover?album=' + web.album('Help!'), body=JPEG).status_code == 200
    wait_for(lambda: web.get('/album/' + web.album('Help!')).get('owncover'))
    web.get(f'/addsong/{song}')
    wait_for(lambda: (web.get('/playing').get('album_art') or '').endswith(web.get('/album/' + web.album('Help!'))['thumbfile']))
    undo = web('/music/delete', {'album': web.album('Help!')}).json()['undo']
    wait_for(lambda: not web.album('Help!'))
    assert web('/music/undo', {'id': undo}).status_code == 200
    wait_for(lambda: web.album('Help!'))


def test_covers_and_artists_after_a_correction(server, web):  # noqa: F811
    for n in (1, 2):
        web(f'/music/upload?name={n}.mp3&folder=K', body=mp3(title=str(n), artist='R', albumartist='R', album='K', track=n, cover=JPEG))
    wait_for(lambda: web.album('K') and len(web.get('/album/' + web.album('K'))['tracks']) == 2)
    song = web.get('/album/' + web.album('K'))['tracks']['1']['key']
    web('/music/edit', {'song': song, 'artist': 'Guest'})
    web.get('/albumadd/' + web.album('K'))
    wait_for(lambda: len(web.get('/queue')) == 1 and web.get('/playing').get('title'))
    for before, name in (('', 'Band'), ('Band', '')):
        web('/music/edit', {'album': web.album('K' + before), 'title': 'K' + name, 'artist': name})
        wait_for(lambda: web.album('K' + name) and web.get('/album/' + web.album('K' + name))['tracks']['2']['artist'] == (name or 'R'))
        assert web.get('/album/' + web.album('K' + name))['tracks']['1']['artist'] == 'Guest'
    httpd, base = serve(server, server.mediahandler)
    for shown in (web.get('/playing'), web.get('/queue')[0]):
        assert requests.get(base + shown['album_art'].split(f':{server.MEDIAPORT}')[1], timeout=5).content == JPEG
    httpd.shutdown()
    httpd.server_close()


def test_error_of_one_file_says_so(server, web, monkeypatch):  # noqa: F811
    """The page goes on with the next file then"""
    assert web('/music/upload?name=x.html', body=b'x').json()['file'] is True
    monkeypatch.setattr(server, 'UPLOADS', False)
    assert 'file' not in web('/music/upload?name=x.mp3', body=mp3()).json()


def test_new_song_after_a_corrected_one_was_deleted(web):
    first = web('/music/upload?name=1.mp3', body=mp3(title='Old', album='O')).json()['path']
    wait_for(lambda: web.album('O'))
    web('/music/edit', {'album': web.album('O'), 'title': 'Corrected'})
    wait_for(lambda: web.album('Corrected'))
    web('/music/delete', {'album': web.album('Corrected')})
    assert web('/music/upload?name=1.mp3', body=mp3(title='New', album='O')).json()['path'] == first.replace('1.mp3', '1 (2).mp3')
    wait_for(lambda: web.album('O') and not web.album('Corrected'))


def test_album_artist_right_after_a_song(server, web, monkeypatch):  # noqa: F811
    """The corrections count, also if the library does not have them yet"""
    for n in (1, 2):
        web(f'/music/upload?name={n}.mp3&folder=K', body=mp3(title=str(n), artist='R', album='K', track=n))
    wait_for(lambda: web.album('K') and len(web.get('/album/' + web.album('K'))['tracks']) == 2)
    key = web.album('K')
    songs = [track['key'] for track in web.get('/album/' + key)['tracks'].values()]
    update = server.music_folder.update
    monkeypatch.setattr(server.music_folder, 'update', lambda: None)
    web('/music/edit', {'song': songs[0], 'artist': 'Guest'})
    for name in ('Band', 'Group', '', 'Band'):
        assert web('/music/edit', {'album': key, 'artist': name}).status_code == 200
        corrected = {path[-5:]: edit.get('artist') for path, edit in server.edits.songs().items()}
        assert corrected == {'1.mp3': 'Guest', **({'2.mp3': name} if name else {})}
    monkeypatch.setattr(server.music_folder, 'update', update)


def test_too_large_upload_is_refused_at_once(web):
    with upload_by_hand(web, MAX_SONG + 1) as connection:
        answer = connection.recv(1000)
        while not answer.endswith(b'}'):        # It can come in parts
            answer += connection.recv(1000) or pytest.fail(f'incomplete: {answer}')
    assert b' 413 ' in answer and b'"file": true' in answer


def test_own_files_can_be_corrected_but_not_deleted(web):
    key = web.album('Home')
    answer = web('/music/delete', {'album': key})
    assert (answer.status_code, answer.json()['Error'][:10]) == (409, 'Only music')
    before = (web.media / 'own' / '1.mp3').read_bytes()
    assert web('/music/edit', {'album': key, 'title': 'House'}).status_code == 200
    wait_for(lambda: web.album('House'))
    assert (web.media / 'own' / '1.mp3').read_bytes() == before


@pytest.mark.parametrize('path, headers, status', [
    ('/music/upload?name=x.mp3', {'Content-Type': 'audio/mpeg'}, 415), ('/music/upload?name=x.mp3', {'Content-Type': 'text/plain'}, 415),
    ('/music/upload?name=x.html', {}, 409), ('/music/upload', {}, 409), ('/music/cover', {}, 409), ('/music/cover?album=1', {}, 409),
    ('/music/foldercover?beside=own/1.mp3', {}, 409), ('/music/other', {}, 415)])
def test_refused_files(web, path, headers, status):
    assert web(path, body=b'x' * 3000, **headers).status_code == status
    assert files(web.media) == ['a b/1.mp3', 'list.m3u', 'own/1.mp3']


@pytest.mark.parametrize('path, data', [
    ('/music/edit', {}), ('/music/edit', {'album': 'no', 'title': 'x'}), ('/music/edit', {'song': 'no', 'title': 'x'}),
    ('/music/edit', {'album': 'Home', 'title': 5}), ('/music/edit', {'album': 'Home', 'title': 'x' * 201}),
    ('/music/delete', {}), ('/music/delete', {'song': None}), ('/music/undo', {}), ('/music/nocover', {'album': [1]})])
def test_refused_changes(web, path, data):
    if data.get('album') == 'Home':
        data = {**data, 'album': web.album('Home')}
    assert web(path, data).status_code == 409


@pytest.mark.parametrize('path', ['/albumlist/', '/albums/recent', '/albums/all'])
def test_album_that_is_just_replaced(server, web, monkeypatch, path):  # noqa: F811
    """A request can see the keys of the previous library with the albums of the next one"""
    monkeypatch.setattr(server, 'db', {})
    assert web.get(path) == []


def test_get_changes_nothing(web):
    for path in ('/music/upload?name=x.mp3', '/music/delete', '/music/edit'):
        assert requests.get(web.base + path, timeout=5).text == '404 Error'


def test_pin_protects_the_music(server, web, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, 'pin', Pin('2468'))
    key, song = web.album('Home'), mp3(title='P')
    assert web.get('/music/status')['pin'] is True
    for answer in (web('/music/check', {}), web('/music/upload?name=x.mp3', body=song), web('/music/edit', {'album': key}),
                   web('/music/delete', {'album': key}), web('/music/cover?album=' + key, body=JPEG),
                   web('/music/foldercover?beside=x', body=JPEG), web('/music/undo', {'id': '1'})):
        assert (answer.status_code, answer.json()['pin']) == (403, True)
    assert web('/music/upload?name=x.mp3', body=song, **{'X-TinySonos-PIN': '2468'}).json()['result'] == 'added'


def upload_by_hand(web, length):
    """A connection that has sent the start of an upload"""
    host, port = web.base[7:].split(':')
    connection = socket.create_connection((host, int(port)), timeout=5)
    connection.sendall(b'POST /music/upload?name=x.mp3 HTTP/1.1\r\nHost: x\r\nContent-Type: application/octet-stream\r\n'
                       b'Content-Length: %d\r\n\r\nabc' % length)
    return connection


def test_large_refused_file_still_gets_its_answer(server, web, monkeypatch):  # noqa: F811
    """A browser sends everything before it looks at the answer"""
    monkeypatch.setattr(server, 'pin', Pin('2468'))
    with upload_by_hand(web, 20_000_003) as connection:
        connection.sendall(b'x' * 20_000_000)
        assert b' 403 ' in connection.recv(100)


def test_device_that_stops_sending_is_given_up(server, web, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, 'PATIENCE', .2)
    with upload_by_hand(web, 5000) as connection:
        assert b' 409 ' in connection.recv(100)
    assert files(web.media) == ['a b/1.mp3', 'list.m3u', 'own/1.mp3']


def test_other_song_of_a_playlist_keeps_its_names(server, web):  # noqa: F811
    """The key of a song in a file of another program can be the same by chance"""
    key = web.get('/album/' + web.album('Home'))['tracks']['1']['key']
    (web.media / 'list.m3u').write_text(f'#EXTM3U\n#EXTINF:1,Other - Name\n#PLEX ALBUM=1,SONG={key}\n/a b/1.mp3\n')
    assert [song['title'] for song in web.get('/showplaylist/list.m3u')] == ['Name']


def test_connection_that_breaks_leaves_nothing(web):
    with upload_by_hand(web, 5000):
        wait_for(lambda: any('.upload-' in name for name in files(web.media)))
    wait_for(lambda: files(web.media) == ['a b/1.mp3', 'list.m3u', 'own/1.mp3'])


@pytest.mark.parametrize('change, text', [
    (dict(UPLOADS=False), 'switched off'), (dict(LIBRARY='plex'), 'Plex export'), (dict(MEDIAPATH='/nowhere'), 'not available'),
    (dict(IN_CONTAINER=True), 'must be in a volume')])
def test_reasons_against_uploads(server, web, monkeypatch, change, text):  # noqa: F811
    assert web.get('/music/status') == {'uploads': True, 'uploads_problem': '', 'editing': True, 'folder': '/_music/TinySonos/',
                                        'types': list(server.MUSIC), 'pin': False, 'editing_problem': ''}
    for name, value in change.items():
        monkeypatch.setattr(server, name, value)
    status = web.get('/music/status')
    assert status['uploads'] is False and (text in status['uploads_problem'] or not server.UPLOADS)
    answer = web('/music/upload?name=x.mp3', body=mp3())
    assert answer.status_code == 409 and text in answer.json()['Error']


@pytest.mark.skipif(os.getuid() == 0, reason='root can always write')
def test_read_only_music_folder(server, web):  # noqa: F811
    web.media.chmod(0o555)
    try:
        assert ':ro' in web.get('/music/status')['uploads_problem']
        assert web('/music/upload?name=x.mp3', body=mp3()).status_code == 409
        assert web.get('/music/status')['editing'] is True
    finally:
        web.media.chmod(0o755)


def test_drive_that_is_away_gets_no_uploads(server, web):  # noqa: F811
    """An empty folder can be the place of a drive that is not connected"""
    shutil.rmtree(web.media / 'own')
    shutil.rmtree(web.media / 'a b')
    server.music_folder.rescan()
    wait_for(lambda: server.music_folder.error)
    assert web('/music/upload?name=x.mp3', body=mp3()).status_code == 409
    assert files(web.media) == ['list.m3u']


def test_uploads_are_off_by_default(server):  # noqa: F811
    assert server.UPLOADS is False


@pytest.mark.parametrize('name, file', [('CON', 'CON-'), ('a/b\\c:d', 'a-b-c-d'), ('..', ''), ('', ''), (None, ''), (' x. ', 'x'), ('\n\u202e', '')])
def test_file_names(name, file):
    assert file_name(name) == file
