"""
Playback Controller for TinySonos
Single-threaded controller that manages all playback state and operations
"""

import functools
import threading
import logging
import queue as queue_module
import os
import time
import requests
from typing import Optional, Dict, List, Callable, Any

from soco.exceptions import SoCoSlaveException

from .commands import Command, CommandType, CommandQueue

log = logging.getLogger(__name__)


class TrackEndDetector:
    """
    Decide when a song has really ended from polled Sonos transport states.

    Sonos reports TRANSITIONING while it buffers and can blip to STOPPED on a
    network hiccup, so a song has ended only when STOPPED follows PLAYING for
    confirm_polls consecutive polls. A song that never starts (unplayable file,
    speaker error) ends after start_polls instead, which leaves Sonos time to
    open the stream. Not thread-safe: used by the monitor thread only.
    """

    def __init__(self, confirm_polls=3, start_polls=10):
        self.confirm_polls = confirm_polls
        self.start_polls = start_polls
        self.reset()

    def reset(self):
        """Forget all samples."""
        self.last_state = None
        self.stopped_polls = 0

    def update(self, current_state):
        """Feed one polled state. Returns True once per confirmed song end."""
        if current_state in ("STOPPED", "NO_MEDIA_PRESENT") and self.last_state != "PAUSED_PLAYBACK":
            self.stopped_polls += 1
            needed = self.confirm_polls if self.last_state == "PLAYING" else self.start_polls
            if self.stopped_polls < needed:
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
    MAX_FAILED_SONGS = 3  # Songs in a row that may fail before the queue is kept for later

    # Commands that start afresh after songs failed to play
    USER_CONTROLS = (CommandType.NEXT, CommandType.PREV, CommandType.PLAY,
                     CommandType.STOP, CommandType.CLEAR_QUEUE)
    
    def __init__(self, sonos, db, db_songkey, mediahost, mediaport, mediapath):
        """
        Initialize the playback controller.
        
        Args:
            sonos: Sonos speaker instance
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
        self._failed: List[Dict] = []  # Songs in a row that did not play
        self._retry_on_add = False  # Queue was kept after a failure: try again when songs are added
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
    
    def start(self):
        """Start the controller thread"""
        if self.running:
            log.warning("Controller already running")
            return
        
        self.running = True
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
        
        log.info("PlaybackController: Started")
    
    def stop(self):
        """Stop the controller thread gracefully"""
        if not self.running:
            return
        
        log.info("PlaybackController: Stopping...")
        self.running = False
        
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
                    continue
                    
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
            if cmd.type in self.USER_CONTROLS:
                self._failed = []
                self._retry_on_add = False

            # Dispatch to appropriate handler
            if cmd.type == CommandType.NEXT:
                self._handle_next()
            elif cmd.type == CommandType.PREV:
                self._handle_prev()
            elif cmd.type == CommandType.PLAY:
                self._handle_play()
            elif cmd.type == CommandType.PAUSE:
                self._handle_pause()
            elif cmd.type == CommandType.STOP:
                self._handle_stop()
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
            elif cmd.type == CommandType._UPDATE_STATE:
                self._handle_update_state(cmd.data)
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
    def _handle_next(self):
        """
        Play next song from queue.
        This is the core jukebox functionality.
        """
        if not self.musicqueue:
            log.info("Next: Queue empty")
            self.playing = {}
            self._notify_track_changed()
            return
        
        self._finished = {}
        while self.musicqueue:
            song = self.musicqueue.pop(0)
            try:
                # Stop current playback first to ensure clean transition
                try:
                    self.sonos.stop()
                except requests.exceptions.ConnectionError:
                    raise
                except Exception as e:
                    log.debug(f"Error stopping before next song: {e}")
                self.sonos.play_uri(song['path'])
            except requests.exceptions.ConnectionError as e:
                # The monitor starts this song once the speaker answers again
                log.warning(f"Speaker not reachable, keeping the queue until it is: {e}")
                self._keep_queue([song], "PLAYING")
                return
            except SoCoSlaveException as e:
                log.error(f"Speaker joined another group, keeping the queue: {e}")
                self._keep_queue([song], "STOPPED")
                return
            except Exception as e:
                log.error(f"Error playing {song.get('title', 'Unknown')}: {e}")
                if self.repeat:
                    self.musicqueue.append(song)
                if self._too_many_failed(song):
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

        # Every remaining song failed
        self._keep_queue(self._failed, "STOPPED")

    def _keep_queue(self, songs: List[Dict], state: str):
        """Put songs that did not play back at the front of the queue, with nothing playing."""
        # With repeat on, a song may have failed twice or be back in the queue already
        unique = {id(song): song for song in songs + self.musicqueue}
        self.musicqueue = list(unique.values())
        self.playing = {}
        self._failed = []
        self._retry_on_add = True
        self.state = state
        self._notify_track_changed()
        self._notify_queue_changed()
        self._notify_state_changed()

    def _too_many_failed(self, song: Dict) -> bool:
        """
        Count a song that did not play. After MAX_FAILED_SONGS in a row the
        cause is probably not the songs (e.g. Sonos cannot reach the media
        server), so stop and keep them instead of using up the queue.
        """
        self._failed.append(song)
        if len(self._failed) < self.MAX_FAILED_SONGS:
            return False
        log.error(f"{len(self._failed)} songs in a row did not play, stopping and keeping the queue. "
                  f"Can Sonos reach the media server at {self.mediahost}:{self.mediaport}?")
        self._keep_queue(self._failed, "STOPPED")
        return True

    @changes_transport
    def _handle_prev(self):
        """Replay current song or go to previous"""
        song = self.playing or self._finished
        if not song:
            log.info("Prev: Nothing playing")
            return
        
        try:
            # Replay current song
            self.sonos.play_uri(song['path'])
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
            self.sonos.play()
            if not self.playing and self._is_our_track(self._finished):
                self.playing = self._finished  # Replaying the last song
                self._notify_track_changed()
            self.state = "PLAYING"
            self._notify_state_changed()
        except Exception as e:
            log.error(f"Error resuming playback: {e}")
    
    @changes_transport
    def _handle_pause(self):
        """Pause playback"""
        try:
            self.sonos.pause()
            self.state = "PAUSED"
            self._notify_state_changed()
        except Exception as e:
            log.error(f"Error pausing playback: {e}")
            if not self.playing:
                # Waiting for the speaker: do not start playing when it comes back
                self.state = "PAUSED"
                self._notify_state_changed()
    
    @changes_transport
    def _handle_stop(self):
        """Stop playback"""
        try:
            self.sonos.stop()
            self.state = "STOPPED"
            self._notify_state_changed()
        except Exception as e:
            log.error(f"Error stopping playback: {e}")
            if not self.playing:
                # Waiting for the speaker: do not start playing when it comes back
                self.state = "STOPPED"
                self._notify_state_changed()
    
    def _is_our_track(self, playing: Dict) -> bool:
        """True if the track loaded on Sonos is the given song, not an external source."""
        if not playing:
            return False
        uri = self.sonos.get_current_track_info().get('uri') or ''
        unquote = requests.utils.unquote
        return unquote(uri) == unquote(playing.get('path') or '')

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
            try:
                epoch = self._epoch
                if epoch != detector_epoch:
                    # Samples from before a playback command say nothing about what follows it
                    detector.reset()
                    detector_epoch = epoch
                self._check_playback(detector, epoch)
            except Exception as e:
                log.debug(f"Monitor: Error checking Sonos state: {e}")

            time.sleep(self.POLL_INTERVAL)

        log.info("Playback monitor: Stopped")

    def _check_playback(self, detector: TrackEndDetector, epoch: int):
        """Poll Sonos once and send any resulting command, tagged with epoch."""
        # Snapshot: the controller thread can change these while we wait on Sonos
        playing, has_queue = self.playing, bool(self.musicqueue)

        # A managed track is watched even with an empty queue, so the end of the
        # last song is seen and playback can start again when songs are added.
        if not playing and not has_queue:
            return

        transport_info = self.sonos.get_current_transport_info()
        current_state = transport_info['current_transport_state']
        state = self.state

        pause_or_resume = None
        if playing and current_state == "PAUSED_PLAYBACK" and state == "PLAYING":
            if self._is_our_track(playing):
                pause_or_resume = "PAUSED"
            else:
                # Our song was replaced by something now paused, so it is over
                current_state = "STOPPED"
        elif (playing and current_state == "PLAYING" and state != "STOPPED"
              and detector.last_state == "PAUSED_PLAYBACK" and self._is_our_track(playing)):
            pause_or_resume = "PLAYING"

        if epoch != self._epoch:
            return  # A playback command ran while we were polling

        started = detector.last_state == "PLAYING"
        song_ended = detector.update(current_state)

        if pause_or_resume:
            # Paused or resumed from the Sonos app or Alexa: respect it and show it in the UI
            log.info(f"Playback monitor: {pause_or_resume} from outside TinySonos")
            self.command_queue.put(Command(CommandType._UPDATE_STATE,
                                           data={'state': pause_or_resume, 'epoch': epoch}))
            return

        if state != "PLAYING":
            return  # Respect user stop/pause
        if not playing:
            # _handle_next stops any external source (Alexa, Apple Music, etc)
            log.info("Playback monitor: Queue has songs, taking control and starting playback")
        elif song_ended:
            log.info("Playback monitor: Song ended")
        else:
            return
        self.command_queue.put(Command(CommandType._TRACK_ENDED,
                                       data={'epoch': epoch, 'started': started}))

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
        
        if self.playing:
            if data and not data.get('started', True):
                log.error(f"{self.playing.get('title', 'Unknown')} did not start playing")
                if self._too_many_failed(self.playing):
                    return
            else:
                self._failed = []

        if self.musicqueue:
            log.debug("Track ended, auto-playing next song")
            self.stats['auto_plays'] += 1
            self._handle_next()
        elif self._failed:
            self._keep_queue(self._failed, "STOPPED")
        else:
            log.debug("Track ended, queue empty")
            self.state = "STOPPED"
            self._finished = self.playing
            self.playing = {}
            self._notify_state_changed()
            self._notify_track_changed()
    
    def _handle_update_state(self, data: Dict):
        """Update state from external event"""
        if self._is_stale(data):
            return
        if data and 'state' in data and data['state'] != self.state:
            self.state = data['state']
            self._notify_state_changed()
    
    # ========================================================================
    # QUEUE MANAGEMENT HANDLERS
    # ========================================================================
    
    def _enqueue_songs(self, songs: List[Dict]):
        """
        Add songs to the queue, starting playback if nothing was queued or
        playing, or if the queue was kept because songs could not be played.
        """
        start = not self.playing and (not self.musicqueue or self._retry_on_add)
        self.musicqueue.extend(songs)
        self._notify_queue_changed()
        if songs and start and self.state != "PLAYING":
            log.info("Nothing playing, auto-starting playback")
            self._handle_next()

    def _handle_add_album(self, data: Dict):
        """Add album to queue"""
        album_id = data.get('album_id')
        if not album_id or str(album_id) not in self.db:
            log.warning(f"Album {album_id} not found in database")
            return
        
        songs = self._load_album_songs(album_id)
        self._enqueue_songs(songs)
        log.info(f"Added {len(songs)} songs from album {album_id}")
    
    def _handle_add_song(self, data: Dict):
        """Add single song to queue"""
        song = self._build_song_from_data(data)
        if song:
            self.musicqueue.append(song)
            self._notify_queue_changed()
            log.info(f"Added song: {song.get('title', 'Unknown')}")
    
    def _handle_add_songs(self, data: Dict):
        """Add multiple songs to queue"""
        songs = data.get('songs', [])
        if songs:
            self._enqueue_songs(songs)
            log.info(f"Added {len(songs)} songs to queue")
    
    def _handle_add_playlist(self, data: Dict):
        """Add playlist (m3u) to queue"""
        songs = data.get('songs', [])
        if songs:
            self._enqueue_songs(songs)
            log.info(f"Added playlist with {len(songs)} songs")
    
    def _handle_clear_queue(self):
        """Clear the music queue"""
        count = len(self.musicqueue)
        self.musicqueue.clear()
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
    
    def _handle_switch_zone(self, data: Dict):
        """Switch to different Sonos zone"""
        zone_ip = data.get('zone_ip')
        if zone_ip:
            try:
                import soco
                self.sonos = soco.SoCo(zone_ip).group.coordinator
                log.info(f"Switched to zone: {zone_ip}")
            except Exception as e:
                log.error(f"Error switching zone: {e}")
    
    # ========================================================================
    # HELPER METHODS
    # ========================================================================
    
    def _load_album_songs(self, album_id: str) -> List[Dict]:
        """
        Load all songs from an album.
        
        Args:
            album_id: Album ID in database
            
        Returns:
            List of song dictionaries
        """
        songs = []
        album = self.db[str(album_id)]
        akey = album.get("key")
        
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
            if akey and os.path.isfile(f"{self.mediapath}/album-art/{akey}.png"):
                song['album_art'] = f"http://{self.mediahost}:{self.mediaport}/album-art/{akey}.png"
            else:
                song['album_art'] = None
            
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
            'path': f"http://{self.mediahost}:{self.mediaport}/{requests.utils.quote(track['path'][0])}",
            'akey': self.db[str(album_id)].get('key'),
            'skey': track.get('key')
        }
        
        akey = song['akey']
        if akey and os.path.isfile(f"{self.mediapath}/album-art/{akey}.png"):
            song['album_art'] = f"http://{self.mediahost}:{self.mediaport}/album-art/{akey}.png"
        else:
            song['album_art'] = None
        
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
                    'album_art': self.playing.get('album_art', '')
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
