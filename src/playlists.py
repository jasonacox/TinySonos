"""
Playlists for TinySonos: reads M3U files, and keeps the playlists made in the page.

Only playlists that TinySonos made are ever changed. They are normal M3U files.
A comment marks them, and one for each song holds what M3U has no place for.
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
MARK = b'#EXTM3U\n#TINYSONOS\n'       # Start of the files that TinySonos made
FIELDS = ('length', 'title', 'path', 'album', 'artist', 'albumartist', 'skey', 'akey')
MAX_SONGS = 10000
TAKEN = 'There is already a playlist with this name'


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
    except (ValueError, OverflowError):
        return -1


def _from_comment(line: str) -> Optional[Dict]:
    """The song that TinySonos wrote in this comment, or None"""
    try:
        data = json.loads(line[len(OURS):])
        song = {field: data.get(field) for field in FIELDS}
    except (ValueError, AttributeError, RecursionError):
        return None
    if not isinstance(song['path'], str) or not song['path']:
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
            if ours and not _still_there(ours['path'], line, folder, media):
                ours = None         # Another program changed the file
            songs.append({'id': len(songs), **(ours or song)})
            song, ours = dict.fromkeys(FIELDS), None
    return songs


def _visible(path: str, folder: str, media: str) -> str:
    """The line for a song that other programs understand: where the file is"""
    if path.startswith(URL_PREFIX):
        path = os.path.join(media, path[len(URL_PREFIX):])
        if folder == media or folder.startswith(os.path.join(media, '')):
            path = os.path.join('.', os.path.relpath(path, folder))
    return re.sub(r'[\r\n]', ' ', path).encode('utf-8', 'replace').decode()


def _still_there(path: str, line: str, folder: str, media: str) -> bool:
    """True if this line of a file is still for the path that TinySonos wrote in its comment"""
    if line == _visible(path, folder, media).strip():
        return True
    # The music folder can have another name now, e.g. in a container
    return path.startswith(URL_PREFIX) and line.endswith(_visible(path, '', '/').strip())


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


def _playlist_files(path: str) -> List[str]:
    return [name for name in os.listdir(path) if name.lower().endswith(EXTENSIONS)]


def list_m3u(path: str) -> List[str]:
    """Return the names of the playlist files in a folder"""
    try:
        return _playlist_files(path)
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

    lines = []
    for song in songs:
        name = line(song.get('title')) or posixpath.basename(song['path'])
        artist = line(song.get('artist'))
        lines.append(f"#EXTINF:{_seconds(song.get('length'))},{artist + ' - ' if artist else ''}{name}")
        if song.get('album'):
            lines.append('#EXTALB:' + line(song['album']))
        lines.append(OURS + json.dumps({field: song.get(field) for field in FIELDS}))
        lines.append(_visible(song['path'], folder, media))
    return MARK + ''.join(line + '\n' for line in lines).encode('utf-8', 'replace')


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
    name = re.sub('[\u202a-\u202e\u2066-\u2069]', '', name)     # They change the direction of the text around it
    name = ' '.join(name.split()).strip('. ')
    if re.fullmatch(r'(con|prn|aux|nul|com\d|lpt\d)', name, re.IGNORECASE):
        name += '-'         # Windows can not have these
    if not any(unicodedata.category(letter)[0] in 'LNPS' for letter in name):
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
            self._names()
            return ''
        except PlaylistError as e:
            return str(e)

    def names(self) -> List[str]:
        """Names of all playlists in the folder"""
        try:
            return self._names()
        except PlaylistError:
            return []

    def files(self) -> List[str]:
        """Names of the playlists that can be changed: those that TinySonos made"""
        return [file for file in self.names() if self._is_ours(file)]

    def path(self, file: str) -> Optional[str]:
        """Path of a playlist in the folder, or None"""
        return os.path.join(self._folder(), file) if file in self.names() else None

    def read(self, file: str) -> Dict:
        """Return the version and the songs of a playlist"""
        content = self._load(file)
        return {'rev': self._rev(content), 'songs': self._songs(content)}

    def create(self, name: str, songs: List[Dict]) -> Dict:
        with self._lock:
            file = _clean(name) + '.m3u8'
            self._must_be_free(file, others=self._others())
            self._save(file, songs, new=True)
        self._on_change()
        return {'file': file, 'added': len(songs)}

    def rename(self, file: str, name: str) -> Dict:
        with self._lock:
            self._load(file)
            new = _clean(name) + os.path.splitext(file)[1]
            if new != file:
                self._must_be_free(new, file, self._others())
                old, target = self._at(file), self._at(new)
                # The same file has both names if only upper and lower case differ
                if os.path.lexists(target) and not self._do(os.path.samefile, old, target):
                    raise PlaylistError(TAKEN)
                self._do(os.rename, old, target)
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
            if type(number) is not int or number not in self._undo:
                raise PlaylistError('This can no longer be undone')
            file, content, rev = self._undo[number]
            if rev is None:
                self._must_be_free(file)
            elif file not in self._names() or self._rev(self._load(file)) != rev:
                raise PlaylistError('The playlist was changed since')
            self._write(file, content, new=rev is None)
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

    def _names(self) -> List[str]:
        """Without a complete list, a change could hit another playlist: raises PlaylistError"""
        try:
            return _playlist_files(self._folder())
        except OSError as e:
            log.warning(f"The playlist folder is not available: {e}")
            raise PlaylistError('The playlist folder is not available')

    def _is_ours(self, file: str) -> bool:
        try:
            with open(self._at(file), 'rb') as f:
                return f.read(len(MARK)) == MARK
        except OSError:
            return False

    def _must_be_free(self, file: str, current: str = None, others: List[str] = ()):
        taken = [name for name in self._names() if name != current] + [name for name in others if name != current]
        if _same(file) in map(_same, taken):
            raise PlaylistError(TAKEN)

    def _load(self, file: str) -> bytes:
        if file not in self._names():
            raise PlaylistError('This playlist is no longer there')
        try:
            with open(self._at(file), 'rb') as f:
                content = f.read()
        except OSError as e:
            log.warning(f"Playlist not read: {e}")
            raise PlaylistError('The playlist could not be read')
        if not content.startswith(MARK):
            raise PlaylistError('Another program made this playlist. To change it, add it to a new playlist.')
        return content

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

    def _save(self, file: str, songs: List[Dict], new: bool = False) -> str:
        if len(songs) > MAX_SONGS:
            raise PlaylistError(f'A playlist can have {MAX_SONGS:,} songs')
        content = format_m3u(songs, os.path.normpath(self._folder()), self._media)
        self._write(file, content, new)
        return self._rev(content)

    def _write(self, file: str, content: bytes, new: bool = False):
        """Write a complete file or none. A new file never replaces one, even if the list of files missed it."""
        path, temporary = self._at(file), os.path.join(self._folder(), '.tinysonos.tmp')

        def write():
            with open(temporary, 'wb') as f:
                f.write(content)
                f.flush()
                os.fsync(f.fileno())
            if new:
                open(path, 'x').close()     # Fails if there is one
            try:
                os.replace(temporary, path)
            except OSError:
                if new and os.path.getsize(path) == 0:
                    os.remove(path)     # Or the empty file would keep the name
                raise
        try:
            self._do(write)
        except PlaylistError as e:
            raise PlaylistError(TAKEN) if isinstance(e.__context__, FileExistsError) else e

    def _remember(self, file: str, content: bytes, rev: Optional[str]) -> int:
        self._undo_id += 1
        self._undo[self._undo_id] = (file, content, rev)
        while len(self._undo) > self.UNDO:
            self._undo.popitem(last=False)
        return self._undo_id
