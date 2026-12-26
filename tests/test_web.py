"""
Tests for the web page: what the server delivers, and that the page fits the server.
"""

import http.client
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_server import media, serve, server  # noqa: F401  (fixtures)

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'web'


@pytest.fixture
def fetch(server):  # noqa: F811
    """GET a path exactly as given (requests would clean it up); returns (headers, body)"""
    httpd, base = serve(server, server.apihandler)

    def get(path):
        connection = http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=5)
        connection.request('GET', path)
        response = connection.getresponse()
        return dict(response.getheaders()), response.read()
    yield get
    httpd.shutdown()
    httpd.server_close()


@pytest.mark.parametrize('path, kind', [('/', 'text/html'), ('/app.js', 'application/x-javascript'),
                                        ('/app.css', 'text/css'), ('/classic.html', 'text/html')])
def test_page_files(fetch, path, kind):
    headers, body = fetch(path)
    assert headers['Content-type'] == kind
    assert headers['Cache-Control'] == 'no-cache'
    assert body == (WEB / (path.strip('/') or 'index.html')).read_bytes()


@pytest.mark.parametrize('path', ['/../server.py', '/../../etc/passwd', '//etc/passwd', '/x/../../server.py',
                                  f'/{ROOT}/server.py', '/album-art/../server.py', '/album-art/../db.json'])
def test_files_outside_of_web_are_not_served(fetch, path):
    _, body = fetch(path)
    assert body == b'404 Error'


def test_album_cover(fetch, media):  # noqa: F811
    (media / 'album-art').mkdir()
    (media / 'album-art' / '7.png').write_bytes(b'cover')
    headers, body = fetch('/album-art/7.png')
    assert (headers['Content-type'], body) == ('image/png', b'cover')
    assert headers['Cache-Control'].startswith('max-age')
    headers, body = fetch('/album-art/8.png')
    assert (headers['Cache-Control'], body) == ('no-store', b'')


def test_new_album_data_is_noticed(fetch, media):  # noqa: F811
    data = json.loads((media / 'db.json').read_text())
    data['1']['title'] = 'Changed'
    (media / 'db.json').write_text(json.dumps(data))
    os.utime(media / 'db.json', (2e9, 2e9))
    assert json.loads(fetch('/albumlist/')[1])[0]['title'] == 'Changed'


def test_page_only_uses_existing_endpoints():
    """Every path that app.js asks for is handled by server.py"""
    script, handler = (WEB / 'app.js').read_text(), (ROOT / 'server.py').read_text()
    paths = set(re.findall(r"(?:api|send|sendVolume|EventSource|addButtons)\([`']/?([\w-]+)", script))
    paths |= set(re.findall(r'data-(?:send|add)="([\w-]+)', script))
    # Changes of playlists, which are POST requests
    paths |= {f'playlists/{name}' for name in re.findall(r"change\('(\w+)'", script)}
    paths |= set(re.findall(r"(?:post|fileRequest)\('(music/\w+)", script)) | {f'music/{name}' for name in re.findall(r"correct\('(\w+)'", script)}
    paths.add(re.search(r"`(music/\w+)\?name=", script).group(1))
    assert {'playlists/new', 'playlists/undo'} <= paths
    assert {'music/check', 'music/upload', 'music/foldercover', 'music/cover', 'music/nocover', 'music/edit', 'music/delete', 'music/undo'} <= paths
    assert {'state', 'current', 'speakers', 'setzone', 'playlist', 'events'} <= paths
    missing = [path for path in paths if not re.search(f"""/{path}['"/]""", handler)]
    assert missing == []


def test_page_needs_no_internet():
    for name in ('index.html', 'app.css', 'app.js'):
        links = re.findall(r'(?:src|href)="(https?:[^"]+)|url\((https?:[^)]+)|import .*(https?:\S+)', (WEB / name).read_text())
        assert links == [], name


def test_page_avoids_recent_browser_features():
    """Kitchen screens can have browsers that are many years old"""
    script, style = (WEB / 'app.js').read_text(), (WEB / 'app.css').read_text()
    code = re.sub(r'/\*.*?\*/|//[^\n]*', '', script, flags=re.S)
    assert not re.search(r'\w\?\.\w|\?\?|\.(replaceAll|at|flat|flatMap|fromEntries|allSettled)\(|\|\|=|&&=', code)
    rules = re.sub(r'/\*.*?\*/', '', style, flags=re.S)
    assert not re.search(r'color-mix|aspect-ratio|inset:|(?<!grid-)(?<!column-)gap:|\d[ds]v[hw]|:has\(|:is\(|clamp\(', rules)


@pytest.mark.skipif(not shutil.which('node'), reason='needs Node.js')
def test_what_the_page_does():
    result = subprocess.run(['node', str(ROOT / 'tests' / 'page.js')], capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stdout + result.stderr


def test_classic_page_quotes_playlist_names():
    page = (WEB / 'classic.html').read_text()
    assert 'encodeURI(name)' not in page
    assert "encodeURIComponent(name).replace(/'/g, '%27')" in page


@pytest.mark.skipif(not shutil.which('node'), reason='needs Node.js')
def test_script_syntax():
    subprocess.run(['node', '--check', str(WEB / 'app.js')], check=True)
