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
import unicodedata
from typing import BinaryIO, Callable, Dict, List, Optional

from src.changes import ChangeError, FileError, file_name
from src.edits import cover_type
from src.library import COVER_NAME, DISC_FOLDER, MAX_COVER, MUSIC, NOT_MUSIC, UPLOADS, MusicFolder, Song, read_song

log = logging.getLogger(__name__)

MAX_SONG = 2_000_000_000        # Bytes, enough for a long concert in one file
RESERVE = 500_000_000           # Bytes that stay free on the disk, unless set otherwise
OTHER = 'Other Songs'           # Folder of single songs without an album


class Uploads:
    """
    Receives, deletes and restores songs. Deleted ones are kept for a while.

    Several devices can upload at the same time: each file is received under a
    temporary name, which the library does not see, and then moved to its place.
    """

    TRASH = '.deleted'
    MARK, MARK_COPY = '.tinysonos', 'music-folder.id'
    PART = '.upload-'
    KEEP = 30 * 86400       # Seconds until deleted songs are gone for good
    PART_AGE = 86400        # Seconds until an unfinished upload is left over from a crash
    CLOCK_IS_SET = 1.76e9   # Small computers start in the past. Times before this one (2025) say nothing.

    def __init__(self, library: MusicFolder, check: Callable[[], None], taken: Callable[[str], bool] = lambda path: False,
                 reserve: int = RESERVE):
        """
        Args:
            library: The music folder
            check: Raises ChangeError if nothing can be written to it now
            taken: True if no other song may be at this path, because a deleted one can come back
            reserve: Bytes that stay free on the disk
        """
        self._library = library
        self._may_write = check
        self._taken = taken
        self._reserve = reserve
        self._base = os.path.join(library.root, UPLOADS)
        self._lock = threading.Lock()
        self._placed: Dict[str, Song] = {}      # Added here and not in the library yet. Replaced, never changed.
        self._mark: Optional[str] = None        # What is in the file MARK of our drive

    def problem(self) -> str:
        """Why no music can be added, or an empty text"""
        try:
            self._check()
            return ''
        except ChangeError as e:
            return str(e)

    def _check(self):
        """
        Raises ChangeError if nothing can be written now. Without its drive, the
        music folder can be an empty folder: music would go to the wrong place, and
        the library would take it for everything that there is.
        """
        self._may_write()
        if not self._library.loaded:
            raise ChangeError('TinySonos is still starting. Try again in a moment.')
        mark = self._read(self._mark_files()[0])
        if mark and mark == self._known_mark():
            return
        known = [*self._library.files, *self._placed]
        if known and not any(os.path.exists(os.path.join(self._library.root, path)) for path in known):
            raise ChangeError('The music folder is not available.')

    def _mark_files(self) -> List[str]:
        """The same random text is on the drive and in our data, so that the drive is known also without music"""
        data = self._library.cache_file     # None if nothing is kept
        return [os.path.join(self._base, self.MARK)] + ([os.path.join(os.path.dirname(data), self.MARK_COPY)] if data else [])

    def _known_mark(self) -> Optional[str]:
        return self._mark or next(map(self._read, self._mark_files()[1:]), None)

    def _sign(self):
        """Mark the drive. Only called after _check()."""
        there = self._read(self._mark_files()[0])
        if there and there == self._known_mark():
            return
        mark = there or secrets.token_hex(16)
        try:
            for path in self._mark_files():
                with open(path, 'w', encoding='utf-8') as f:
                    f.write(mark)
            self._mark = mark
        except OSError as e:
            log.warning(f"The music folder has no mark: {e}")      # It is known by its music then

    @staticmethod
    def _read(path: str) -> Optional[str]:
        try:
            with open(path, encoding='utf-8') as f:
                return f.read(100) or None
        except (OSError, ValueError):
            return None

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
            raise FileError('This is not a music file')
        if not 0 < length <= MAX_SONG:
            raise FileError('This file is too large' if length else 'This file is empty')
        self._need_space(length)
        part = os.path.join(self._base, self.PART + secrets.token_hex(8) + extension)
        try:
            os.makedirs(self._base, exist_ok=True)
            with self._lock:
                self._sign()
            self._receive(stream, length, part)
            song = read_song(part, name)
            with self._lock:
                self._placed = {path: other for path, other in self._placed.items() if path not in self._library.files}
                found = self._find(part, length, song, again)
                if found:
                    return {'result': found}
                path = self._place(part, self._folder_for(folder, song), file_name(stem) or 'Song', extension)
                self._placed = {**self._placed, path: song}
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
        if not beside.startswith(UPLOADS + os.sep) or not (beside in self._placed or beside in self._library.files):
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
        """
        Delete songs that were added here.

        Returns:
            undo: Names the deletion for undo()
            partly: True if only a part could be deleted
        """
        self._check()
        if not paths or not all(path.startswith(UPLOADS + os.sep) for path in paths):
            raise ChangeError('Only music that was added in the page can be deleted here')
        moved, partly = [], False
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
                moved = [path for path in moved if not self._restore(path, number)]
                self._remove_empty(self._trash(number))
                if not moved:
                    self._failed(e)
                partly = True       # Then undo is the way back
                log.error(f"Not everything was deleted: {e}")
            self._placed = {path: song for path, song in self._placed.items() if path not in moved}
        self._library.changed(set(paths) | set(moved))
        if not moved:
            raise ChangeError('This music is no longer there')
        log.info(f"Deleted {len(moved)} files, kept in {self._trash(number)} for {self.KEEP // 86400} days")
        self._tidy()
        return {'undo': str(number), 'partly': partly}

    def undo(self, number: str) -> Dict:
        """Bring back what was deleted"""
        self._check()
        if not isinstance(number, str) or not re.fullmatch('[0-9]{1,20}', number):
            raise ChangeError('This can no longer be undone')
        with self._lock:
            trash = self._trash(int(number))
            # Sorted, so that the library takes the same cover as before if there are several
            paths = sorted(os.path.relpath(os.path.join(folder, name), trash)
                           for folder, _, names in os.walk(trash) for name in names)
            if not paths:
                raise ChangeError('This can no longer be undone')
            restored = [path for path in paths if self._restore(path, int(number))]
            self._remove_empty(trash)
        self._library.changed(restored)
        # Another cover in the same place is no loss
        if any(not COVER_NAME.match(os.path.basename(path)) for path in set(paths) - set(restored)):
            raise ChangeError('Some of the music could not be restored')
        return {}

    # Receiving

    def _need_space(self, size: int):
        try:
            free = shutil.disk_usage(self._library.root).free
        except OSError as e:
            self._failed(e)
        if free - size < self._reserve:
            raise ChangeError('There is not enough space on the disk' + (
                f': {self._reserve // 1_000_000} MB must stay free' if self._reserve else ''))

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
        placed = {path: ((0, 0, size), other) for path, other in self._placed.items()}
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
            if not self._taken(path) and self._move(part, os.path.join(self._library.root, path)):
                return self._on_disk(path)
            number += 1

    def _on_disk(self, path: str) -> str:
        """The path as the drive has it, which can differ in upper case and accents. The library will find that one."""
        found = ''
        for part in path.split(os.sep):
            names = os.listdir(os.path.join(self._library.root, found))
            if part not in names:
                same = unicodedata.normalize('NFC', part).casefold()
                part = next((name for name in names if unicodedata.normalize('NFC', name).casefold() == same), part)
            found = os.path.join(found, part)
        return found

    # Deleting

    def _trash(self, number: int) -> str:
        return os.path.join(self._base, self.TRASH, str(number))

    def _to_trash(self, path: str, number: int, moved: List[str]):
        source, target = os.path.join(self._library.root, path), os.path.join(self._trash(number), path)
        if not os.path.lexists(source):
            return      # Gone already
        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            os.rename(source, target)
        except OSError:
            # A network drive can report an error for something that it did
            if os.path.lexists(source) or not os.path.exists(target):
                raise
        moved.append(path)

    def _leave(self, folder: str, number: int, moved: List[str]):
        """If only covers are left in a folder, they go as well"""
        full = os.path.join(self._library.root, folder)
        left = os.listdir(full) if os.path.isdir(full) else []
        if all(COVER_NAME.match(name) and os.path.isfile(os.path.join(full, name)) for name in left):
            for name in left:
                self._to_trash(os.path.join(folder, name), number, moved)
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
        """Move a file, unless there is another one. An empty one is left over from a crash."""
        try:
            open(target, 'x').close()       # Fails if there is one
        except FileExistsError:
            if not os.path.isfile(target) or os.path.getsize(target):
                return False
        try:
            os.replace(source, target)
        except OSError:
            # A network drive can report an error for something that it did. Then this is the only copy.
            if os.path.getsize(target):
                return True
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
        try:
            for name in os.listdir(self._base):
                path = os.path.join(self._base, name)
                if name.startswith(self.PART) and self._older(os.path.getmtime(path), self.PART_AGE):
                    self._remove(path)
            trash = os.path.join(self._base, self.TRASH)
            for name in os.listdir(trash):
                if name.isdigit() and self._older(int(name) / 1000, self.KEEP):
                    shutil.rmtree(os.path.join(trash, name), ignore_errors=True)
        except OSError as e:
            log.debug(f"Nothing to tidy: {e}")

    def _older(self, when: float, age: float) -> bool:
        return when > self.CLOCK_IS_SET and time.time() - when > age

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
