"""
Music folder library for TinySonos: finds the music files in a folder and reads
title, artist, album and cover from them, so that no other program is needed.
"""

import hashlib
import itertools
import json
import logging
import os
import queue
import re
import stat
import threading
import time
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Tuple

from tinytag import TinyTag

log = logging.getLogger(__name__)

# Paths of songs on the media server start with this, so that they cannot be
# confused with the paths of playlists, where DROPPREFIX applies
URL_PREFIX = '/_music/'

MUSIC = ('.mp3', '.m4a', '.aac', '.flac', '.ogg', '.oga', '.wav', '.aif', '.aiff', '.wma')
COVER_NAME = re.compile(r'(cover|folder|front|album|albumart)\.(jpe?g|png)$', re.I)
DISC_FOLDER = re.compile(r'(?:cd|disc|disk)[\s._-]*(\d{1,2})(?:[\s._-].*)?$', re.I)   # "CD 2" or "Disc1 - Live"
TRACK_NUMBER = re.compile(r'(\d{1,3})(?:[\s._-]+)(?=\S)')
UPLOADS = 'TinySonos'      # Folder in the music folder for what is added in the page
# Folders that storage devices use for themselves
NOT_MUSIC = {'@eadir', '#recycle', '#snapshot', '@recycle', '@recently-snapshot', '$recycle.bin',
             'system volume information', 'lost+found'}
MAX_COVER = 20_000_000     # Bytes. A larger image is not a cover, and would slow down small computers.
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


# Time of change of the content and of the file entry (some tag editors keep the first one), and size
State = Tuple[float, float, int]


class Library(NamedTuple):
    """The music database in the same form as the files of a Plex export"""
    db: Dict
    added: Dict
    albums: Dict
    artists: Dict
    songs: Dict
    songkey: Dict


def read_song(path: str, name: Optional[str] = None) -> Song:
    """Read the tags of a music file; the file name (or another name) is used for what is missing."""
    name = os.path.splitext(name or os.path.basename(path))[0]
    number = TRACK_NUMBER.match(name)
    title, track = (name[number.end():], int(number.group(1))) if number else (name, 0)
    title = unicodedata.normalize('NFC', title)

    def text(value) -> str:
        # Accents can be written in two ways that look the same
        return unicodedata.normalize('NFC', ' '.join(str(value or '').replace('\0', ' ').split()))

    try:
        tag = TinyTag.get(path, image=True)
    except OSError:
        raise
    except Exception as e:
        # Not known to the tag reader (such as .aac) or damaged. Sonos decides whether it plays.
        log.debug(f"No tags in {path}: {e}")
        return Song(title, '', '', '', track, 0, 0, False)
    return Song(text(tag.title) or title, text(tag.artist), text(tag.albumartist), text(tag.album),
                tag.track or track, tag.disc or 0, int(tag.duration or 0), tag.images.any is not None)


def _key(*parts: str) -> str:
    """A number that stays the same for the same album or song, also after a restart."""
    return str(int(hashlib.sha1('\0'.join(parts).encode('utf-8')).hexdigest()[:12], 16))


def _without_disc(folder: str) -> str:
    """The folder of the album, for songs in a folder like "CD 2"."""
    return os.path.dirname(folder) if DISC_FOLDER.match(os.path.basename(folder)) else folder


def _place(path: str, song: Song) -> Tuple[int, int]:
    """Number of the disc and of the track on it, 0 if not known."""
    folder = DISC_FOLDER.match(os.path.basename(os.path.dirname(path)))
    return song.disc or (int(folder.group(1)) if folder else 1), song.track


def _overlap(first: List, second: List) -> bool:
    """True if both have a song for the same place, which one album does not have."""
    places = {_place(path, song) for path, song in first if song.track}
    return any(_place(path, song) in places for path, song in second if song.track)


def group_albums(songs: Dict[str, Song], corrected: Iterable[str] = ()) -> Dict[Tuple, List[Tuple[str, Song]]]:
    """
    Find out which songs belong together. The album artist of corrected songs
    says nothing about others in their folder.

    - Same album and album artist: one album, also in several folders. But if
      two folders both have a track 1, they are different albums with the same
      name, or two copies.
    - No album artist: one album per folder. Its songs can have different
      artists, unless the track numbers show that these are several albums.
    - No album: one album per folder.
    """
    def folder_of(path):
        return unicodedata.normalize('NFC', _without_disc(os.path.dirname(path)))

    # Often only some songs of an album have the album artist
    album_artists = defaultdict(set)
    for path, song in songs.items():
        if song.album and song.albumartist and path not in corrected:
            album_artists[folder_of(path), song.album.casefold()].add(song.albumartist.casefold())

    named, albums = defaultdict(lambda: defaultdict(list)), defaultdict(list)
    for path in sorted(songs):
        song, folder = songs[path], folder_of(path)
        title = song.album.casefold()
        known = album_artists[folder, title]
        artist = song.albumartist.casefold() or (next(iter(known)) if len(known) == 1 else '')
        if title and artist:
            named[title, artist][folder].append((path, song))
        else:
            albums[('folder', title, folder) if title else ('untagged', folder)].append((path, song))

    for album_id, folders in named.items():
        parts = []      # Folders that fit together
        for folder, members in folders.items():
            part = next((part for part in parts if not _overlap(part[1], members)), None)
            if part:
                part[1].extend(members)
            else:
                parts.append((folder, list(members)))
        for number, (folder, members) in enumerate(parts):
            # The first one keeps its key when another one appears
            albums[('artist', *album_id) + ((folder,) if number else ())] = members

    for album_id in [album_id for album_id in albums if album_id[0] == 'folder']:
        artists = defaultdict(list)
        for path, song in albums[album_id]:
            artists[song.artist.casefold()].append((path, song))
        several = list(artists.values())
        # An artist with a single song is the sign of a compilation, where numbers can repeat for each disc
        if all(len(members) > 1 for members in several) and any(
                _overlap(*pair) for pair in itertools.combinations(several, 2)):
            del albums[album_id]
            for artist, members in artists.items():
                albums[(*album_id, artist)] = members
    return albums


def build_library(files: Dict[str, Tuple[State, Song]], images: Dict[str, str],
                  edits: Optional[Dict[str, Dict]] = None) -> Tuple[Library, Dict]:
    """
    Make the music database.

    Args:
        files: State and song by path relative to the music folder
        images: Path of the cover image by folder
        edits: Corrections by path, see Edits.songs()

    Returns:
        The library, and where to find the cover of each album: (image file, song with a cover inside)
    """
    library, covers, added = Library({}, {}, {}, {}, {}, {}), {}, []
    songs = {path: song for path, (state, song) in files.items() if state[2]}      # Not the empty files
    edits = {path: edit for path, edit in (edits or {}).items() if path in songs}
    for path, edit in edits.items():
        songs[path] = songs[path]._replace(**{field: value for field, value in edit.items() if field != 'cover'})
    for album_id, members in group_albums(songs, edits).items():
        def position(member):
            path, song = member
            disc, track = _place(path, song)
            return disc, track or 9999, path.casefold(), path
        members.sort(key=position)
        first_path, first = members[0]
        folder = _without_disc(os.path.dirname(first_path))
        artists = {song.artist.casefold(): song.artist for _, song in members if song.artist}
        above = os.path.dirname(folder)
        parent = '' if above == UPLOADS else unicodedata.normalize('NFC', os.path.basename(above))
        artist = next((song.albumartist for _, song in members if song.albumartist), '') or (
            next(iter(artists.values())) if len(artists) == 1 else
            'Various Artists' if artists else parent or 'Unknown Artist')
        title = first.album or unicodedata.normalize('NFC', os.path.basename(folder)) or 'Other Songs'

        key = _key(*album_id)
        image = next((images[place] for place in (os.path.dirname(first_path), folder) if place in images), None)
        inside = next((path for path, song in members if song.cover), None)
        cover_key, own = key, next((edits[path]['cover'] for path, _ in members if edits.get(path, {}).get('cover')), None)
        if own:
            # Another address for another image, because browsers keep the previous one
            image, cover_key = own, _key('cover', own)
        if image or inside:
            covers[key] = covers[cover_key] = (image, inside)
        tracks = {}
        for number, (path, song) in enumerate(members, 1):
            song_key = _key(path)
            tracks[str(number)] = {'song': song.title, 'artist': song.artist or artist, 'length': song.length,
                                   'key': song_key, 'path': [URL_PREFIX + path]}
            library.songkey[song_key] = [key]
            library.songs.setdefault(song.title, []).append(key)
            library.artists.setdefault(song.artist or artist, []).append(key)
        newest = max(files[path][0][0] for path, _ in members)
        library.db[key] = {'title': title, 'artist': artist, 'added': newest, 'tracks': tracks,
                           'thumbfile': f'/album-art/{cover_key}.png' if key in covers else None}
        if own:
            library.db[key]['owncover'] = True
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
    PAUSE = 2           # Seconds between taking over single files, because each time makes a new library
    SAVE = 10           # Seconds without changes until these are remembered
    CACHE_NAME = 'library.json'
    CACHE_VERSION = 1

    def __init__(self, root: str, find_datapath: Callable[[], Optional[str]],
                 on_library: Callable[[Library], None], on_status: Callable[[Dict], None],
                 edits: Callable[[], Dict[str, Dict]] = dict):
        """
        Args:
            root: The music folder
            find_datapath: Returns the folder to remember in what was read, or None. Called at the start.
            on_library: Called with every new library, from the thread of this class
            on_status: Called when the result of status() changed
            edits: Returns the corrections by path, see Edits.songs()
        """
        self.root = root
        self.find_datapath = find_datapath
        self.cache_file: Optional[str] = None
        self.on_library = on_library
        self.on_status = on_status
        self.edits = edits
        self.files: Dict[str, Tuple[State, Song]] = {}
        self.images: Dict[str, str] = {}
        self.covers: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
        self.published = None
        self.loaded = False     # True as soon as files has what was remembered
        self._images_changed = False
        self.counts = {'songs': 0, 'albums': 0}
        self.scanning, self.done, self.total, self.error = False, 0, 0, ''
        self._wake = threading.Event()
        self._scan_wanted = self._update_wanted = self._unsaved = False
        self._changed: queue.SimpleQueue = queue.SimpleQueue()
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
        self._scan_wanted = True
        self._wake.set()

    def changed(self, paths: Iterable[str] = ()):
        """Take over files that were added, changed or removed, or new corrections, without a look at the whole folder."""
        for path in paths:
            self._changed.put(path)
        self._update_wanted = True
        self._wake.set()

    def status(self) -> Dict:
        """How far the reading is, for the web page."""
        return {'source': 'folder', 'scanning': self.scanning, 'done': self.done, 'total': self.total,
                'error': self.error, **self.counts}

    def cover(self, key: str) -> Optional[Tuple[bytes, str]]:
        """Returns (image, content type) of an album, or None."""
        image, inside = self.covers.get(key, (None, None))
        for path, is_image in ((image, True), (inside, False)):
            if not path:
                continue
            path = os.path.join(self.root, path)
            try:
                if is_image:
                    with open(path, 'rb') as f:
                        data = f.read(MAX_COVER + 1)
                else:
                    found = TinyTag.get(path, tags=True, duration=False, image=True).images.any
                    data = found.data if found else b''
            except Exception as e:
                log.debug(f"No cover in {path}: {e}")
                continue
            kind = next((kind for start, kind in IMAGE_TYPES if data.startswith(start)), None)
            if kind and len(data) <= MAX_COVER:
                return data, kind
        return None

    def _run(self):
        self._load_cache()
        self._scan_wanted = True
        next_scan = 0.0
        while True:
            woken = self._scan_wanted or self._update_wanted
            try:
                if self._scan_wanted or time.monotonic() >= next_scan:
                    self._scan_wanted = False
                    next_scan = time.monotonic() + self.RESCAN
                    self.scan()
                    next_scan = time.monotonic() + self.RESCAN
                if self._update_wanted:
                    self.update()
                    time.sleep(self.PAUSE)
                elif self._unsaved and not woken:
                    self._save_cache()
            except Exception as e:
                log.error(f"Error reading the music folder: {e}", exc_info=True)
            wait = next_scan - time.monotonic()
            self._wake.wait(max(0, min(wait, self.SAVE) if self._unsaved else wait))
            self._wake.clear()      # Before looking at what is wanted, so that nothing is missed

    def update(self):
        """Take over what changed() was told, and hand out the result."""
        self._update_wanted = False     # First, so that a change from now on is not missed
        paths = {}
        while not self._changed.empty():
            paths[self._changed.get()] = True
        files, images = dict(self.files), dict(self.images)
        for path in paths:
            folder, full = os.path.dirname(path), os.path.join(self.root, path)
            try:
                info = os.stat(full)
                if COVER_NAME.match(os.path.basename(path)):
                    images.setdefault(folder, path)
                else:
                    files[path] = ((info.st_mtime, info.st_ctime, info.st_size), read_song(full))
            except FileNotFoundError:
                files.pop(path, None)
                if images.get(folder) == path:
                    del images[folder]
            except OSError as e:
                log.warning(f"Cannot read {path!r}: {e}")
        self.files, self.images = files, images
        if not files:
            self.error = ''     # The last song was deleted here, so it is no surprise that there is none
        self._publish(files)
        self._unsaved = self._unsaved or bool(paths)
        self._report()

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
                     if path in known and known[path][0] == state}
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

    def _find(self) -> Optional[Dict[str, State]]:
        """
        Find the music files.

        Returns:
            State by path, or None if the folder is not available
        """
        found, images, failed, visited = {}, {}, [], set()
        for folder, folders, names in os.walk(self.root, followlinks=True,
                                              onerror=lambda e: failed.append((os.path.relpath(e.filename, self.root), e))):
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
                        if stat.S_ISREG(info.st_mode):
                            found[path] = (info.st_mtime, info.st_ctime, info.st_size)
                    except UnicodeEncodeError:
                        log.warning(f"Skipping a file whose name is not valid: {path!r}")
                    except FileNotFoundError:
                        pass    # Just deleted, or a link to nothing
                    except OSError as e:
                        failed.append((path, e))

        whole = next((e for place, e in failed if place == '.'), None)
        if whole or (self.files and not found and not failed):
            # An unmounted share is missing or empty. Keep the library until it is back.
            self.error = 'The music folder is not available' if whole else 'There is no music in the music folder'
            log.warning(f"{self.error}: {whole or self.root}")
            return None
        for place, e in failed:
            log.warning(f"Music folder: cannot read {place!r}, keeping what is known about it: {e}")
            for path, (state, _) in self.files.items():
                if path == place or path.startswith(place + os.sep):
                    found.setdefault(path, state)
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
                # Keep what is known, and try again next time
                log.warning(f"Cannot read {path!r}: {e}")
                return path, None

        published = reported = time.monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            for path, song in pool.map(read, paths):
                self.done += 1
                if song:
                    files[path] = (found[path], song)
                elif path in self.files:
                    files[path] = self.files[path]
                now = time.monotonic()
                if now - reported > 1:
                    reported = now
                    self._report()
                if not self.files and now - published > self.PUBLISH:
                    self._publish(files)
                    published = time.monotonic()

    def _publish(self, files: Dict):
        """Hand out the library, if it changed."""
        library, covers = build_library(files, self.images, self.edits())
        # The key of an album changes with its name. Songs in the queue still have the previous one.
        self.covers = {**self.covers, **covers}
        self.counts = {'songs': len(library.songkey), 'albums': len(library.db)}
        if library != self.published:
            self.published = library
            self.on_library(library)

    def _report(self):
        self.on_status(self.status())

    def _load_cache(self):
        try:
            self._read_cache()
        finally:
            self.loaded = True

    def _read_cache(self):
        datapath = self.find_datapath()
        if not datapath:
            return
        self.cache_file = os.path.join(datapath, self.CACHE_NAME)
        try:
            with open(self.cache_file, encoding='utf-8') as f:
                data = json.load(f)
            if data['version'] == self.CACHE_VERSION and data['root'] == self.root:
                self.files = {path: (tuple(state), Song(*song)) for path, (state, song) in data['files'].items()}
                self.images = data['images']
                self.loaded = True
                self._publish(self.files)   # There is music right away, changes follow
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning(f"Reading the music folder anew, {self.cache_file} is not valid: {e}")
            self.files, self.images = {}, {}

    def _save_cache(self):
        self._unsaved = False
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
