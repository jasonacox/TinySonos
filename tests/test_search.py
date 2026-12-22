"""
Tests for the song search.
"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from src.search import SongIndex, fold
from tests.test_server import get, media, serve, server, wait_for  # noqa: F401  (fixtures)


def album(title, artist, *songs):
    return {'title': title, 'artist': artist, 'thumbfile': None, 'tracks': {
        str(n): {'song': song, 'artist': by or artist, 'key': f'{title}-{n}', 'length': 200}
        for n, (song, by) in enumerate(songs, 1)}}


@pytest.fixture
def index():
    return SongIndex({
        '1': album('Evening', 'Beyoncé', ('Halo', None), ('Love On Top', None), ('Crazy in Love', None)),
        '2': album('Hits', 'Various', ('Love', 'John Lennon'), ('Don’t Stop', 'Fleetwood Mac'),
                   ('All You Need Is Love', 'The Beatles'), ('T.N.T.', 'AC/DC')),
        '4': album('Signs', '!!!', ('+', 'Ed Sheeran'), ('Me and Giuliani', None)),
        '3': album('東京', '椎名林檎', ('丸ノ内サディスティック', None)),
    })


def titles(index, text, **options):
    return [song['title'] for song in index.search(text, **options)[0]]


@pytest.mark.parametrize('text, expected', [
    ('love', ['Love', 'Love On Top', 'All You Need Is Love', 'Crazy in Love']),     # Best match first
    ('beyonce love', ['Crazy in Love', 'Love On Top']),
    ('LOVE beyoncé', ['Crazy in Love', 'Love On Top']),
    ("don't stop", ['Don’t Stop']),
    ('dont stop', ['Don’t Stop']),
    ('stop fleet', ['Don’t Stop']),
    ('tnt', ['T.N.T.']),
    ('ac/dc', ['T.N.T.']),
    ('内サ', ['丸ノ内サディスティック']),
    ('evening', []),    # Albums are found by the page
    ('nothing like this', []),
    ('', []), (' ', []), ('?!', []), ('.*', []), ('+', ['+']), ('!!!', ['Me and Giuliani']),
])
def test_search(index, text, expected):
    assert titles(index, text) == expected
    assert index.search(text)[1] == len(expected)


def test_limit_keeps_the_best_and_counts_all(index):
    songs, total = index.search('love', limit=1)
    assert ([song['title'] for song in songs], total) == (['Love'], 4)


def test_incomplete_data():
    index = SongIndex({'1': {'tracks': {'1': {'song': None, 'key': 'a'}, '2': {'song': 'Named', 'artist': None}}},
                       '2': {'title': 'Without tracks', 'tracks': None}, '3': {}})
    assert index.search('named')[0] == [{'key': None, 'title': 'Named', 'artist': '', 'length': None,
                                         'album': '', 'albumkey': '1', 'thumbfile': None}]


def test_endpoint_finds_songs_that_can_be_added(get):  # noqa: F811
    answer = get('/search/song%202%20artist')
    assert (answer['total'], answer['songs'][0]['title']) == (1, 'Song 2')
    assert get(f"/addsong/{answer['songs'][0]['key']}") == {'Response': 'Added 1 Song'}
    wait_for(lambda: get('/playing').get('title') == 'Song 2')
    assert get('/search/') == {'songs': [], 'total': 0}
    assert get('/search/a%2Fb%3Fc%25%20%C3%A9') == {'songs': [], 'total': 0}


def test_single_song_is_recognized_when_sonos_fetches_it(server, get):  # noqa: F811
    """Otherwise a bad file would be tried forever instead of skipped"""
    get('/addsong/k1')
    wait_for(lambda: get('/playing').get('title') == 'Song 1')
    song = get('/playing')
    assert song['path'] == f'http://{server.MEDIAHOST}:{server.MEDIAPORT}/a%20b/1.mp3'
    server.controller.note_media_request('/a%20b/1.mp3')
    assert server.controller._was_fetched(song)


def test_library_that_is_being_exported(server, get, media):  # noqa: F811
    """The export writes the files one after the other; nothing gets lost and nothing breaks"""
    data, keys = (json.loads((media / name).read_text()) for name in ('db.json', 'db.songkey.json'))
    data['1']['tracks']['3'] = {'song': 'Brand New', 'artist': 'A', 'length': 1, 'key': 'k3', 'path': ['/3.mp3']}

    (media / 'db.json').write_text(json.dumps(data)[:-5])       # Half written
    os.utime(media / 'db.json', (2e9, 2e9))
    assert get('/search/song')['total'] == 2                    # Still the old library

    (media / 'db.json').write_text(json.dumps(data))
    os.utime(media / 'db.json', (2e9 + 1, 2e9 + 1))
    assert get('/search/brand')['total'] == 1
    assert 'not found' in get('/addsong/k3')['Error']           # Its key comes later

    (media / 'db.songkey.json').write_text(json.dumps({**keys, 'k3': ['1']}))
    os.utime(media / 'db.songkey.json', (2e9 + 2, 2e9 + 2))
    get('/search/brand')
    assert get('/addsong/k3') == {'Response': 'Added 1 Song'}


@pytest.mark.skipif(not shutil.which('node'), reason='needs Node.js')
def test_page_and_server_simplify_text_the_same_way():
    texts = ['Beyoncé', 'Don’t Stop', "Don't  Stop!", 'AC/DC', 'T.N.T.', 'Sigur Rós – Hoppípolla', '丸ノ内サ', 'a_b', '¿Qué?', '(What’s) Up…', '', '+', ' !!! ', '=', '...', '÷']
    script = (Path(__file__).resolve().parents[1] / 'web' / 'app.js').read_text()
    function = re.search(r'const fold = .*?\n\};', script, re.S).group(0)
    code = f'{function} console.log(JSON.stringify({json.dumps(texts)}.map(fold)))'
    output = subprocess.run(['node', '-e', code], check=True, capture_output=True, text=True).stdout
    assert json.loads(output) == [fold(text) for text in texts]
