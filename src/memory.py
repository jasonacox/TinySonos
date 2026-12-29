"""
Remembers the queue, so that it is still there after a restart or an update.

A container can be removed without a warning, so nothing waits for the end:
changes are written as they happen, in an own thread, because a slow disk must
not hold up the music. There are two files. The queue is only written when it
changes. What is needed to go on is small, and written every few seconds as well.
"""

import functools
import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from src.changes import write_file

log = logging.getLogger(__name__)

VERSION = 1
STATES = ('PLAYING', 'PAUSED', 'STOPPED')


Clock = Tuple[str, float]


@functools.lru_cache(maxsize=None)
def _boot_id() -> str:
    """Another text after every start of the computer, or an empty one if that is not known"""
    try:
        if sys.platform == 'darwin':
            return subprocess.run(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], capture_output=True,
                                  text=True, timeout=5, check=True).stdout.strip()
        with open('/proc/sys/kernel/random/boot_id', encoding='ascii') as f:
            return f.read().strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def boot_clock() -> Clock:
    """
    Returns (id of this start of the computer, seconds). The time of day alone
    is no help after a power cut: small computers do not know it when they start.
    """
    if hasattr(time, 'CLOCK_BOOTTIME'):
        return _boot_id(), time.clock_gettime(time.CLOCK_BOOTTIME)      # Nobody sets this one
    return _boot_id(), time.time()


@dataclass
class Remembered:
    """What the controller goes on with"""
    playing: Dict = field(default_factory=dict)
    queue: List[Dict] = field(default_factory=list)
    state: str = 'STOPPED'
    repeat: bool = False
    shuffle: bool = False
    position: str = ''      # In the current song, H:MM:SS
    zone: List[str] = field(default_factory=list)       # uids of its speakers, the leading one first
    clock: Clock = ('', 0.0)    # When music was playing last, see time_left()


class QueueMemory:
    """Keeps what the controller notes in the files. note() is for the controller thread."""

    QUEUE_FILE, PLAYBACK_FILE = 'queue.json', 'playback.json'
    INTERVAL = 10.0     # Seconds between saves of the position
    RECENT = 600.0      # Seconds until music does not go on by itself any more

    def __init__(self, folder: Callable[[], Optional[str]], media: Callable[[], str],
                 clock: Callable[[], Clock] = boot_clock):
        """
        Args:
            folder: Returns the folder to write to, or None
            media: Returns the address of the media server, which songs in the queue start with
            clock: See boot_clock()
        """
        self._folder = folder
        self._media = media
        self._clock = clock
        self._changed = threading.Condition()
        self._stopping = False
        self._thread: Optional[threading.Thread] = None
        # Set by the controller thread, with the lock
        self._songs: Optional[Tuple[Dict, List[Dict]]] = None      # (playing, queue)
        self._playback: Optional[Tuple] = None      # (state, repeat, shuffle, speaker, uids of the zone, clock, epoch)
        self._position = ''
        # Only for the thread that writes
        self._written: Dict[str, object] = {}
        self._leader: Tuple[object, Optional[str]] = (None, None)      # (speaker, its uid)
        self._failed = False

    # ========================================================================
    # READING
    # ========================================================================

    def load(self) -> Remembered:
        """What an earlier run has written. Damaged files count as missing."""
        found = Remembered()
        songs, playback = self._read(self.QUEUE_FILE), self._read(self.PLAYBACK_FILE)
        known: Dict[int, Dict] = {}
        base = songs.get('media')

        def song(entry) -> Optional[Dict]:
            if not isinstance(entry, dict) or not isinstance(entry.get('path'), str) or type(entry.get('qid')) is not int:
                return None
            for name in ('path', 'album_art'):      # This computer can have another address now
                address = entry.get(name)
                if base and isinstance(address, str) and address.startswith(f'{base}/'):
                    entry[name] = self._media() + address[len(base):]
            # With repeat, the current song is in the queue as well, and has to be the same object
            return known.setdefault(entry['qid'], entry)

        entries = songs.get('queue')
        found.playing = song(songs.get('playing')) or {}
        found.queue = [s for s in map(song, entries if isinstance(entries, list) else []) if s]

        found.repeat, found.shuffle = playback.get('repeat') is True, playback.get('shuffle') is True
        zone = playback.get('zone')
        found.zone = [uid for uid in zone if isinstance(uid, str)] if isinstance(zone, list) else []
        if found.playing or found.queue:
            found.state = 'PAUSED' if found.playing else 'STOPPED'
            if playback.get('state') in STATES:
                found.state = playback['state']
        if found.playing and playback.get('qid') == found.playing['qid'] and isinstance(playback.get('position'), str):
            found.position = playback['position']
        if isinstance(playback.get('boot'), str) and type(playback.get('at')) in (int, float):
            found.clock = (playback['boot'], playback['at'])
        return found

    def time_left(self, clock: Clock) -> float:
        """Seconds until music that played at this time does not go on by itself any more, or 0"""
        boot, now = self._clock()
        away = now - clock[1]
        # Never after the computer was started again, or if that is not known
        return self.RECENT - away if boot and boot == clock[0] and 0 <= away <= self.RECENT else 0

    def _read(self, name: str) -> Dict:
        folder = self._folder()
        if folder is None:
            return {}
        try:
            with open(os.path.join(folder, name), encoding='utf-8') as f:
                content = json.load(f)
            if not isinstance(content, dict) or content.get('version') != VERSION:
                raise ValueError('not written by this version')
            return content
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as e:
            log.warning(f"The queue of the last run can not be used, keeping it as {name}.bad: {type(e).__name__} {e}")
            try:
                os.replace(os.path.join(folder, name), os.path.join(folder, name + '.bad'))
            except OSError as problem:
                log.warning(f"{name} could not be kept: {problem}")
        return {}

    # ========================================================================
    # WRITING
    # ========================================================================

    def start(self):
        """Begin to write what is noted"""
        self._thread = threading.Thread(target=self._run, name="QueueMemory", daemon=True)
        self._thread.start()

    def stop(self):
        """Write what is left"""
        with self._changed:
            self._stopping = True
            self._changed.notify()
        if self._thread:
            self._thread.join(timeout=5)

    def note(self, playing: Dict, queue: List[Dict], state: str, repeat: bool, shuffle: bool,
             position: str, speaker, zone: Tuple[str, ...], clock: Optional[Clock] = None, epoch: int = 0):
        """
        Called all the time with what is true now, so it has to be quick. Songs
        in the queue are never changed, only replaced, which makes comparing cheap.

        Args:
            speaker: Leads the zone. None if zone names all speakers.
            clock: When music was playing last, if that is not now
            epoch: Another number after every playback command, so that a jump in the song is saved at once
        """
        songs, playback = self._songs, (state, repeat, shuffle, speaker, zone, clock, epoch)
        same_songs = songs is not None and songs[0] is playing and songs[1] == queue
        if same_songs and playback == self._playback:
            self._position = position       # Written with the next save
            return
        with self._changed:
            if not same_songs:
                self._songs = (playing, list(queue))
            self._playback, self._position = playback, position
            self._changed.notify()

    def _run(self):
        seen = None
        while True:
            with self._changed:
                if not self._stopping and seen == (id(self._songs), self._playback):
                    self._changed.wait(self.INTERVAL)
                stopping, songs, playback, position = self._stopping, self._songs, self._playback, self._position
                seen = (id(songs), playback)
            if songs is not None:
                self._save(songs, playback, position)
            if stopping:
                return

    def _save(self, songs: Tuple[Dict, List[Dict]], playback: Tuple, position: str):
        """Write what is different from the files"""
        playing, queue = songs
        state, repeat, shuffle, speaker, zone, clock, _ = playback
        try:
            folder = self._folder()
            if folder is None:
                return      # The log says so already
            # The queue first: a position is only used for the song it belongs to
            if self._written.get(self.QUEUE_FILE) is not songs:
                self._write(folder, self.QUEUE_FILE, {'media': self._media(), 'playing': playing, 'queue': queue})
                self._written[self.QUEUE_FILE] = songs
            leader = self._uid(speaker)
            content = {'state': state, 'repeat': repeat, 'shuffle': shuffle, 'qid': playing.get('qid'),
                       'position': position, 'zone': ([leader] if leader else []) + [uid for uid in zone if uid != leader]}
            if state == 'PLAYING':
                content['boot'], content['at'] = clock or self._clock()
            if self._written.get(self.PLAYBACK_FILE) != content:
                self._write(folder, self.PLAYBACK_FILE, content)
                self._written[self.PLAYBACK_FILE] = content
            self._failed = False
        except Exception as e:      # A full disk must not end this thread
            if not self._failed:
                hint = " Another user may have written it: check --user." if isinstance(e, PermissionError) else ""
                log.error(f"The queue could not be saved, trying again: {type(e).__name__} {e}.{hint}")
            self._failed = True

    @staticmethod
    def _write(folder: str, name: str, content: Dict):
        write_file(os.path.join(folder, name), json.dumps({'version': VERSION, **content}).encode('ascii'))

    def _uid(self, speaker) -> Optional[str]:
        """The uid of a speaker, which SoCo may have to ask it for"""
        if speaker is None:
            return None
        if self._leader[0] is not speaker:
            try:
                self._leader = (speaker, speaker.uid)
            except Exception as e:
                log.debug(f"No uid from {speaker.ip_address}: {e}")
                return None
        return self._leader[1]
