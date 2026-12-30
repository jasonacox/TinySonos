"""
Playback Controller for TinySonos
Single-threaded controller that manages all playback state and operations
"""

import functools
import itertools
import threading
import logging
import queue as queue_module
import os
import re
import time
import requests
from collections import deque
from urllib.parse import unquote, urlparse
from typing import Optional, Dict, List, Callable, Tuple

from soco.exceptions import SoCoSlaveException, SoCoUPnPException

from . import zone
from .commands import Command, CommandType, CommandQueue
from .discovery import NoSpeaker
from .memory import QueueMemory, Remembered

log = logging.getLogger(__name__)


def seconds(position: Optional[str]) -> Optional[float]:
    """Convert a Sonos position (H:MM:SS) to seconds, or None if it is not known."""
    try:
        hours, minutes, secs = str(position).split(':')
        return int(hours) * 3600 + int(minutes) * 60 + float(secs)
    except ValueError:
        return None


class TrackEndDetector:
    """
    Decide when a song has really ended from polled Sonos transport states.

    Sonos reports TRANSITIONING while it buffers and can blip to STOPPED on a
    network hiccup. A stop at the end of the song counts at once, so the next
    song follows without a gap. A stop anywhere else has ended the song only
    after confirm_polls consecutive polls. A song that never starts (unplayable file,
    speaker error) ends after start_polls instead, which leaves Sonos time to
    open the stream. Not thread-safe: used by the monitor thread only.
    """

    def __init__(self, confirm_polls=3, start_polls=10):
        self.confirm_polls = confirm_polls
        self.start_polls = start_polls
        self.idle = False  # Set by the monitor: the speaker did not play at some time since the latest command
        self.reset()

    def reset(self):
        """Forget all samples."""
        self.remaining = None  # Seconds left in the song when last seen playing, if known
        self.moved = True  # False if the song was only ever seen at 0:00
        self.last_state = None
        self.stopped_polls = 0

    def update(self, current_state, at_end=False):
        """
        Feed one polled state. Returns True once per confirmed song end.
        at_end: the song had reached its end when it was last seen playing.
        """
        if current_state in ("STOPPED", "NO_MEDIA_PRESENT") and self.last_state != "PAUSED_PLAYBACK":
            self.stopped_polls += 1
            needed = self.confirm_polls if self.last_state == "PLAYING" else self.start_polls
            if self.stopped_polls < needed and not (at_end and self.last_state == "PLAYING"):
                return False
            self.reset()
            return True
        self.stopped_polls = 0
        # Buffering does not change which state the track was in
        if current_state != "TRANSITIONING":
            self.last_state = current_state
        return False


def changes_transport(handler):
    """Mark a controller handler as a playback command (see PlaybackController._epoch)."""
    @functools.wraps(handler)
    def wrapper(self, *args, **kwargs):
        self._epoch += 1
        try:
            return handler(self, *args, **kwargs)
        finally:
            self._epoch += 1
    return wrapper


class PlaybackController:
    """
    Single-threaded controller that manages all playback state.
    All state mutations happen in the controller thread only.
    
    This is the core of the jukebox functionality - it ensures continuous
    playback by automatically queuing the next song when one ends.
    """

    POLL_INTERVAL = 0.5  # Seconds between Sonos state checks
    END_POLL_INTERVAL = 0.1  # The same, around the end of a song
    NEAR_END = 2.0  # Seconds left when a song counts as ending
    ZONE_INTERVAL = 5.0  # Seconds between checks for missing speakers
    MEDIA_RETRY = 10.0  # Seconds between tries when Sonos cannot get our files
    GO_ON_RETRY = 5.0  # Seconds between tries to go on after a restart
    UNFETCHED_SONGS = 3  # Songs to try before deciding that it cannot
    
    def __init__(self, sonos, db, db_songkey, mediahost, mediaport, mediapath):
        """
        Initialize the playback controller.
        
        Args:
            sonos: Sonos speaker instance, or a NoSpeaker until speaker_found()
            db: Music database
            db_songkey: Song key lookup dictionary
            mediahost: Media server hostname
            mediaport: Media server port
            mediapath: Path to media files
        """
        # Dependencies
        self.sonos = sonos
        self.db = db
        self.db_songkey = db_songkey
        self.mediahost = mediahost
        self.mediaport = mediaport
        self.mediapath = mediapath
        
        # State (owned by controller thread - DO NOT ACCESS FROM OTHER THREADS)
        self.musicqueue: List[Dict] = []
        self.playing: Dict = {}
        self._unfetched: List[Dict] = []  # Songs in a row that failed without Sonos fetching them
        self._retried: List[Dict] = []  # Of those, the ones that got their second try
        self._retry_at = 0.0  # Earliest time to try the waiting queue again
        self._attempt_at = 0.0  # When the latest song was sent to Sonos
        self._removals = deque(maxlen=20)  # For undo: lists of (index, song, qid of the song before) removed together
        self._heard: Dict = {}  # The current song, once Sonos was seen playing it
        # Start where no earlier run was, so that a page left open cannot name a wrong song
        self._queue_ids = itertools.count(int(time.time() * 1000))
        self._finished: Dict = {}  # Last song, once the queue has run out (for prev/play)
        self.state: str = "STOPPED"
        self.repeat: bool = False
        self.shuffle: bool = False
        
        # Thread management
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.command_queue = CommandQueue()

        # Bumped by the controller thread before and after each playback command.
        # The monitor tags what it sees with this, so an observation that is
        # older than the latest command is dropped instead of acted on.
        self._epoch = 0
        
        # Written by other threads, read by the controller
        self._fetches = deque(maxlen=100)  # (path, time) of files requested from the media server
        self._unconfirmed: Optional[CommandType] = None  # Pause or stop that may not have arrived
        self._resume_at: Optional[str] = None  # Set if Play has to send the song to a new zone
        self._start_at: Optional[Tuple[Dict, str]] = None  # A song that waits for a speaker, and where it goes on
        self._position: Optional[str] = None  # Last position seen in the current song

        self._memory: Optional[QueueMemory] = None  # Gets the queue once the previous one is restored
        self._last_zone: Tuple[str, ...] = ()  # uids of the last run's speakers, until _last_run_is_over()
        self._zone_missing = False  # None of them was found yet
        self._going_on: Optional[Tuple[str, float]] = None  # Music waits to go on: when it was playing last
        self._go_on_at = 0.0  # Earliest time for the next try

        self._keeper = zone.ZoneKeeper()
        self._zone_wake = threading.Event()
        self._stopping = threading.Event()

        # Read lock (for thread-safe reads from API handlers)
        self._read_lock = threading.RLock()
        
        # Statistics
        self.stats = {
            'commands_processed': 0,
            'errors': 0,
            'songs_played': 0,
            'auto_plays': 0  # Songs played automatically by jukebox
        }
        
        # Callbacks for SSE broadcasting (set by server.py)
        self.on_track_changed: Optional[Callable] = None
        self.on_queue_changed: Optional[Callable] = None
        self.on_state_changed: Optional[Callable] = None
        self.on_volume_changed: Optional[Callable] = None
        self.on_zone_changed: Optional[Callable] = None
        self.on_position_changed: Optional[Callable] = None
    
    def start(self):
        """Start the controller thread"""
        if self.running:
            log.warning("Controller already running")
            return
        
        self.running = True
        self._stopping.clear()
        self.thread = threading.Thread(
            target=self._run,
            name="PlaybackController",
            daemon=True
        )
        self.thread.start()
        
        # Start monitoring thread to auto-play next song when current ends
        self.monitor_thread = threading.Thread(
            target=self._monitor_playback,
            name="PlaybackMonitor",
            daemon=True
        )
        self.monitor_thread.start()

        # Looks after missing speakers; separate because they can take seconds to time out
        self.zone_thread = threading.Thread(target=self._watch_zone, name="ZoneKeeper", daemon=True)
        self.zone_thread.start()
        
        log.info("PlaybackController: Started")
    
    def stop(self):
        """Stop the controller thread gracefully"""
        if not self.running:
            return
        
        log.info("PlaybackController: Stopping...")
        self.running = False
        self._stopping.set()
        self._zone_wake.set()
        
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=5)
            if self.thread.is_alive():
                log.warning("Controller thread did not stop cleanly")
        
        log.info("PlaybackController: Stopped")
    
    def _run(self):
        """
        Main controller loop - processes commands.
        This is the ONLY place where state is modified.
        """
        while self.running:
            try:
                # Get next command (with timeout to check running flag)
                try:
                    cmd = self.command_queue.get(timeout=0.1)
                    self._process_command(cmd)
                except queue_module.Empty:
                    pass
                self._wait_to_go_on()
                self._remember()
                    
            except Exception as e:
                log.error(f"Controller error: {e}", exc_info=True)
                self.stats['errors'] += 1
    
    def _process_command(self, cmd: Command):
        """
        Process a single command (runs in controller thread only).
        
        Args:
            cmd: Command to process
        """
        log.debug(f"Processing command: {cmd.type.value}")
        
        try:
            # Dispatch to appropriate handler
            if cmd.type == CommandType.NEXT:
                self._requeue_unfetched()
                self._handle_next()
            elif cmd.type == CommandType.PREV:
                self._handle_prev()
            elif cmd.type == CommandType.PLAY:
                self._handle_play()
            elif cmd.type == CommandType.PAUSE:
                self._handle_pause(cmd.data)
            elif cmd.type == CommandType.STOP:
                self._handle_stop(cmd.data)
            elif cmd.type == CommandType.ADD_ALBUM:
                self._handle_add_album(cmd.data)
            elif cmd.type == CommandType.ADD_SONG:
                self._handle_add_song(cmd.data)
            elif cmd.type == CommandType.ADD_SONGS:
                self._handle_add_songs(cmd.data)
            elif cmd.type == CommandType.ADD_PLAYLIST:
                self._handle_add_playlist(cmd.data)
            elif cmd.type == CommandType.CLEAR_QUEUE:
                self._handle_clear_queue()
            elif cmd.type == CommandType.QUEUE_REMOVE:
                self._handle_queue_remove(cmd.data)
            elif cmd.type == CommandType.QUEUE_MOVE:
                self._handle_queue_move(cmd.data)
            elif cmd.type == CommandType.QUEUE_PLAY:
                self._handle_queue_play(cmd.data)
            elif cmd.type == CommandType.QUEUE_UNDO:
                self._handle_queue_undo(cmd.data)
            elif cmd.type == CommandType.SEEK:
                self._handle_seek(cmd.data)
            elif cmd.type == CommandType.SET_VOLUME:
                self._handle_set_volume(cmd.data)
            elif cmd.type == CommandType.VOLUME_UP:
                self._handle_volume_up()
            elif cmd.type == CommandType.VOLUME_DOWN:
                self._handle_volume_down()
            elif cmd.type == CommandType.TOGGLE_REPEAT:
                self._handle_toggle_repeat()
            elif cmd.type == CommandType.TOGGLE_SHUFFLE:
                self._handle_toggle_shuffle()
            elif cmd.type == CommandType.SWITCH_ZONE:
                self._handle_switch_zone(cmd.data)
            elif cmd.type == CommandType._TRACK_ENDED:
                self._handle_track_ended(cmd.data)
            elif cmd.type == CommandType._ZONE_PLAN:
                self._handle_zone_plan(cmd.data)
            elif cmd.type == CommandType._UPDATE_STATE:
                self._handle_update_state(cmd.data)
            elif cmd.type == CommandType._RESTORE:
                self._handle_restore(cmd.data)
            elif cmd.type == CommandType._ZONE_FOUND:
                self._handle_zone_found(cmd.data)
            elif cmd.type == CommandType._SPEAKER_FOUND:
                self._handle_speaker_found(cmd.data)
            else:
                log.warning(f"Unknown command type: {cmd.type}")
            
            self.stats['commands_processed'] += 1
            self.command_queue.mark_processed()
            
            # Execute callback if provided
            if cmd.callback:
                try:
                    cmd.callback()
                except Exception as e:
                    log.error(f"Error in command callback: {e}")
                    
        except Exception as e:
            log.error(f"Error processing command {cmd.type}: {e}", exc_info=True)
            self.stats['errors'] += 1
            self.command_queue.mark_error()
    
    # ========================================================================
    # PLAYBACK CONTROL HANDLERS
    # ========================================================================
    
    def _is_stale(self, data: Optional[Dict]) -> bool:
        """True if a monitor command was overtaken by a newer playback command."""
        return bool(data) and data.get('epoch', self._epoch) != self._epoch

    @changes_transport
    def _handle_next(self, stop_first: bool = True):
        """
        Play next song from queue.
        This is the core jukebox functionality.

        Args:
            stop_first: Check who leads the zone and stop what is playing now;
                not needed when a song has just reached its end
        """
        if not self.musicqueue:
            log.info("Next: Queue empty")
            self.playing = {}
            self._going_on = self._resume_at = None
            self._notify_track_changed()
            return
        
        self._finished = {}
        while self.musicqueue:
            song = self.musicqueue.pop(0)
            try:
                self._reach_leader(follow=stop_first)
                if stop_first:
                    self._stop_before_next()
                self._continue_song(song, self._start_at[1] if self._start_at and self._start_at[0] is song else None)
                self._start_at = None
            except (requests.exceptions.ConnectionError, SoCoSlaveException) as e:
                log.warning(f"Speaker not available, waiting for one: {e}")
                self._wait([song], delay=1)
                self._zone_wake.set()
                return
            except Exception as e:
                log.error(f"Error playing {song.get('title', 'Unknown')}: {e}")
                if self._did_not_play(song, e):
                    return
                continue

            self.playing = song
            if self.repeat:
                self.musicqueue.append(song)
            was_playing, self.state = self.state == "PLAYING", "PLAYING"
            self.stats['songs_played'] += 1
            self._notify_track_changed()
            self._notify_queue_changed()
            if not was_playing:
                self._notify_state_changed()
            log.info(f"Now playing: {song.get('title', 'Unknown')}")
            return

        self._queue_finished()

    def _stop_before_next(self):
        """Stop current playback to ensure a clean transition."""
        try:
            self.sonos.stop()
        except requests.exceptions.ConnectionError:
            raise
        except Exception as e:
            log.debug(f"Error stopping before next song: {e}")

    def _play_song(self, song: Dict):
        """Send a song to Sonos."""
        self._attempt_at = time.monotonic()
        self._position = None
        self._heard = {}
        resume_at, self._resume_at = self._resume_at, None
        self._unconfirmed = None
        try:
            self.sonos.play_uri(song['path'])
        except requests.exceptions.ReadTimeout:
            # Sonos got the command but is slow; the monitor sees whether it plays
            log.warning(f"Sonos is slow to start {song.get('title', 'Unknown')}")
        except Exception:
            self._resume_at = resume_at
            raise
        self._last_run_is_over()

    def _reach_leader(self, follow: bool = True):
        """
        Make sure that playback commands go to the speaker that leads the zone
        now; someone may have moved the previous one to another group.

        Raises:
            ConnectionError: If it does not answer (SoCo itself would block for 20 s)
        """
        if self.needs_speaker():
            raise requests.exceptions.ConnectionError("no speaker was found yet")
        if not zone.reachable(self.sonos):
            raise requests.exceptions.ConnectionError(f"{self.sonos.ip_address} does not answer")
        if follow:
            playing = self.playing
            self._use_speaker(self._keeper.leader(self.sonos, lambda s: self._plays(s, playing)))

    def _use_speaker(self, speaker):
        """Control the zone through this speaker from now on."""
        if speaker is self.sonos:
            return
        log.info(f"Zone: now led by {speaker.ip_address}")
        self.sonos = speaker
        if self.on_zone_changed:
            self.on_zone_changed(speaker)

    def _queue_finished(self):
        """Nothing is left to play."""
        self.state = "STOPPED"
        self.playing = {}
        self._notify_state_changed()
        self._notify_track_changed()
        self._notify_queue_changed()

    def _wait(self, songs: List[Dict], delay: float):
        """
        Put songs that could not be played back at the front of the queue. The
        monitor tries again after delay seconds, until the user presses Stop.
        """
        unique = {id(song): song for song in self._unfetched + songs + self.musicqueue}
        self.musicqueue = list(unique.values())
        self._unfetched = []
        self._retry_at = time.monotonic() + delay
        self._going_on = self._resume_at = None     # This waits in its own way
        self.playing = {}
        self.state = "PLAYING"
        self._notify_track_changed()
        self._notify_queue_changed()
        self._notify_state_changed()

    def _did_not_play(self, song: Dict, error: Optional[Exception] = None) -> bool:
        """
        Decide what to do with a song that did not play. A file that Sonos
        fetched or refuses is bad, so it is skipped. If Sonos never asked for
        the files, it cannot reach our media server, so the queue waits.

        Returns:
            True if the queue is waiting, False to go on with the next song
        """
        refused = isinstance(error, SoCoUPnPException) and str(error.error_code) == "714"
        if refused or (self._was_fetched(song) and self._library_available()):
            log.warning(f"Skipping {song.get('title', 'Unknown')}: Sonos cannot play this file")
            self.musicqueue = [queued for queued in self.musicqueue if queued is not song]
            return False

        self._unfetched.append(song)
        untried = [queued for queued in self.musicqueue
                   if not any(queued is tried for tried in self._unfetched)]
        if untried and len(self._unfetched) < self.UNFETCHED_SONGS:
            return False
        log.error(f"Sonos cannot get music from {self.mediahost}:{self.mediaport} "
                  f"(or {self.mediapath} is not available), trying again in {self.MEDIA_RETRY:.0f} s")
        self._wait([], delay=self.MEDIA_RETRY)
        return True

    def _requeue_unfetched(self):
        """
        If another song did play, the media server works. Songs that failed
        before it get one more try; if that fails too, they are the problem.
        """
        if not self.playing or self._heard is not self.playing:
            # Nothing proves that the media server works, so this does not count as a try
            unique = {id(song): song for song in self._unfetched + self.musicqueue}
            self.musicqueue = list(unique.values())
            self._unfetched = []
            return
        again = [song for song in self._unfetched if not any(song is done for done in self._retried)]
        rest = [queued for queued in self.musicqueue
                if not any(queued is song for song in self._unfetched)]
        self.musicqueue = again + rest
        self._retried = again
        self._unfetched = []

    def note_media_request(self, path: str):
        """Called by the media server for every file that is requested from it."""
        self._fetches.append((unquote(path), time.monotonic()))

    def _was_fetched(self, song: Dict) -> bool:
        """True if the media server was asked for this song since it was sent to Sonos."""
        wanted = unquote(urlparse(song.get('path') or '').path)
        return any(path == wanted and when >= self._attempt_at for path, when in list(self._fetches))

    def _library_available(self) -> bool:
        """False if the media folder is missing or empty, e.g. an unmounted share."""
        try:
            with os.scandir(self.mediapath) as entries:
                return any(True for _ in entries)
        except OSError:
            return False

    @changes_transport
    def _handle_prev(self):
        """Replay current song or go to previous"""
        song = self.playing or self._finished
        if not song:
            log.info("Prev: Nothing playing")
            return
        
        try:
            # Replay current song
            self._reach_leader()
            self._play_song(song)
            self.playing = song
            self.state = "PLAYING"
            self._notify_track_changed()
        except Exception as e:
            log.error(f"Error replaying song: {e}")
    
    @changes_transport
    def _handle_play(self):
        """Resume playback, or start the queue if nothing is loaded"""
        if not self.playing and self.musicqueue:
            self._handle_next()
            return
        try:
            self._reach_leader()
            self._unconfirmed = None
            if self.playing and self._resume_at is not None:
                self._continue_song(self.playing, self._resume_at)
            else:
                self.sonos.play()
                self._last_run_is_over()
            if not self.playing and self._is_our_track(self.sonos, self._finished):
                self.playing = self._finished  # Replaying the last song
                self._notify_track_changed()
            self.state = "PLAYING"
            self._notify_state_changed()
        except Exception as e:
            if self.needs_speaker() and self.playing:
                log.info("Play: waiting for the first speaker")
                self._start_at = (self.playing, self._resume_at or '')
                self._wait([self.playing], delay=1)
            else:
                log.error(f"Error resuming playback: {e}")
    
    @changes_transport
    def _handle_seek(self, data: Dict):
        """Continue the current song at another position"""
        song = self.playing
        if not song or data.get('qid') not in (None, song.get('qid')):
            return      # Another song by now
        whole = max(0, int(data['seconds']))
        position = f"{whole // 3600}:{whole // 60 % 60:02d}:{whole % 60:02d}"
        if self.state == "STOPPED" or self._resume_at is not None:
            # Sonos does not have the song loaded, so Play sends it and goes to this position
            self._resume_at = position
        else:
            try:
                self._reach_leader()
                if not self._is_our_track(self.sonos, song):
                    log.info("Not seeking: another app is playing")
                    return
                self.sonos.seek(position)
            except Exception as e:
                log.error(f"Error going to {position}: {e}")
                return
        self._position = position
        if self.on_position_changed:
            self.on_position_changed({'position': whole})

    def _handle_pause(self, data: Optional[Dict] = None):
        """Pause playback"""
        self._halt(CommandType.PAUSE, "PAUSED", data)
    
    def _handle_stop(self, data: Optional[Dict] = None):
        """Stop playback"""
        self._halt(CommandType.STOP, "STOPPED", data)

    def _halt(self, command: CommandType, state: str, data: Optional[Dict]):
        """
        Pause or stop. The new state counts even if the speaker did not get the
        command, so nothing starts by itself; the monitor sends it again if our
        song turns out to be still playing.
        """
        if not self._is_stale(data):
            self._send_halt(command, state)

    @changes_transport
    def _send_halt(self, command: CommandType, state: str):
        self._unconfirmed = None
        self._going_on = None
        if command == CommandType.STOP:     # From the start then
            self._start_at = None
            if self._resume_at is not None:
                self._resume_at = ''
        try:
            self._reach_leader()
            if command == CommandType.PAUSE:
                self.sonos.pause()
            else:
                self.sonos.stop()
        except Exception as e:
            log.error(f"Error sending {command.value}: {e}")
            self._unconfirmed = command
        self.state = state
        self._notify_state_changed()
    
    @staticmethod
    def _is_our_track(speaker, playing: Dict, track: Optional[Dict] = None) -> bool:
        """True if the track loaded on the speaker is the given song, not an external source."""
        if not playing:
            return False
        uri = (track or speaker.get_current_track_info()).get('uri') or ''
        return unquote(uri) == unquote(playing.get('path') or '')

    def _watch_zone(self):
        """Keep the zone playing: check its speakers and send plans to the controller thread."""
        while self.running:
            playing, sonos = self.playing, self.sonos
            if self.state == "STOPPED":
                self._keeper.reset()  # What happens to the speakers now is not our business
            elif playing or self.musicqueue:
                try:
                    plan = self._keeper.check(lambda: self.sonos,
                                              lambda speaker: self._plays(speaker, playing))
                    if plan:
                        self.command_queue.put(Command(CommandType._ZONE_PLAN,
                                                       data={'plan': plan, 'sonos': sonos}))
                except Exception as e:
                    log.debug(f"Zone check failed: {e}")
            if self._keeper.dead_checks:
                # Is the coordinator really gone? Look again soon, but give it time to return
                self._stopping.wait(self.ZONE_INTERVAL * 0.4)
            else:
                self._zone_wake.wait(self.ZONE_INTERVAL)
            self._zone_wake.clear()

    def _plays(self, speaker, playing: Dict) -> bool:
        """True if the speaker is playing the given song."""
        state = speaker.get_current_transport_info()['current_transport_state']
        return state in ("PLAYING", "TRANSITIONING") and self._is_our_track(speaker, playing)

    def _plays_safely(self, speaker, playing: Dict) -> bool:
        """Like _plays, but False if the speaker does not answer."""
        try:
            return zone.reachable(speaker) and self._plays(speaker, playing)
        except Exception as e:
            log.debug(f"Error checking {speaker.ip_address}: {e}")
            return False

    def _handle_zone_plan(self, data: Dict):
        """Carry out a plan from the zone keeper"""
        plan = data['plan']
        if data['sonos'] is not self.sonos or self.state == "STOPPED":
            return
        if self.state == "PAUSED":
            if plan.coordinator and not plan.detach:
                self._use_speaker(plan.coordinator)  # Others are added when playback goes on
            return
        if plan.coordinator is None:
            log.warning("All speakers were moved to other groups, stopping and keeping the queue")
            if self.playing:
                self._wait([self.playing], delay=0)
            self.state = "STOPPED"
            self._notify_state_changed()
            return
        if plan.coordinator is not self.sonos:
            self._move_to(plan.coordinator, plan.detach)
        for speaker in plan.join:
            try:
                speaker.join(self.sonos, timeout=5)
                log.info(f"Zone: added {speaker.ip_address} again")
            except Exception as e:
                log.info(f"Zone: could not add {speaker.ip_address} yet: {e}")

    @changes_transport
    def _move_to(self, coordinator, detach: bool):
        """Go on with another speaker of the zone, continuing the current song if it stopped."""
        try:
            if detach:
                coordinator.unjoin(timeout=5)
            self._use_speaker(coordinator)
            if self.playing and not self._plays(coordinator, self.playing):
                self._continue_song(self.playing, self._position)
        except (requests.exceptions.ConnectionError, SoCoSlaveException) as e:
            log.warning(f"Speaker not available, waiting for one: {e}")
            self._wait([self.playing] if self.playing else [], delay=1)
        except Exception as e:
            log.error(f"Error moving to {coordinator.ip_address}: {e}")

    def _monitor_playback(self):
        """
        Monitor Sonos playback state and auto-play next song when current ends.
        This is CRITICAL for jukebox functionality - keeps music playing continuously.
        Runs in separate thread to avoid blocking command processing. It never
        changes controller state; it sends commands to the controller thread.

        HYPER-AGGRESSIVE MODE: If we have songs in queue and nothing is playing from us,
        we take over immediately - stopping any external sources (Alexa, Apple Music, etc).
        """
        detector = TrackEndDetector()
        detector_epoch = self._epoch

        while self.running:
            near_end = False
            try:
                epoch = self._epoch
                if epoch != detector_epoch:
                    # Samples from before a playback command say nothing about what follows it
                    detector.reset()
                    detector.idle = False
                    if self.playing and self._heard is self.playing:
                        # Still the same song, e.g. after a jump to its end
                        detector.last_state, detector.moved = "PLAYING", True
                    detector_epoch = epoch
                near_end = self._check_playback(detector, epoch)
            except Exception as e:
                log.debug(f"Monitor: Error checking Sonos state: {e}")

            time.sleep(min(self.POLL_INTERVAL, self.END_POLL_INTERVAL) if near_end else self.POLL_INTERVAL)

        log.info("Playback monitor: Stopped")

    def _check_playback(self, detector: TrackEndDetector, epoch: int) -> bool:
        """
        Poll Sonos once and send any resulting command, tagged with epoch.
        Returns True if the song is about to end.
        """
        # Snapshot: the controller thread can change these while we wait on Sonos
        playing, has_queue, sonos = self.playing, bool(self.musicqueue), self.sonos

        # A managed track is watched even with an empty queue, so the end of the
        # last song is seen and playback can start again when songs are added.
        if not playing and (not has_queue or time.monotonic() < self._retry_at):
            return False
        if not zone.reachable(sonos):
            self._zone_wake.set()
            return False

        transport_info = sonos.get_current_transport_info()
        current_state = transport_info['current_transport_state']
        track = sonos.get_current_track_info() if playing else {}
        state = self.state

        pause_or_resume = None
        if playing and current_state == "PAUSED_PLAYBACK" and state == "PLAYING":
            if self._is_our_track(sonos, playing, track):
                pause_or_resume = "PAUSED"
            else:
                # Our song was replaced by something now paused, so it is over
                current_state = "STOPPED"
        elif (playing and current_state == "PLAYING" and state != "STOPPED"
              and (detector.last_state == "PAUSED_PLAYBACK"
                   # After a restart: started on the speaker, and not a rest that still plays from its buffer
                   or state == "PAUSED" and self._resume_at is not None and detector.idle)
              and self._is_our_track(sonos, playing, track)):
            pause_or_resume = "PLAYING"

        if epoch != self._epoch:
            return False  # A playback command ran while we were polling
        detector.idle = detector.idle or current_state not in ("PLAYING", "TRANSITIONING")

        if playing and current_state == "PLAYING":
            position, duration = seconds(track.get('position')), seconds(track.get('duration'))
            if detector.last_state != "PLAYING" and detector.remaining is None:
                detector.moved = position != 0
            # Sonos goes back to 0:00 just before it reports the end of a song
            if position != 0 or detector.remaining is None or detector.remaining > self.NEAR_END:
                detector.moved = detector.moved or position != 0
                detector.remaining = duration - position if duration and position is not None else None
                self._position = track.get('position')

            if detector.moved:
                self._heard = playing

        # A song that never moved past 0:00 did not start, even if Sonos said PLAYING
        started = detector.last_state == "PLAYING" and detector.moved
        at_end = detector.remaining is not None and detector.remaining <= self.NEAR_END
        song_ended = detector.update(current_state, at_end)

        if self._unconfirmed and state != "PLAYING":
            if current_state not in ("PLAYING", "TRANSITIONING"):
                self._unconfirmed = None
            elif self._is_our_track(sonos, playing, track):
                log.info(f"Playback monitor: Still playing, sending {self._unconfirmed.value} again")
                self.command_queue.put(Command(self._unconfirmed, data={'epoch': epoch}))
                return False

        if pause_or_resume:
            # Paused or resumed from the Sonos app or Alexa: respect it and show it in the UI
            log.info(f"Playback monitor: {pause_or_resume} from outside TinySonos")
            self.command_queue.put(Command(CommandType._UPDATE_STATE,
                                           data={'state': pause_or_resume, 'epoch': epoch}))
            return False

        if state != "PLAYING":
            return False  # Respect user stop/pause
        if not playing:
            # _handle_next stops any external source (Alexa, Apple Music, etc)
            log.info("Playback monitor: Queue has songs, taking control and starting playback")
        elif song_ended:
            log.info("Playback monitor: Song ended")
        else:
            return at_end
        self.command_queue.put(Command(CommandType._TRACK_ENDED,
                                       data={'epoch': epoch, 'started': started,
                                             'at_end': bool(song_ended and at_end)}))
        return False

    def _handle_track_ended(self, data: Optional[Dict] = None):
        """
        Handle track ending - CRITICAL JUKEBOX FUNCTION.
        Immediately plays next song to ensure continuous music.
        This handles Sonos instability/flakiness.
        
        IMPORTANT: Only auto-plays if controller state is PLAYING.
        Respects user-initiated stop/pause commands.
        """
        if self._is_stale(data):
            log.debug("Track ended before the latest playback command, ignoring")
            return

        # Only auto-play if we're supposed to be playing (respect user stop/pause)
        if self.state != "PLAYING":
            log.info(f"Track ended but state is {self.state}, not auto-playing (user requested stop/pause)")
            return
        
        # A stop in the middle of a song can mean that the leader was moved away
        # while the others play on, and without a song something else may be playing
        stop_first = not (self.playing and data and data.get('at_end'))
        if stop_first and self.playing:
            try:
                self._reach_leader()
            except Exception as e:
                log.debug(f"Error looking for the zone's leader: {e}")
            if self._plays_safely(self.sonos, self.playing):
                return  # The others are still playing this song
        if self.playing:
            if data and not data.get('started', True):
                log.error(f"{self.playing.get('title', 'Unknown')} did not start playing")
                if self._did_not_play(self.playing):
                    return
            else:
                self._requeue_unfetched()

        if self.musicqueue:
            log.debug("Track ended, auto-playing next song")
            self.stats['auto_plays'] += 1
            self._handle_next(stop_first)
        else:
            log.debug("Track ended, queue empty")
            self._finished = self.playing
            self._queue_finished()
    
    def _handle_update_state(self, data: Dict):
        """Update state from external event"""
        if self._is_stale(data):
            return
        if data and 'state' in data and data['state'] != self.state:
            self.state = data['state']
            if self.state == "PLAYING":
                self._resume_at = None      # Sonos has the song
                self._last_run_is_over()
            self._notify_state_changed()
    
    # ========================================================================
    # KEEPING THE QUEUE THROUGH A RESTART
    # ========================================================================

    def restore(self, remembered: Remembered, memory: QueueMemory, missing: bool):
        """
        Go on with what an earlier run remembered, and remember it from now on.

        Args:
            missing: True if no speaker of the zone was found yet. See zone_found().
        """
        self.command_queue.put(Command(CommandType._RESTORE, data={
            'remembered': remembered, 'memory': memory, 'missing': missing}))

    def looks_for_zone(self) -> bool:
        """True until music plays after a restart, or someone picks a room"""
        return bool(self._last_zone)

    def zone_found(self, speaker):
        """This speaker leads the zone of the last run, or what is there of it"""
        self.command_queue.put(Command(CommandType._ZONE_FOUND, data={'speaker': speaker}))

    def needs_speaker(self) -> bool:
        """True until the first speaker is found"""
        return isinstance(self.sonos, NoSpeaker)

    def waits_for_speaker(self) -> bool:
        """True if music starts by itself when the first speaker is found"""
        return self.needs_speaker() and self._has_music() and bool(self._going_on or self.state == "PLAYING")

    def _has_music(self) -> bool:
        return bool(self.playing or self.musicqueue)

    def speaker_found(self, speaker):
        """There was no speaker at all, and this one can be used. It is not of the zone of the last run."""
        self.command_queue.put(Command(CommandType._SPEAKER_FOUND, data={'speaker': speaker}))

    @changes_transport
    def _handle_restore(self, data: Dict):
        """Bring back the queue. Music that was playing waits for _go_on()."""
        found: Remembered = data['remembered']
        self._memory = data['memory']
        self._last_zone, self._zone_missing = tuple(found.zone), data['missing']
        self.repeat, self.shuffle = found.repeat, found.shuffle
        self.playing, self.musicqueue = found.playing, found.queue
        # Pages that are still open know these ids, so new songs need others
        highest = max((song['qid'] for song in [*found.queue, found.playing] if song), default=0)
        self._queue_ids = itertools.count(max(highest + 1, int(time.time() * 1000)))
        if self.playing:
            self._resume_at = found.position    # Sonos may have lost the song, so Play sends it again
        self.state = found.state
        if found.state == "PLAYING":
            self.state = "PAUSED" if self.playing else "STOPPED"
            self._going_on = found.clock
        if self.playing or self.musicqueue:
            log.info(f"Queue: {len(self.musicqueue)} songs are back from the last run")
        self._notify_track_changed()
        self._notify_queue_changed()
        self._notify_state_changed()

    def _handle_zone_found(self, data: Dict):
        """Use the speakers of the last run, unless music plays or someone picked a room"""
        if not self._last_zone or data['speaker'] is self.sonos and not self._zone_missing:
            return
        self._zone_missing = False
        self._start_in(data['speaker'])

    def _handle_speaker_found(self, data: Dict):
        """Use the first speaker that answers"""
        if not self.needs_speaker():
            return
        if self._last_zone and self.state == "PLAYING":
            return      # What waits to be played is for the room of the last run, so it must not start in another one
        self._start_in(data['speaker'])

    def _start_in(self, speaker):
        """Use another zone, where nothing of ours plays yet"""
        with self._keeper.lock:     # Not in the middle of a check of the other zone
            self._epoch += 2        # What the monitor sees there now does not count
            self._use_speaker(speaker)
            self._keeper.reset()

    def _wait_to_go_on(self):
        """Called all the time by the controller thread: let music go on after a restart, as soon as that is possible."""
        if not self._going_on or not self._has_music():
            return
        if not self._memory.time_left(self._going_on):
            log.info("Queue: the music was away for too long to go on by itself")
            self._going_on = None
        elif not self._zone_missing and not self.needs_speaker() and time.monotonic() >= self._go_on_at:
            self._go_on_at = time.monotonic() + self.GO_ON_RETRY
            self._go_on()

    @changes_transport
    def _go_on(self):
        """Go on with the music, but not if someone paused it or uses the speakers for something else."""
        try:
            free, position = self._may_go_on(self._resume_at or '')
        except Exception as e:
            log.warning(f"Queue: the speaker does not answer, trying again: {e}")
            return
        if self.playing:
            self._resume_at = position
        if not free:
            log.info("Queue: the speakers are in use, paused, or in another room, waiting for Play")
            self._going_on = None
            return
        if self.playing:
            try:
                # Also if it still plays from its buffer: the rest of it was lost with the last run
                self._continue_song(self.playing, position)
            except SoCoUPnPException as e:
                log.error(f"Error going on with {self.playing.get('title', 'Unknown')}: {e}")  # The monitor sees it
                self._resume_at = None
            except Exception as e:
                log.warning(f"Queue: the speaker does not answer, trying again: {e}")
                return
        self._last_run_is_over()
        self.state = "PLAYING"      # Without a song, the monitor starts the queue
        self._notify_state_changed()

    def _last_run_is_over(self):
        """Music plays or someone picked a room, so what the last run did does not matter any more"""
        self._going_on = None
        if self._last_zone:
            self._keeper.expected = self._last_zone     # Some may still be away
        self._last_zone, self._zone_missing = (), False

    def _may_go_on(self, position: str):
        """
        Look at what happened to the speakers in the meantime.

        Returns:
            (False if someone paused the speaker, plays something else or leads the zone from another room, position of the song)
        """
        self._reach_leader(follow=False)
        if self._last_zone and self.sonos.uid not in self._last_zone:
            return False, position      # Without a last zone, there was no speaker yet
        state = self.sonos.get_current_transport_info()['current_transport_state']
        track = self.sonos.get_current_track_info()

        def loaded(song):
            """Without the address: this computer can have another one now"""
            return bool(song) and unquote(urlparse(track.get('uri') or '').path) == unquote(urlparse(song['path']).path)

        ours = loaded(self.playing)
        if not ours and state != "STOPPED" and self.musicqueue and loaded(self.musicqueue[0]):
            # The last run ended just after it sent the next song
            self.playing, position, ours = self.musicqueue.pop(0), '', True
            if self.repeat:
                self.musicqueue.append(self.playing)
            self._notify_track_changed()
            self._notify_queue_changed()
        if ours and state != "STOPPED" and seconds(track.get('position')):
            position = track['position']
        if state in ("PLAYING", "TRANSITIONING"):
            return ours, position
        return state != "PAUSED_PLAYBACK", position

    def _remember(self):
        """Note what is needed to go on after a restart. Called all the time by the controller thread."""
        if not self._memory:
            return
        songs = self.musicqueue
        if self._unfetched:     # They wait for another try, and with repeat they are in the queue as well
            songs = list({id(song): song for song in self._unfetched + songs}.values())
        playing, position = self.playing, self._position if self.state != "STOPPED" else None
        if self._resume_at is not None:
            position = self._resume_at
        if self._start_at and songs and songs[0] is self._start_at[0]:
            # For the next run it is the current song again, and with repeat it also comes back at the end
            (playing, position), songs = self._start_at, songs[1:] + (songs[:1] if self.repeat else [])
        # What waits is still the same for the next run
        state = "PLAYING" if self._going_on else self.state
        speaker, members = None, self._last_zone
        if not members:     # Copying the dict is atomic, while its lock can be taken for seconds
            speaker, members = self.sonos, tuple(dict.fromkeys([*self._keeper.members.copy(), *self._keeper.expected]))
        self._memory.note(playing, songs, state, self.repeat, self.shuffle, position or '',
                          speaker, members, self._going_on, self._epoch)

    # ========================================================================
    # QUEUE MANAGEMENT HANDLERS
    # ========================================================================
    
    def _enqueue_songs(self, songs: List[Dict], when: Optional[str] = None):
        """
        Add songs to the queue, starting playback if nothing was queued or playing.

        Args:
            when: 'now' to play them at once, 'next' to play them after the
                current song; otherwise they go to the end. The rest of the
                queue stays and follows.
        """
        if not songs:
            return
        # The id names this entry of the queue, also if the same song is in it twice
        songs = [dict(song, qid=next(self._queue_ids)) for song in songs]
        was_empty = not self.musicqueue and not self.playing
        if when == 'now':
            self._requeue_unfetched()
        if when in ('now', 'next'):
            self.musicqueue = songs + self.musicqueue
        else:
            self.musicqueue.extend(songs)
        self._notify_queue_changed()
        if when == 'now':
            self._handle_next()
        elif was_empty and self.state != "PLAYING":
            log.info("Queue was empty, auto-starting playback")
            self._handle_next()

    def _take_from_queue(self, qid: int):
        """Remove an entry; returns (index, song, qid of the song before), or None if it is gone already."""
        before = None
        for index, song in enumerate(self.musicqueue):
            if song.get('qid') == qid:
                return index, self.musicqueue.pop(index), before
            before = song.get('qid')
        log.info(f"Queue entry {qid} is gone already")
        return None

    def _handle_queue_remove(self, data: Dict):
        """Remove one song from the queue"""
        # With repeat on, a song that waits for another try is in the queue as well
        self._unfetched = [song for song in self._unfetched if song.get('qid') != data['qid']]
        taken = self._take_from_queue(data['qid'])
        if taken:
            self._removals.append([taken])
            self._notify_queue_changed()

    def _handle_queue_undo(self, data: Optional[Dict] = None):
        """
        Put back what was removed together with the song qid, or last if there
        is no qid. Several screens can edit the queue, and each undoes its own.
        """
        qid = (data or {}).get('qid')
        for removal in reversed(self._removals):
            if qid is None or any(song.get('qid') == qid for _, song, _ in removal):
                break
        else:
            log.info("Nothing to undo")
            return
        self._removals.remove(removal)
        ended = not self.playing and not self.musicqueue and self._finished
        for index, song, before in removal:
            present = [queued.get('qid') for queued in self.musicqueue]
            if song.get('qid') in present:
                continue
            # After the same song as before, or at the same position if that one is gone
            self.musicqueue.insert(present.index(before) + 1 if before in present else index, song)
        self._notify_queue_changed()
        if ended and self.state == "STOPPED":
            self._handle_next()     # The music ended only because these songs were missing

    def _handle_queue_move(self, data: Dict):
        """Move one song to another position in the queue, 0 is next"""
        taken = self._take_from_queue(data['qid'])
        if taken:
            self.musicqueue.insert(data['position'], taken[1])
            self._notify_queue_changed()

    def _handle_queue_play(self, data: Dict):
        """Play one song of the queue now; the others stay and follow"""
        self._requeue_unfetched()
        taken = self._take_from_queue(data['qid'])
        if taken:
            self.musicqueue.insert(0, taken[1])
            self._handle_next()

    def _handle_add_album(self, data: Dict):
        """Add album to queue"""
        album_id = data.get('album_id')
        if not album_id or str(album_id) not in self.db:
            log.warning(f"Album {album_id} not found in database")
            return
        
        songs = self.get_album_songs(album_id)
        self._enqueue_songs(songs, data.get('when'))
        log.info(f"Added {len(songs)} songs from album {album_id}")
    
    def _handle_add_song(self, data: Dict):
        """Add single song to queue"""
        song = self._build_song_from_data(data)
        if song:
            self.musicqueue.append(dict(song, qid=next(self._queue_ids)))
            self._notify_queue_changed()
            log.info(f"Added song: {song.get('title', 'Unknown')}")
    
    def _handle_add_songs(self, data: Dict):
        """Add multiple songs to queue"""
        songs = data.get('songs', [])
        if songs:
            self._enqueue_songs(songs, data.get('when'))
            log.info(f"Added {len(songs)} songs to queue")
    
    def _handle_add_playlist(self, data: Dict):
        """Add playlist (m3u) to queue"""
        songs = data.get('songs', [])
        if songs:
            self._enqueue_songs(songs)
            log.info(f"Added playlist with {len(songs)} songs")
    
    def _handle_clear_queue(self):
        """Clear the music queue"""
        songs = list({id(song): song for song in self._unfetched + self.musicqueue}.values())
        count = len(songs)
        if count:
            before = [None] + [song.get('qid') for song in songs]
            self._removals.append([(index, song, before[index]) for index, song in enumerate(songs)])
        self.musicqueue = []
        self._unfetched = []
        self._notify_queue_changed()
        log.info(f"Cleared queue ({count} songs removed)")
    
    # ========================================================================
    # VOLUME HANDLERS
    # ========================================================================
    
    def _handle_set_volume(self, data: Dict):
        """Set volume to specific level"""
        volume = data.get('volume')
        if volume is not None:
            try:
                self.sonos.group.volume = int(volume)
                # Small delay to let Sonos hardware acknowledge the change
                time.sleep(0.1)
                self._notify_volume_changed()
            except Exception as e:
                log.error(f"Error setting volume: {e}")
    
    def _handle_volume_up(self):
        """Increase volume by 1"""
        try:
            current = self.sonos.group.volume
            self.sonos.group.volume = min(100, current + 1)
            # Small delay to let Sonos hardware acknowledge the change
            time.sleep(0.1)
            self._notify_volume_changed()
        except Exception as e:
            log.error(f"Error increasing volume: {e}")
    
    def _handle_volume_down(self):
        """Decrease volume by 1"""
        try:
            current = self.sonos.group.volume
            self.sonos.group.volume = max(0, current - 1)
            # Small delay to let Sonos hardware acknowledge the change
            time.sleep(0.1)
            self._notify_volume_changed()
        except Exception as e:
            log.error(f"Error decreasing volume: {e}")
    
    # ========================================================================
    # SETTINGS HANDLERS
    # ========================================================================
    
    def _handle_toggle_repeat(self):
        """Toggle repeat mode"""
        self.repeat = not self.repeat
        self._notify_state_changed()
        log.info(f"Repeat: {'ON' if self.repeat else 'OFF'}")
    
    def _handle_toggle_shuffle(self):
        """Toggle shuffle mode"""
        self.shuffle = not self.shuffle
        self._notify_state_changed()
        log.info(f"Shuffle: {'ON' if self.shuffle else 'OFF'}")
    
    @changes_transport
    def _handle_switch_zone(self, data: Dict):
        """Switch to another Sonos zone; the current song moves there and goes on where it was"""
        zone_ip = data.get('zone_ip')
        if not zone_ip:
            return
        try:
            import soco
            speaker = soco.SoCo(zone_ip)
            if not zone.reachable(speaker):
                log.error(f"Cannot switch to zone {zone_ip}: it does not answer")
                return
            speaker = speaker.group.coordinator
        except Exception as e:
            log.error(f"Error switching zone: {e}")
            return
        self._last_run_is_over()
        if speaker is self.sonos:
            return

        song, position = self.playing, self._position
        if self.state == "PLAYING" and song:
            self._stop_old_zone(song)
        with self._keeper.lock:  # Not in the middle of a check of the old zone
            self.sonos = speaker
            self._keeper.reset()
            self._keeper.expected = ()
        self._unconfirmed = None
        log.info(f"Switched to zone: {zone_ip}")

        if self.state == "PLAYING" and song:
            try:
                self._continue_song(song, position)
            except (requests.exceptions.ConnectionError, SoCoSlaveException) as e:
                log.warning(f"Speaker not available, waiting for one: {e}")
                self._wait([song], delay=1)
            except Exception as e:
                log.error(f"Error playing in zone {zone_ip}: {e}")  # The monitor sees that it did not start
        elif song:
            # The new zone does not have our song yet, so Play has to send it
            self._resume_at = position or '' if self.state == "PAUSED" else ''

    def _stop_old_zone(self, song: Dict):
        """Stop our song where it plays now, but nothing that someone else started there."""
        try:
            self._reach_leader()
            if self._plays(self.sonos, song):
                self.sonos.stop()
        except Exception as e:
            log.warning(f"Could not stop the previous zone: {e}")

    def _continue_song(self, song: Dict, position: Optional[str]):
        """Play a song on the current speaker from a position (H:MM:SS) that was reached elsewhere."""
        self._play_song(song)
        if seconds(position):
            try:
                self.sonos.seek(position)
                self._position = position
            except Exception as e:
                log.warning(f"Could not continue at {position}, playing from the start: {e}")

    # ========================================================================
    # HELPER METHODS
    # ========================================================================
    
    def cover_url(self, album_key) -> Optional[str]:
        """Address of the cover of this album on the media server, or None."""
        album = self.db.get(str(album_key)) or {}
        path = str(album.get('thumbfile') or '')
        # The library of the music folder says so itself; an export has image files
        if not re.fullmatch(r'/album-art/\d+\.png', path):
            path = f"/album-art/{album_key}.png"
            if not album_key or not os.path.isfile(self.mediapath + path):
                return None
        return f"http://{self.mediahost}:{self.mediaport}{path}"

    def get_album_songs(self, album_id: str) -> List[Dict]:
        """
        Load all songs from an album.
        
        Args:
            album_id: Album ID in database
            
        Returns:
            List of song dictionaries
        """
        songs = []
        album = self.db[str(album_id)]
        akey = album.get("key") or str(album_id)
        
        for item in album.get("tracks", {}).values():
            song = {
                'title': item.get("song", "Unknown"),
                'artist': item.get('artist', "Unknown"),
                'length': item.get('length', "0:00"),
                'album': album.get('title', "Unknown"),
                'albumartist': album.get('artist', "Unknown"),
                'path': f"http://{self.mediahost}:{self.mediaport}{requests.utils.quote(item['path'][0])}",
                'akey': akey,
                'skey': item.get("key")
            }
            
            # Add album art if available
            song['album_art'] = self.cover_url(akey)
            
            # Add duration if available
            if 'length' in item:
                song['duration'] = item['length']
            
            songs.append(song)
        
        return songs
    
    def _build_song_from_data(self, data: Dict) -> Optional[Dict]:
        """
        Build song dictionary from command data.
        
        Args:
            data: Song data from command
            
        Returns:
            Song dictionary or None if invalid
        """
        # Implementation depends on data format
        # This is a placeholder that can be expanded
        if 'path' in data:
            return data
        
        # Try to load from db using song key
        if 'skey' in data and data['skey'] in self.db_songkey:
            album_id = self.db_songkey[data['skey']][0]
            album_tracks = self.db[str(album_id)]['tracks']
            for track in album_tracks.values():
                if track.get('key') == data['skey']:
                    return self._build_song_from_track(track, album_id)
        
        return None
    
    def _build_song_from_track(self, track: Dict, album_id: str) -> Dict:
        """Build song dict from track and album info"""
        song = {
            'title': track.get('song', 'Unknown'),
            'artist': track.get('artist', 'Unknown'),
            'length': track.get('length', '0:00'),
            'album': self.db[str(album_id)].get('title', 'Unknown'),
            'path': f"http://{self.mediahost}:{self.mediaport}/{requests.utils.quote(track['path'][0].lstrip('/'))}",
            'akey': self.db[str(album_id)].get('key'),
            'skey': track.get('key')
        }
        
        akey = song['akey']
        song['album_art'] = self.cover_url(akey)
        
        return song
    
    # ========================================================================
    # SSE NOTIFICATION METHODS
    # ========================================================================
    
    def _notify_track_changed(self):
        """Notify clients of track change via SSE"""
        if self.on_track_changed:
            try:
                self.on_track_changed({
                    'title': self.playing.get('title', ''),
                    'artist': self.playing.get('artist', ''),
                    'album': self.playing.get('album', ''),
                    'position': '0:00:00',
                    'duration': self.playing.get('duration', '0:00:00'),
                    'album_art': self.playing.get('album_art', ''),
                    'qid': self.playing.get('qid')
                })
            except Exception as e:
                log.error(f"Error in track_changed callback: {e}")
    
    def _notify_queue_changed(self):
        """Notify clients of queue change via SSE"""
        if self.on_queue_changed:
            try:
                self.on_queue_changed({'queuedepth': len(self.musicqueue)})
            except Exception as e:
                log.error(f"Error in queue_changed callback: {e}")
    
    def _notify_state_changed(self):
        """Notify clients of state change via SSE"""
        if self.on_state_changed:
            try:
                self.on_state_changed({
                    'state': self.state,
                    'repeat': self.repeat,
                    'shuffle': self.shuffle
                })
            except Exception as e:
                log.error(f"Error in state_changed callback: {e}")
    
    def _notify_volume_changed(self):
        """Notify clients of volume change via SSE"""
        if self.on_volume_changed:
            try:
                volume = self.sonos.group.volume
                self.on_volume_changed({'volume': volume})
            except Exception as e:
                log.error(f"Error in volume_changed callback: {e}")
    
    # ========================================================================
    # THREAD-SAFE READ METHODS (for API handlers)
    # ========================================================================
    
    def get_state(self) -> Dict:
        """
        Get current state snapshot (thread-safe).
        
        Returns:
            Dictionary with current state
        """
        with self._read_lock:
            return {
                'playing': self.playing.copy() if self.playing else {},
                'queue_depth': len(self.musicqueue),
                'state': self.state,
                'repeat': self.repeat,
                'shuffle': self.shuffle
            }
    
    def get_queue(self) -> List[Dict]:
        """
        Get queue snapshot (thread-safe).
        
        Returns:
            Copy of music queue
        """
        with self._read_lock:
            return self.musicqueue.copy()
    
    def get_playing(self) -> Dict:
        """
        Get currently playing song (thread-safe).
        
        Returns:
            Copy of playing dictionary
        """
        with self._read_lock:
            return self.playing.copy() if self.playing else {}
    
    def get_stats(self) -> Dict:
        """
        Get controller statistics (thread-safe).
        
        Returns:
            Dictionary with statistics
        """
        with self._read_lock:
            stats = self.stats.copy()
            stats['queue_stats'] = self.command_queue.get_stats()
            return stats
