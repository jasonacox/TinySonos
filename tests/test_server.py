"""
Tests for server.py wiring (no Sonos hardware needed).
"""

import json
import sys

import pytest

from tests.mock_sonos import MockSonos


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr('src.discovery.find_coordinator', MockSonos)
    monkeypatch.delitem(sys.modules, 'server', raising=False)
    import server
    yield server
    server.controller.stop()


def test_load_db_reaches_controller(server, monkeypatch, tmp_path):
    """Albums are added from the loaded database, with the detected media host"""
    track = {'song': 'Song 1', 'key': 'k1', 'path': ['/a b/1.mp3']}
    files = {
        'db': {'1': {'key': 1, 'title': 'Album', 'tracks': {'1': track}}},
        'db.songkey': {'k1': ['1']},
        'db.added': {}, 'db.albums': {}, 'db.artists': {}, 'db.songs': {},
    }
    for name, content in files.items():
        (tmp_path / f'{name}.json').write_text(json.dumps(content))
    monkeypatch.setattr(server, 'MEDIAPATH', str(tmp_path))

    server.load_db()

    songs = server.controller._load_album_songs('1')
    assert [song['path'] for song in songs] == [
        f'http://{server.MEDIAHOST}:{server.MEDIAPORT}/a%20b/1.mp3']
    assert server.controller.db_songkey == {'k1': ['1']}
