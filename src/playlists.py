"""
Playlists for TinySonos: reads M3U files, and keeps the playlists made in the page.

Only playlists in the folder of TinySonos are ever changed. They are normal M3U
files. An extra comment line for each song holds what M3U has no place for.
"""

import collections
import hashlib
import json
import logging
import os
import posixpath
import re
import threading
import unicodedata
from typing import Callable, Dict, List, Optional
from urllib.parse import unquote, urlsplit

from src.library import URL_PREFIX

log = logging.getLogger(__name__)

EXTENSIONS = ('.m3u', '.m3u8')
OURS = '#TINYSONOS:'
FIELDS = ('length', 'title', 'path', 'album', 'artist', 'albumartist', 'skey', 'akey')
MAX_SONGS = 10000


class PlaylistError(Exception):
    """A change that is not possible. The text is meant for the user."""


# ----------------------------------------------------------------------------
# M3U files
# ----------------------------------------------------------------------------

def _seconds(length) -> int:
    """200, "200", "3:20" and "0:03:20" are the same; -1 if it is not known"""
    try:
        total = 0
        for part in str(length).split(':'):
            total = total * 60 + int(float(part))
        return total
    except ValueError:
        return -1


def _from_comment(line: str) -> Optional[Dict]:
    """The song that TinySonos wrote in this comment, or None"""
    try:
        data = json.loads(line[len(OURS):])
        song = {field: data.get(field) for field in FIELDS}
    except (ValueError, AttributeError):
        return None
    if not isinstance(song['path'], str) or not song['path'].startswith('/'):
        return None
    if any(isinstance(value, (dict, list)) for value in song.values()):
        return None
    if not re.fullmatch(r'\w+', str(song['akey'])):
        song['akey'] = None
    return song


def parse_m3u(text: str, folder: str = '', media: str = '') -> List[Dict]:
    """
    Return the songs of a playlist.

    Args:
        text: Content of the M3U file
        folder: Folder of the file, where relative paths start
        media: Music folder
    """
    songs = []
    song, ours = dict.fromkeys(FIELDS), None
    for line in re.split(r'[\r\n]+', text):     # splitlines() also splits at rare characters in names
        line = line.strip()
        if line.startswith('#EXTINF:'):     # length,artist - title
            length, _, title = line[len('#EXTINF:'):].partition(',')
            artist, dash, rest = title.partition(' - ')
            song['length'] = length
            song['title'] = rest if dash else title
            song['artist'] = artist if dash else None
        elif line.startswith('#PLEX'):      # PLEX ALBUM=33,SONG=38
            keys = re.search(r'=(\d+),[^=]*=(\d+)', line)
            if keys:
                song['akey'], song['skey'] = int(keys.group(1)), int(keys.group(2))
        elif line.startswith('#EXTALB:'):
            song['album'] = line[len('#EXTALB:'):]
        elif line.startswith('#EXTART:'):   # Album artist
            song['albumartist'] = line[len('#EXTART:'):]
        elif line.startswith(OURS):
            ours = _from_comment(line)
        elif line and not line.startswith('#'):
            song['path'] = _absolute(line, folder, media)
            songs.append({'id': len(songs), **(ours or song)})
            song, ours = dict.fromkeys(FIELDS), None
    return songs


def _absolute(path: str, folder: str, media: str) -> str:
    """Paths can be relative to the playlist. The music server knows them from the music folder."""
    if not folder or path.startswith('/') or re.match(r'[A-Za-z][\w+.-]*:', path):
        return path
    inside = os.path.relpath(os.path.normpath(os.path.join(folder, path)), media)
    return path if inside.split(os.sep)[0] == os.pardir else URL_PREFIX + inside


def read_m3u(path: str, media: str = '') -> List[Dict]:
    """Return the songs of a playlist file"""
    with open(path, 'rb') as file:
        return parse_m3u(_decode(file.read()), os.path.dirname(path), media)


def _decode(content: bytes) -> str:
    try:
        return content.decode('utf-8-sig')
    except UnicodeDecodeError:
        return content.decode('latin-1')    # Common for .m3u files of older programs


def list_m3u(path: str) -> List[str]:
    """Return the names of the playlist files in a folder"""
    try:
        return [name for name in os.listdir(path) if name.lower().endswith(EXTENSIONS)]
    except OSError as e:
        # The albums do not depend on it
        log.warning(f"The playlist folder is not available: {e}")
        return []


def find_m3u(folder: str, name: str) -> Optional[str]:
    """Return the path of a playlist in a folder, or None. Nothing outside of it, and no other files."""
    path = os.path.normpath(os.path.join(folder, name))
    inside = path.startswith(os.path.join(os.path.normpath(folder), ''))
    if inside and path.lower().endswith(EXTENSIONS) and os.path.isfile(path):
        return path
    return None


def format_m3u(songs: List[Dict], folder: str, media: str) -> bytes:
    """Return the content of a playlist file"""
    def line(value) -> str:
        return ' '.join(str(value or '').split())

    lines = ['#EXTM3U']
    for song in songs:
        name = line(song.get('title')) or posixpath.basename(song['path'])
        artist = line(song.get('artist'))
        lines.append(f"#EXTINF:{_seconds(song.get('length'))},{artist + ' - ' if artist else ''}{name}")
        if song.get('album'):
            lines.append('#EXTALB:' + line(song['album']))
        lines.append(OURS + json.dumps({field: song.get(field) for field in FIELDS}))
        path = song['path']
        if path.startswith(URL_PREFIX):     # For other programs: where the file is
            path = os.path.join(media, path[len(URL_PREFIX):])
            if folder == media or folder.startswith(os.path.join(media, '')):
                path = os.path.join('.', os.path.relpath(path, folder))
        lines.append(re.sub(r'[\r\n]', ' ', path))
    return ('\n'.join(lines) + '\n').encode('utf-8', 'replace')


def song_path(url: str) -> str:
    """The path on the music server, from the address that Sonos gets"""
    return unquote(urlsplit(url).path)


# ----------------------------------------------------------------------------
# Playlists made in the page
# ----------------------------------------------------------------------------

def _clean(name) -> str:
    """Return a playlist name that can be a file name on every system"""
    name = unicodedata.normalize('NFC', name) if isinstance(name, str) else ''
    name = re.sub(r'[/\\:*?"<>|]', '-', re.sub(r'[\x00-\x1f\x7f\ud800-\udfff]', ' ', name))
    name = ' '.join(name.split()).strip('. ')
    if not name:
        raise PlaylistError('The playlist needs a name')
    if len(name) > 80 or len(name.encode()) > 200:
        raise PlaylistError('This name is too long')
    return name


def _same(file: str) -> str:
    """Names that look the same are the same: Rock.m3u and rock.m3u8"""
    return unicodedata.normalize('NFC', os.path.splitext(file)[0]).casefold()


class Playlists:
    """
    Changes the playlist files of TinySonos.

    Several screens can edit at the same time. A change that names a song by its
    position also names the version (rev) of the playlist that the user saw.
    """

    UNDO = 20   # Changes that can be taken back

    def __init__(self, folder: Callable[[], str], media: str, others: Callable[[], List[str]],
                 on_change: Callable[[], None]):
        """
        Args:
            folder: Returns the folder to write to. Raises PlaylistError if there is none.
            media: Music folder
            others: Returns the names of the playlists that TinySonos only reads
            on_change: Called after every change
        """
        self._folder = folder
        self._media = os.path.normpath(media)
        self._others = others
        self._on_change = on_change
        self._lock = threading.RLock()
        self._undo = collections.OrderedDict()      # Id -> (file, content before, rev after)
        self._undo_id = 0

    def problem(self) -> str:
        """Why playlists can not be changed, or an empty text"""
        try:
            self._folder()
            return ''
        except PlaylistError as e:
            return str(e)

    def files(self) -> List[str]:
        """Names of the playlists that can be changed"""
        try:
            return list_m3u(self._folder())
        except PlaylistError:
            return []

    def path(self, file: str) -> Optional[str]:
        """Path of a playlist that can be changed, or None"""
        return os.path.join(self._folder(), file) if file in self.files() else None

    def read(self, file: str) -> Dict:
        """Return the version and the songs of a playlist"""
        content = self._load(file)
        return {'rev': self._rev(content), 'songs': self._songs(content)}

    def create(self, name: str, songs: List[Dict]) -> Dict:
        with self._lock:
            file = _clean(name) + '.m3u8'
            self._must_be_free(file)
            self._save(file, songs)
        self._on_change()
        return {'file': file, 'added': len(songs)}

    def rename(self, file: str, name: str) -> Dict:
        with self._lock:
            self._load(file)
            new = _clean(name) + os.path.splitext(file)[1]
            if new != file:
                self._must_be_free(new, file)
                self._do(os.rename, self._at(file), self._at(new))
        self._on_change()
        return {'file': new}

    def delete(self, file: str) -> Dict:
        with self._lock:
            content = self._load(file)
            self._do(os.remove, self._at(file))
            undo = self._remember(file, content, None)
        self._on_change()
        return {'undo': undo}

    def add(self, file: str, songs: List[Dict]) -> Dict:
        with self._lock:
            self._save(file, self._songs(self._load(file)) + songs)
        self._on_change()
        return {'added': len(songs)}

    def remove(self, file: str, rev: str, index: int) -> Dict:
        with self._lock:
            content, songs = self._load_version(file, rev, index)
            del songs[index]
            undo = self._remember(file, content, self._save(file, songs))
        self._on_change()
        return {'undo': undo}

    def move(self, file: str, rev: str, index: int, to: int) -> Dict:
        with self._lock:
            _, songs = self._load_version(file, rev, index, to)
            songs.insert(to, songs.pop(index))
            self._save(file, songs)
        self._on_change()
        return {}

    def undo(self, number: int) -> Dict:
        """Take back one removal, unless the playlist changed since"""
        with self._lock:
            if number not in self._undo:
                raise PlaylistError('This can no longer be undone')
            file, content, rev = self._undo[number]
            if rev is None:
                self._must_be_free(file)
            elif file not in self.files() or self._rev(self._load(file)) != rev:
                raise PlaylistError('The playlist was changed since')
            self._write(file, content)
            del self._undo[number]
        self._on_change()
        return {'file': file}

    # Everything below is called with the lock, except by read()

    def _at(self, file: str) -> str:
        return os.path.join(self._folder(), file)

    @staticmethod
    def _rev(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()[:16]

    @staticmethod
    def _do(action, *args):
        try:
            return action(*args)
        except OSError as e:
            log.error(f"Playlist not changed: {e}")
            raise PlaylistError('The playlist could not be saved')

    def _must_be_free(self, file: str, current: str = None):
        taken = [name for name in self.files() if name != current] + self._others()
        if current in taken:
            taken.remove(current)       # Both folders are the same
        if _same(file) in map(_same, taken):
            raise PlaylistError('There is already a playlist with this name')

    def _load(self, file: str) -> bytes:
        path = self.path(file) if isinstance(file, str) else None
        if not path:
            raise PlaylistError(self.problem() or 'This playlist can not be changed')
        try:
            with open(path, 'rb') as f:
                return f.read()
        except OSError as e:
            log.warning(f"Playlist not read: {e}")
            raise PlaylistError('The playlist could not be read')

    def _songs(self, content: bytes) -> List[Dict]:
        return parse_m3u(_decode(content), self._folder(), self._media)

    def _load_version(self, file: str, rev: str, *positions):
        content = self._load(file)
        songs = self._songs(content)
        if self._rev(content) != rev:
            raise PlaylistError('The playlist was changed on another screen')
        if not all(type(position) is int and 0 <= position < len(songs) for position in positions):
            raise PlaylistError('This song is not in the playlist')
        return content, songs

    def _save(self, file: str, songs: List[Dict]) -> str:
        if len(songs) > MAX_SONGS:
            raise PlaylistError(f'A playlist can have {MAX_SONGS:,} songs')
        content = format_m3u(songs, os.path.normpath(self._folder()), self._media)
        self._write(file, content)
        return self._rev(content)

    def _write(self, file: str, content: bytes):
        """Write a complete file or none"""
        def write():
            path = self._at(file)
            temporary = os.path.join(self._folder(), '.tinysonos.tmp')
            with open(temporary, 'wb') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, path)
        self._do(write)

    def _remember(self, file: str, content: bytes, rev: Optional[str]) -> int:
        self._undo_id += 1
        self._undo[self._undo_id] = (file, content, rev)
        while len(self._undo) > self.UNDO:
            self._undo.popitem(last=False)
        return self._undo_id
