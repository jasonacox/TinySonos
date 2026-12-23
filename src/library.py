"""
Music folder library for TinySonos: finds the music files in a folder and reads
title, artist, album and cover from them, so that no other program is needed.
"""

import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

from tinytag import TinyTag

log = logging.getLogger(__name__)

# Paths of songs on the media server start with this, so that they cannot be
# confused with the paths of playlists, where DROPPREFIX applies
URL_PREFIX = '/_music/'

MUSIC = ('.mp3', '.m4a', '.aac', '.flac', '.ogg', '.oga', '.wav', '.aif', '.aiff', '.wma')
COVER_NAME = re.compile(r'(cover|folder|front|album|albumart)\.(jpe?g|png)$', re.I)
DISC_FOLDER = re.compile(r'(?:cd|disc|disk)[\s._-]*(\d{1,2})$', re.I)
TRACK_NUMBER = re.compile(r'(\d{1,3})(?:[\s._-]+)(?=\S)')
# Folders that storage devices use for themselves
NOT_MUSIC = {'@eadir', '#recycle', '#snapshot', '@recycle', '@recently-snapshot', '$recycle.bin',
             'system volume information', 'lost+found'}
IMAGE_TYPES = ((b'\xff\xd8\xff', 'image/jpeg'), (b'\x89PNG', 'image/png'), (b'GIF8', 'image/gif'))


class Song(NamedTuple):
    """What is known about one music file"""
    title: str
    artist: str
    albumartist: str
    album: str
    track: int
    disc: int
    length: int
    cover: bool     # Has a cover inside
    readable: bool


class Library(NamedTuple):
    """The music database in the same form as the files of a Plex export"""
    db: Dict
    added: Dict
    albums: Dict
    artists: Dict
    songs: Dict
    songkey: Dict


def read_song(path: str) -> Song:
    """Read the tags of a music file; the file name is used for what is missing."""
    name = os.path.splitext(os.path.basename(path))[0]
    number = TRACK_NUMBER.match(name)
    title, track = (name[number.end():], int(number.group(1))) if number else (name, 0)

    def text(value) -> str:
        return ' '.join(str(value or '').replace('\0', ' ').split())

    try:
        tag = TinyTag.get(path, image=True)
    except OSError:
        raise
    except Exception as e:
        # Not known to the tag reader (such as .aac) or damaged. Sonos decides whether it plays.
        log.debug(f"No tags in {path}: {e}")
        return Song(title, '', '', '', track, 0, 0, False, os.path.getsize(path) > 0)
    return Song(text(tag.title) or title, text(tag.artist), text(tag.albumartist), text(tag.album),
                tag.track or track, tag.disc or 0, int(tag.duration or 0),
                tag.images.any is not None,
                bool(tag.duration) or path.lower().endswith('.aac'))   # These have no length


def _key(*parts: str) -> str:
    """A number that stays the same for the same album or song, also after a restart."""
    return str(int(hashlib.sha1('\0'.join(parts).encode('utf-8')).hexdigest()[:12], 16))


def _without_disc(folder: str) -> str:
    """The folder of the album, for songs in a folder like "CD 2"."""
    return os.path.dirname(folder) if DISC_FOLDER.match(os.path.basename(folder)) else folder


def build_library(files: Dict[str, Tuple[float, int, Song]], images: Dict[str, str]) -> Tuple[Library, Dict]:
    """
    Group songs to albums.

    Args:
        files: (time of change, size, song) by path relative to the music folder
        images: Path of the cover image by folder

    Returns:
        The library, and where to find the cover of each album: (path, is inside of a song)
    """
    groups = defaultdict(list)
    for path, (changed, _, song) in files.items():
        if not song.readable:
            continue
        folder = _without_disc(os.path.dirname(path))
        if song.album and song.albumartist:
            album_id = ('artist', song.album.casefold(), song.albumartist.casefold())
        elif song.album:
            album_id = ('folder', song.album.casefold(), folder)    # Can have a different artist per song
        else:
            album_id = ('untagged', folder)
        groups[album_id].append((path, changed, song))

    library, covers, added = Library({}, {}, {}, {}, {}, {}), {}, []
    for album_id, members in groups.items():
        def position(member):
            path, _, song = member
            disc = song.disc or int((DISC_FOLDER.match(os.path.basename(os.path.dirname(path))) or [0, 0])[1])
            return disc or 1, song.track or 9999, path.casefold(), path
        members.sort(key=position)
        first_path, _, first = members[0]
        folder = _without_disc(os.path.dirname(first_path))
        artists = {song.artist.casefold(): song.artist for *_, song in members if song.artist}
        artist = first.albumartist or (
            next(iter(artists.values())) if len(artists) == 1 else
            'Various Artists' if artists else os.path.basename(os.path.dirname(folder)) or 'Unknown Artist')
        title = first.album or os.path.basename(folder) or 'Other Songs'

        key = _key(*album_id)
        image = next((images[place] for place in (os.path.dirname(first_path), folder) if place in images), None)
        inside = next((path for path, _, song in members if song.cover), None)
        if image or inside:
            covers[key] = (image or inside, not image)
        tracks = {}
        for number, (path, _, song) in enumerate(members, 1):
            song_key = _key(path)
            tracks[str(number)] = {'song': song.title, 'artist': song.artist or artist, 'length': song.length,
                                   'key': song_key, 'path': [URL_PREFIX + path]}
            library.songkey[song_key] = [key]
            library.songs.setdefault(song.title, []).append(key)
            library.artists.setdefault(song.artist or artist, []).append(key)
        newest = max(changed for _, changed, _ in members)
        library.db[key] = {'title': title, 'artist': artist, 'added': newest, 'tracks': tracks,
                           'thumbfile': f'/album-art/{key}.png' if key in covers else None}
        library.albums.setdefault(title, []).append(key)
        added.append((newest, key))
    for number, (when, key) in enumerate(sorted(added, reverse=True)):
        library.added[f'{when:.0f}.{number:06d}'] = key
    return library, covers


class MusicFolder:
    """
    Keeps the library of a music folder up to date in its own thread. Only
    reads the folder. What it learns is kept in a file elsewhere, so that a
    restart only has to read new and changed songs.
    """

    RESCAN = 30 * 60    # Seconds between looking for changes
    PUBLISH = 15        # Seconds between handing out an incomplete library, while there is none yet
    CACHE_NAME = 'library.json'
    CACHE_VERSION = 1

    def __init__(self, root: str, find_datapath: Callable[[], Optional[str]],
                 on_library: Callable[[Library], None], on_status: Callable[[Dict], None]):
        """
        Args:
            root: The music folder
            find_datapath: Returns the folder to remember in what was read, or None. Called at the start.
            on_library: Called with every new library, from the thread of this class
            on_status: Called when the result of status() changed
        """
        self.root = root
        self.find_datapath = find_datapath
        self.cache_file: Optional[str] = None
        self.on_library = on_library
        self.on_status = on_status
        self.files: Dict[str, Tuple[float, int, Song]] = {}
        self.images: Dict[str, str] = {}
        self.covers: Dict[str, Tuple[str, bool]] = {}
        self.published = None
        self._images_changed = False
        self.counts = {'songs': 0, 'albums': 0}
        self.scanning, self.done, self.total, self.error = False, 0, 0, ''
        self._wake = threading.Event()
        self._start_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        """Start looking after the folder; does nothing if it is running already."""
        with self._start_lock:
            if not self._thread:
                self.scanning = True
                self._thread = threading.Thread(target=self._run, name="MusicFolder", daemon=True)
                self._thread.start()

    def rescan(self):
        """Look for changes now."""
        self._wake.set()

    def status(self) -> Dict:
        """How far the reading is, for the web page."""
        return {'source': 'folder', 'scanning': self.scanning, 'done': self.done, 'total': self.total,
                'error': self.error, **self.counts}

    def cover(self, key: str) -> Optional[Tuple[bytes, str]]:
        """Returns (image, content type) of an album, or None."""
        path, inside = self.covers.get(key, (None, False))
        if not path:
            return None
        path = os.path.join(self.root, path)
        try:
            if inside:
                image = TinyTag.get(path, tags=True, duration=False, image=True).images.any
                data = image.data if image else b''
            else:
                with open(path, 'rb') as f:
                    data = f.read()
        except Exception as e:
            log.debug(f"No cover in {path}: {e}")
            return None
        return next(((data, kind) for start, kind in IMAGE_TYPES if data.startswith(start)), None)

    def _run(self):
        self._load_cache()
        while True:
            self._wake.clear()
            try:
                self.scan()
            except Exception as e:
                log.error(f"Error reading the music folder: {e}", exc_info=True)
            self._wake.wait(self.RESCAN)

    def scan(self):
        """Compare the folder with what is known, read new and changed songs, and hand out the result."""
        self.scanning, self.done, self.total = True, 0, 0
        self._report()
        try:
            found = self._find()
            if found is None:
                return
            known = self.files
            files = {path: known[path] for path, state in found.items()
                     if path in known and known[path][:2] == state}
            new = [path for path in found if path not in files]
            self.done, self.total = len(files), len(found)
            if new:
                log.info(f"Music folder: {len(found)} songs, reading {len(new)} new or changed ones")
            self._read(new, found, files)
            self.files = files
            self._publish(files)
            if new or len(files) != len(known) or self._images_changed:
                self._save_cache()
        finally:
            self.scanning = False
            self._report()

    def _find(self) -> Optional[Dict[str, Tuple[float, int]]]:
        """
        Find the music files.

        Returns:
            (time of change, size) by path, or None if the folder is not available
        """
        found, images, failed, visited = {}, {}, [], set()
        try:
            empty = not os.listdir(self.root)
        except OSError as e:
            self.error = 'The music folder is not available'
            log.warning(f"{self.error}: {e}")
            return None
        if empty and self.files:
            # An unmounted share looks like this. Keep the library until it is back.
            self.error = 'The music folder is empty'
            log.warning(f"{self.error}: {self.root}")
            return None

        for folder, folders, names in os.walk(self.root, followlinks=True,
                                              onerror=lambda e: failed.append(os.path.relpath(e.filename, self.root))):
            real = os.path.realpath(folder)
            if real in visited:     # A link to a folder that was here already
                folders.clear()
                continue
            visited.add(real)
            folders[:] = sorted(name for name in folders if name[0] != '.' and name.casefold() not in NOT_MUSIC)
            place = os.path.relpath(folder, self.root)
            place = '' if place == '.' else place
            for name in sorted(names):
                path = os.path.join(place, name)
                if name.startswith('.'):
                    continue
                if COVER_NAME.match(name):
                    images.setdefault(place, path)
                elif name.lower().endswith(MUSIC):
                    try:
                        path.encode('utf-8')    # Otherwise the name cannot be part of a web address
                        info = os.stat(os.path.join(folder, name))
                        found[path] = (info.st_mtime, info.st_size)
                    except UnicodeEncodeError:
                        log.warning(f"Skipping a file whose name is not valid: {path!r}")
                    except OSError as e:
                        log.debug(f"Skipping {path!r}: {e}")
        for place in failed:
            log.warning(f"Music folder: cannot read {place!r}, keeping what is known about it")
            for path, entry in self.files.items():
                if path.startswith(place + os.sep):
                    found.setdefault(path, entry[:2])
            images = {**{folder: path for folder, path in self.images.items()
                         if folder == place or folder.startswith(place + os.sep)}, **images}
        self._images_changed = images != self.images
        self.images = images
        self.error = ''
        return found

    def _read(self, paths: List[str], found: Dict, files: Dict):
        """Read songs into files, several at a time because network drives are slow to answer."""
        def read(path):
            try:
                return path, read_song(os.path.join(self.root, path))
            except OSError as e:
                log.debug(f"Cannot read {path!r}: {e}")
                return path, None   # Try again next time

        published = reported = time.monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            for path, song in pool.map(read, paths):
                self.done += 1
                if song:
                    files[path] = (*found[path], song)
                now = time.monotonic()
                if now - reported > 1:
                    reported = now
                    self._report()
                if not self.files and now - published > self.PUBLISH:
                    self._publish(files)
                    published = time.monotonic()

    def _publish(self, files: Dict):
        """Hand out the library, if it changed."""
        library, covers = build_library(files, self.images)
        self.covers = covers
        self.counts = {'songs': len(library.songkey), 'albums': len(library.db)}
        if library != self.published:
            self.published = library
            self.on_library(library)

    def _report(self):
        self.on_status(self.status())

    def _load_cache(self):
        datapath = self.find_datapath()
        if not datapath:
            return
        self.cache_file = os.path.join(datapath, self.CACHE_NAME)
        try:
            with open(self.cache_file, encoding='utf-8') as f:
                data = json.load(f)
            if data['version'] == self.CACHE_VERSION and data['root'] == self.root:
                self.files = {path: (changed, size, Song(*song)) for path, (changed, size, song) in data['files'].items()}
                self.images = data['images']
                self._publish(self.files)   # There is music right away, changes follow
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"Reading the music folder anew, {self.cache_file} is not valid: {e}")
            self.files, self.images = {}, {}

    def _save_cache(self):
        if not self.cache_file:
            return
        try:
            new = self.cache_file + '.new'
            with open(new, 'w', encoding='utf-8') as f:
                json.dump({'version': self.CACHE_VERSION, 'root': self.root,
                           'images': self.images, 'files': self.files}, f)
            os.replace(new, self.cache_file)
        except OSError as e:
            log.warning(f"Cannot write {self.cache_file}, so the next start takes longer: {e}")
