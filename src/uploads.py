"""
Music that is added in the page.

It goes into a folder of its own inside of the music folder. Nothing outside
of that folder is ever written, moved or deleted.
"""

import errno
import filecmp
import logging
import os
import re
import secrets
import shutil
import threading
import time
from typing import BinaryIO, Callable, Dict, List, Optional

from src.changes import ChangeError, file_name
from src.edits import cover_type
from src.library import DISC_FOLDER, MAX_COVER, MUSIC, NOT_MUSIC, UPLOADS, MusicFolder, Song, read_song

log = logging.getLogger(__name__)

MAX_SONG = 2_000_000_000        # Bytes, enough for a long concert in one file
RESERVE = 500_000_000           # Bytes that stay free on the disk
OTHER = 'Other Songs'           # Folder of single songs without an album


class Uploads:
    """
    Receives, deletes and restores songs. Deleted ones are kept for a while.

    Several devices can upload at the same time: each file is received under a
    temporary name, which the library does not see, and then moved to its place.
    """

    TRASH = '.deleted'
    PART = '.upload-'
    KEEP = 30 * 86400       # Seconds until deleted songs are gone for good
    PART_AGE = 86400        # Seconds until an unfinished upload is left over from a crash

    def __init__(self, library: MusicFolder, check: Callable[[], None]):
        """
        Args:
            library: The music folder
            check: Raises ChangeError if nothing can be written to it now
        """
        self._library = library
        self._check = check
        self._base = os.path.join(library.root, UPLOADS)
        self._lock = threading.Lock()
        self._placed: Dict[str, Song] = {}      # Added here, perhaps not in the library yet

    def problem(self) -> str:
        """Why no music can be added, or an empty text"""
        try:
            self._check()
            return ''
        except ChangeError as e:
            return str(e)

    def check(self, size: int) -> Dict:
        """Tell before an upload whether it can work"""
        self._check()
        self._need_space(size if type(size) is int and size > 0 else 0)
        self._tidy()
        return {}

    def add(self, stream: BinaryIO, length: int, name: str, folder: str, again: bool) -> Dict:
        """
        Receive a song.

        Args:
            name: Name of the file
            folder: Folder it was in, below the one that was chosen, or ''
            again: Also add it if it seems to be there already

        Returns:
            result: 'added', 'same' (the same file is there) or 'similar' (another file of the same song)
            path: Where it is now, if it was added
        """
        self._check()
        stem, extension = os.path.splitext(name)
        if extension.lower() not in MUSIC:
            raise ChangeError('This is not a music file')
        if not 0 < length <= MAX_SONG:
            raise ChangeError('This file is too large' if length else 'This file is empty')
        self._need_space(length)
        part = os.path.join(self._base, self.PART + secrets.token_hex(8) + extension)
        try:
            os.makedirs(self._base, exist_ok=True)
            self._receive(stream, length, part)
            song = read_song(part, name)
            with self._lock:
                found = self._find(part, length, song, again)
                if found:
                    return {'result': found}
                path = self._place(part, self._folder_for(folder, song), file_name(stem) or 'Song', extension)
                self._placed[path] = song
        except OSError as e:
            self._failed(e)
        finally:
            self._remove(part)
        log.info(f"Added {path!r}")
        self._library.changed([path])
        return {'result': 'added', 'path': path}

    def add_cover(self, stream: BinaryIO, length: int, beside: str) -> Dict:
        """Receive the cover image that was in the same folder as a song that was just added"""
        self._check()
        if beside not in self._placed:
            raise ChangeError('This song was not added here')
        if length > MAX_COVER:
            raise ChangeError('This image is too large')
        data = stream.read(length)
        if len(data) != length:
            raise ChangeError('The upload was interrupted')
        folder = os.path.dirname(beside)
        path = os.path.join(folder, 'cover' + cover_type(data))
        if folder in self._library.images:
            return {'result': 'same'}
        self._need_space(length)
        try:
            with open(os.path.join(self._library.root, path), 'xb') as f:
                f.write(data)
        except FileExistsError:
            return {'result': 'same'}
        except OSError as e:
            self._remove(os.path.join(self._library.root, path))
            self._failed(e)
        self._library.changed([path])
        return {'result': 'added'}

    def delete(self, paths: List[str]) -> Dict:
        """Delete songs that were added here. The answer names the deletion for undo()."""
        self._check()
        if not paths or not all(path.startswith(UPLOADS + os.sep) for path in paths):
            raise ChangeError('Only music that was added in the page can be deleted here')
        moved = []
        with self._lock:
            number = int(time.time() * 1000)
            while os.path.lexists(self._trash(number)):
                number += 1
            try:
                for path in paths:
                    self._to_trash(path, number, moved)
                for folder in {os.path.dirname(path) for path in paths}:
                    self._leave(folder, number, moved)
            except OSError as e:
                for path in moved:
                    self._restore(path, number)
                self._remove_empty(self._trash(number))
                self._failed(e)
        log.info(f"Deleted {len(paths)} songs, kept in {self._trash(number)} for {self.KEEP // 86400} days")
        self._library.changed(set(paths) | set(moved))
        self._tidy()
        return {'undo': str(number)}

    def undo(self, number: str) -> Dict:
        """Bring back what was deleted"""
        self._check()
        if not isinstance(number, str) or not re.fullmatch('[0-9]{1,20}', number):
            raise ChangeError('This can no longer be undone')
        with self._lock:
            trash = self._trash(int(number))
            paths = [os.path.relpath(os.path.join(folder, name), trash)
                     for folder, _, names in os.walk(trash) for name in names]
            if not paths:
                raise ChangeError('This can no longer be undone')
            restored = [path for path in paths if self._restore(path, int(number))]
            self._remove_empty(trash)
        self._library.changed(restored)
        if len(restored) < len(paths):
            raise ChangeError('Some of the music could not be restored')
        return {}

    # Receiving

    def _need_space(self, size: int):
        try:
            free = shutil.disk_usage(self._library.root).free
        except OSError as e:
            self._failed(e)
        if free - size < RESERVE:
            raise ChangeError('There is not enough space on the disk')

    @staticmethod
    def _receive(stream: BinaryIO, length: int, path: str):
        with open(path, 'xb') as f:
            while length:
                try:
                    data = stream.read(min(length, 1 << 18))
                except OSError:     # Also if nothing arrives for a while
                    data = b''
                if not data:
                    raise ChangeError('The upload was interrupted')
                f.write(data)
                length -= len(data)
            f.flush()
            os.fsync(f.fileno())

    def _find(self, part: str, size: int, song: Song, again: bool) -> Optional[str]:
        """Look for the same music in the library and among what was just added"""
        root, similar = self._library.root, False
        known = self._library.files
        placed = {path: ((0, 0, size), other) for path, other in self._placed.items() if path not in known}
        for path, (state, other) in [*known.items(), *placed.items()]:
            full = os.path.join(root, path)
            try:
                if state[2] == size and filecmp.cmp(part, full, shallow=False):
                    return 'same'
            except OSError:
                continue        # Not there any more
            similar = similar or self._alike(song, other) and os.path.exists(full)
        return 'similar' if similar and not again else None

    @staticmethod
    def _alike(one: Song, other: Song) -> bool:
        """The same song in another file, for example with another quality"""
        return bool(one.track == other.track and one.disc == other.disc and abs(one.length - other.length) <= 2
                    and one.title and one.artist and one.album
                    and all(getattr(one, field).casefold() == getattr(other, field).casefold()
                            for field in ('title', 'artist', 'album')))

    @staticmethod
    def _folder_for(folder: str, song: Song) -> str:
        """
        Folder for a song, relative to the music folder. Songs that came in one
        folder stay together, because that can be all that is known about an album.
        """
        parts = [file_name(part)[:80].strip() for part in folder.split('/')]
        parts = [part + '-' if part.casefold() in NOT_MUSIC else part for part in parts if part][-4:]
        album = file_name(song.album)[:80].strip()
        if not parts:
            # Without an album artist, the artists of one album can differ
            artist = file_name(song.albumartist)[:80].strip()
            parts = [artist, album] if artist and album else [album or OTHER]
        elif DISC_FOLDER.match(parts[0]):
            parts.insert(0, album or OTHER)     # Its album is the folder above
        return os.path.join(UPLOADS, *parts)

    def _place(self, part: str, folder: str, stem: str, extension: str) -> str:
        """Move a received file to its place, without replacing another one; returns its path"""
        os.makedirs(os.path.join(self._library.root, folder), exist_ok=True)
        while len(stem.encode()) > 180:
            stem = stem[:-1]
        number = 1
        while True:
            path = os.path.join(folder, (f'{stem} ({number})' if number > 1 else stem) + extension)
            if self._move(part, os.path.join(self._library.root, path)):
                return path
            number += 1

    # Deleting

    def _trash(self, number: int) -> str:
        return os.path.join(self._base, self.TRASH, str(number))

    def _to_trash(self, path: str, number: int, moved: List[str]):
        target = os.path.join(self._trash(number), path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            os.rename(os.path.join(self._library.root, path), target)
            moved.append(path)
        except FileNotFoundError:
            pass        # Gone already

    def _leave(self, folder: str, number: int, moved: List[str]):
        """If only the cover is left in a folder, it goes as well"""
        full = os.path.join(self._library.root, folder)
        left = os.listdir(full) if os.path.isdir(full) else []
        cover = self._library.images.get(folder)
        if left and all(os.path.join(folder, name) == cover for name in left):
            self._to_trash(cover, number, moved)
            left = []
        while not left and folder.startswith(UPLOADS + os.sep):
            try:
                os.rmdir(os.path.join(self._library.root, folder))
            except OSError:
                return      # Another one uses it, or it is gone
            folder = os.path.dirname(folder)

    def _restore(self, path: str, number: int) -> bool:
        target = os.path.join(self._library.root, path)
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            return self._move(os.path.join(self._trash(number), path), target)
        except OSError as e:
            log.error(f"Not restored: {e}")
            return False

    @staticmethod
    def _move(source: str, target: str) -> bool:
        """Move a file, unless there is another one"""
        try:
            open(target, 'x').close()       # Fails if there is one
        except FileExistsError:
            return False
        try:
            os.replace(source, target)
        except OSError:
            os.remove(target)       # The empty file
            raise
        return True

    @staticmethod
    def _remove_empty(folder: str):
        for place, _, _ in os.walk(folder, topdown=False):
            try:
                os.rmdir(place)
            except OSError:
                pass

    def _tidy(self):
        """Remove what was deleted long ago, and uploads that were never finished"""
        now = time.time()
        try:
            for name in os.listdir(self._base):
                path = os.path.join(self._base, name)
                if name.startswith(self.PART) and now - os.path.getmtime(path) > self.PART_AGE:
                    self._remove(path)
            trash = os.path.join(self._base, self.TRASH)
            for name in os.listdir(trash):
                if name.isdigit() and now - int(name) / 1000 > self.KEEP:
                    shutil.rmtree(os.path.join(trash, name), ignore_errors=True)
        except OSError as e:
            log.debug(f"Nothing to tidy: {e}")

    @staticmethod
    def _remove(path: str):
        try:
            os.remove(path)
        except OSError:
            pass

    @staticmethod
    def _failed(error: OSError):
        log.error(f"Music folder not changed: {error}")
        full = error.errno in (errno.ENOSPC, errno.EDQUOT)
        raise ChangeError('There is not enough space on the disk' if full else 'TinySonos could not write to the music folder')
