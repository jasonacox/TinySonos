"""
Corrections of names and covers that were made in the page.

They are kept apart from the music, whose files are never changed for this.
"""

import hashlib
import json
import logging
import os
import re
import threading
from typing import Callable, Dict, Iterable, Optional, Set, Union

from src.changes import ChangeError
from src.library import IMAGE_TYPES, MAX_COVER

log = logging.getLogger(__name__)

FIELDS = ('title', 'artist', 'album', 'albumartist', 'cover')
COVERS = {'image/jpeg': '.jpg', 'image/png': '.png'}


def cover_type(data: bytes) -> str:
    """File name extension of a cover. Raises ChangeError if it is not a JPEG or PNG image."""
    kind = next((kind for start, kind in IMAGE_TYPES if data.startswith(start)), None)
    if kind not in COVERS or len(data) > MAX_COVER:
        raise ChangeError('The cover must be a JPEG or PNG image of up to 20 MB')
    return COVERS[kind]


class Edits:
    """Keeps the corrections by the path of the song, in a file and a folder for the covers."""

    FILE_NAME, COVER_FOLDER = 'edits.json', 'covers'

    def __init__(self, folder: Callable[[], str], on_change: Callable[[], None]):
        """
        Args:
            folder: Returns the folder to write to. Raises ChangeError if there is none.
            on_change: Called after every change
        """
        self._folder = folder
        self._on_change = on_change
        self._lock = threading.Lock()
        self._songs: Optional[Dict[str, Dict]] = None       # None until loaded. Replaced, never changed.
        self._folded: Set[str] = set()      # Their paths without upper case

    def problem(self) -> str:
        """Why nothing can be corrected, or an empty text"""
        try:
            with self._lock:
                self._load()
            return ''
        except ChangeError as e:
            return str(e)

    def songs(self) -> Dict[str, Dict]:
        """The corrected fields by path. The cover is the path of an image."""
        try:
            with self._lock:
                songs, covers = self._load(), os.path.join(self._folder(), self.COVER_FOLDER)
        except ChangeError:
            return {}
        return {path: {**edit, 'cover': os.path.join(covers, edit['cover'])} if edit.get('cover') else edit
                for path, edit in songs.items()}

    def change(self, changes: Union[Dict[str, Dict], Callable[[Dict[str, Dict]], Dict[str, Dict]]]):
        """
        Correct songs: fields by path. An empty text brings back what the file says.
        Can be a function that gets the corrections until now and returns the changes.
        """
        with self._lock:
            self._change(changes(self._load()) if callable(changes) else changes)
        self._on_change()

    def has(self, path: str) -> bool:
        """True if there are corrections for this path, also in another spelling: many drives take it for the same"""
        try:
            with self._lock:
                self._load()
                return path.casefold() in self._folded
        except ChangeError:
            return False

    def set_cover(self, paths: Iterable[str], data: bytes):
        """Use this image as the cover of these songs"""
        name = hashlib.sha256(data).hexdigest()[:24] + cover_type(data)
        with self._lock:
            self._load()
            folder = os.path.join(self._folder(), self.COVER_FOLDER)
            try:
                os.makedirs(folder, exist_ok=True)
                self._write(os.path.join(folder, name), data)
            except OSError as e:
                self._failed(e)
            self._change({path: {'cover': name} for path in paths})
        self._on_change()

    # Everything below is called with the lock

    def _load(self) -> Dict[str, Dict]:
        folder = self._folder()
        if self._songs is None:
            try:
                with open(os.path.join(folder, self.FILE_NAME), encoding='utf-8') as f:
                    songs = json.load(f)['songs']
                self._keep({path: {field: edit[field] for field in FIELDS if isinstance(edit.get(field), str)}
                            for path, edit in songs.items()})
                self._remove_unused(os.path.join(folder, self.COVER_FOLDER))
            except FileNotFoundError:
                self._keep({})
            except Exception as e:
                # Writing now would lose what is in there
                log.error(f"Corrections not read: {type(e).__name__} {e}")
                raise ChangeError(f'The corrections in {self.FILE_NAME} can not be read')
        return self._songs

    def _keep(self, songs: Dict[str, Dict]):
        self._songs, self._folded = songs, set(map(str.casefold, songs))

    def _change(self, changes: Dict[str, Dict]):
        songs = dict(self._load())
        for path, fields in changes.items():
            edit = {field: value for field, value in {**songs.get(path, {}), **fields}.items() if value}
            songs[path] = edit
            if not edit:
                del songs[path]
        folder = self._folder()
        content = json.dumps({'version': 1, 'songs': songs}, ensure_ascii=False, indent=1).encode('utf-8')
        try:
            self._write(os.path.join(folder, self.FILE_NAME), content)
        except OSError as e:
            self._failed(e)
        self._keep(songs)

    def _remove_unused(self, folder: str):
        """Only at the start, because songs in the queue can still have a previous cover"""
        used = {edit.get('cover') for edit in self._songs.values()}
        try:
            for name in os.listdir(folder):
                # Only what set_cover() wrote: others can use this folder as well
                if name not in used and re.fullmatch(r'[0-9a-f]{24}\.(jpg|png)(\.new)?', name):
                    os.remove(os.path.join(folder, name))
        except OSError as e:
            log.debug(f"Unused covers stay: {e}")

    @staticmethod
    def _write(path: str, content: bytes):
        """Write a complete file or none"""
        with open(path + '.new', 'wb') as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + '.new', path)

    @staticmethod
    def _failed(error: OSError):
        log.error(f"Correction not saved: {error}")
        raise ChangeError('The change could not be saved')
