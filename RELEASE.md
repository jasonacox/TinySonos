# Release Notes

## 📋 What's Next

Ideas in rough order. Suggestions and pull requests are welcome.

### Next: Protect the API
Today, another website that is open in a browser on your network can control playback, for example change the volume or clear the queue. Playlists and music files are protected already.

- [ ] Only the TinySonos page can control playback, not other websites
- [ ] A protected way in for scripts and home automation, such as an access key
- [ ] Examples for scripts in [API.md](API.md)

**This will change the API:** scripts that use addresses like `/pause` will need the key. It gets a release of its own, with instructions.

### Later
- [ ] Sleep timer
- [ ] Preload the next song in Sonos, for no gap at all
- [ ] Health check for the container

### Under Consideration
- [ ] Move the web server to FastAPI, with generated API documentation
- [ ] Optional password for the web page

---

## v0.8.1 - Cleanup (Current)

### ✨ Better
- **TinySonos starts without a speaker.** The page opens and says that it is looking for the speakers. Before, TinySonos ended, so a new user only saw a page that did not open. What you add meanwhile plays as soon as a speaker is found. After a restart, music that waits only starts in the room where it was, unless you pick another one.
- **It also waits for the network**, for example if this computer starts faster than the router after a power cut.
- **The page says what to do** if it finds no speaker, and the message no longer covers the buttons at the top.

### 🔧 Under the Hood
- **Python 3.13 in the container.** Python 3.10 does not get security fixes any more. It still works if you run TinySonos without Docker.
- **The same packages in every build.** `requirements.txt` has exact versions, the ones of v0.8.0. Those for the tests moved to `requirements-dev.txt` and are not in the container any more.
- The API has one function for each address instead of a very long one. Addresses that do not exist now get the status `404`, and errors of a speaker `500` instead of a closed connection. A volume that does not exist, such as `/volume/abc`, returns an error instead of "OK".
- [AGENTS.md](AGENTS.md) starts with the principles for every change.
- Removed two old test pages, `/old.html` and `/test.html`.

---

## v0.8.0 - Keep the Queue

### ✨ New
- **The queue stays** when TinySonos is restarted or updated, with the current song, repeat and shuffle. Pages that are open just go on.
- **The music goes on where it was** if TinySonos was away for less than 10 minutes. It stays quiet if you had paused it, if the speakers are paused or play something else, or if the computer itself was restarted at any time of day, for example by a power cut. Press Play to go on. On Windows, it always waits for Play.
- **The same room**: TinySonos comes back in the room where it was. If those speakers start later, it looks for them for 10 minutes. Before, it took the first speaker that answered. A speaker of the room that is still away when the music goes on is added again when it returns, unless it was moved to another group or plays something else. One that is back earlier stays in the group it is in by then.

With Docker, this needs `-v tinysonos:/data`, as playlists do. The update to this version still clears the queue one last time.

### 📚 Smaller Things
- README: where your music and playlists are kept, that they stay after an update, and to keep the page off the internet. New pictures.
- A new `tinysonos-music` volume no longer starts with empty `cdrom`, `floppy` and `usb` folders.
- The install command and `run.sh` also work in shells that do not set `UID`, such as `sh`.

---

## v0.7.0 - Add Your Music

### ✨ New
- **Add music in the page**: songs or whole folders, from a phone, tablet or computer, with progress. Songs that are there already are skipped. Together with v0.5.0 and v0.6.0, no other program is needed any more.
- **Correct names and covers** of albums and songs. The files are never changed for this.
- **Delete** music that was added in the page, with undo.
- The optional PIN protects all of this as well.

Adding music is off until you set `UPLOADS=True` and let TinySonos write to the music folder, so existing installations stay as they are.

### 🔧 API and Settings
- `/music/status` tells what can be changed. Changes are `POST` requests, see [API.md](API.md#change-music).
- `KEEPFREE` sets how much space in MB uploads leave free on the disk (500 unless set).
- What is added goes into the folder `TinySonos` in the music folder. Nothing else in the music folder is written, moved or deleted.
- Playlists show the current names of songs in the library.
- With a Plex export, music can not be added or corrected here. `LIBRARY=folder` reads the files instead.

---

## v0.6.0 - Your Playlists

### ✨ New
- **Playlists in the page**: create, rename, sort and delete them, add any song, album or playlist, and save the queue as one. Removing and deleting can be undone.
- They are normal M3U files in the `tinysonos` volume, or in `PLAYLISTPATH`. Playlists of other programs are played as before and never changed.
- **Optional PIN**: set `PIN` to 4 to 12 digits to ask for it before playlists are changed. Playing music never needs it.
- Playlist files can have paths relative to the playlist, no `#EXTM3U` line, and older text encodings.

### 🐛 Fixed
- A title with ` - ` in a playlist lost everything after it, such as `Song - Live`.

### 🔧 API and Settings
- `/playlists/status` and `/playlists/show/{name}` tell what can be changed. Changes are `POST` requests with JSON, see [API.md](API.md).
- The event `playlists_changed` tells open pages about changes.
- With Docker, `-v tinysonos:/data` is needed to make playlists. Without it they would be gone after an update, so the page does not offer it.

---

## v0.5.1 - Playlist Fixes

### 🐛 Fixed
- **Security**: a playlist name with `..` could read text files outside of the playlist folder. Anyone on your network could do that, so please update.
- Without `M3UPATH`, playlists come from the music folder now, as documented. Before, the page could stay without any music.
- If the playlist folder is not available, the albums still are.

---

## v0.5.0 - Just Your Files

### ✨ New
- **No Plex needed**: TinySonos reads your music folder and takes titles, artists, albums and covers from the files. It never changes them.
- Finds new, changed and removed music every 30 minutes, or when you choose **Look for new music** in the menu.
- Remembers what it read, so the next start is quick. With Docker, add `-v tinysonos:/data` to keep it when you update.
- If the music folder is not available for a moment, the library stays as it is.
- If there is a Plex export in the music folder, everything works as before.

### 🔧 API and Settings
- `LIBRARY` chooses between `auto`, `folder` and `plex`, `DATAPATH` is the folder for what TinySonos remembers.
- `/library` tells where the library comes from and how far reading it is, and the events `library_status` and `library_changed` report changes.
- The media server sends FLAC, WAV, AAC, AIFF and WMA files with their own content type.

---

## v0.4.0 - Your Queue

### ✨ New
- **Play now, play next or add to the queue**: for every song, album and playlist. Play now keeps the rest of the queue and goes on with it afterwards.
- **Edit the queue**: remove a song, play it next, play it now, or move it to the end.
- **Undo** after removing a song or clearing the queue.
- **Jump within a song**: drag the progress bar.

### 🔧 API
- `/albumadd/{id}`, `/addsong/{key}`, `/playlist/{name}` and `/playfile/{path}` accept `?when=now` and `?when=next`.
- `/queue/remove/{qid}`, `/queue/move/{qid}/{position}`, `/queue/play/{qid}` and `/queue/undo/{qid}` edit the queue. Every song in `/queue` has a `qid`.
- `/seek/{seconds}` goes to a position in the current song, and the event `position_changed` reports it.

---

## v0.3.0 - Find the Song

### ✨ New
- **Search for songs** by title and artist, together with albums and playlists. Words can be in any order, and accents and punctuation do not matter: `beyonce` finds Beyoncé.
- Tap a found song to see its album, or **+** to add it to the queue.

### 🐛 Bug Fixes
- A file that Sonos cannot play is now also skipped if it was added as a single song. Before, TinySonos tried it again and again.
- New music is picked up correctly while a Plex export is still writing its files.

### 🔧 API
- `/search/{text}` finds songs.

---

## v0.2.0 - Made for Touch

### ✨ New Web Page
- **Built for tablets, kitchen screens and phones**: what is playing is always in view, and every control is large enough for a finger.
- **Takes its colors from the album cover.**
- **Music**: playlists, recently added and all albums in one place, with a search for albums, artists and playlists.
- **Rooms**: switch rooms on and off, set each volume, move the music to another room, or play everywhere.
- **Wall view**: cover, song and a large clock.
- Shows when another app is playing on the speakers, and when the speakers or TinySonos do not answer.
- Loads nothing from the internet and avoids recent browser features, for screens with old browsers.
- The previous page is still there: open the menu, then **Classic page**, or go to `/classic.html`.

### 🔒 Security
- The web server no longer returns files outside of its `web` folder. Before, anyone on the network could read other files with a crafted address. Please update.

### 🔧 API
- `/album-art/{id}.png` returns album covers from the main port as well.

---

## v0.1.3 - Move the Music

### 🎵 Playback
- **Switching zones moves the music**: the current song continues in the new zone where it was, and the previous zone stops. Before, the old zone played on and the new one started with the next song. If the music is paused, it stays silent until you press Play.

### 🐛 Bug Fixes
- `/rescan` keeps your zone as long as it answers. Before, it picked any speaker, and playback did not follow.
- `/setzone` with a speaker that does not answer changes nothing.

### 📚 Documentation
- New README with a quick start, all settings and troubleshooting. Removed options that no longer exist from all documents.

---

## v0.1.2 - The Music Keeps Going

### 🎵 Playback
- **No extra gap between songs**: the next song starts as soon as Sonos reports the end. Only a stop in the middle of a song is double-checked (v0.1.1 did that for every song, which added about 1 s).
- **Speakers can come and go**: as long as one speaker of the zone answers, the music goes on. Missing speakers are looked for every 5 s and added again when they return. If the speaker that leads the group disappears, another one continues the song where it was.
- **Speakers moved to another group are left alone**, and the rest of the zone plays on.
- **If Sonos cannot get the music files**, the queue is kept and tried again every 10 s until you press Stop. Files that Sonos gets but cannot play are skipped.

### 🐛 Bug Fixes
- The queue is no longer used up while a speaker or the media server is unreachable.
- Play starts the queue when no song is loaded.
- Pause and Stop are respected when the speaker does not get them: nothing starts by itself, and they are sent again.

---

## v0.1.1 - No More Songs Cut Off Mid-Play

### 🐛 Bug Fixes
- **Songs no longer end abruptly** (#4): buffering or a brief `STOPPED` blip used to start the next song. A song now ends only when Sonos stays `STOPPED` for 3 consecutive checks (about 1.5 s).
- **Next no longer skips extra songs** when Sonos is slow to start a stream: anything the playback monitor saw before the latest playback command is ignored.
- **A song that never starts is skipped** after about 5 s instead of leaving the jukebox silent.
- **Pausing or resuming from the Sonos app or Alexa is respected** (#4): the queue no longer skips ahead, and the web UI shows the right state.
- **The end of the last queued song is detected** (#4), so songs added later start playing.
- **"Add All" for albums works again**: `/albumadd` reported success but added nothing, because the controller never received the loaded music database. It also starts playback when nothing is queued or playing, as documented.
- **`/events` sends a valid HTTP response**: the status line was sent twice, which hid the content type from some clients.
- **Clear error when no Sonos speaker is found** (#2) instead of a `TypeError` at startup; `/rescan` keeps the current zone.

### 🧪 Tests
- GitHub Actions runs the tests with coverage and checks the container on every pull request.
- The test suite runs without a Sonos speaker on the network (#3), and the 5 outdated controller tests are fixed.

Thanks to @kochj23 (#2, #3) and @jasonacox-sam (#4)!

---

## v0.1.0 - Hyper-Aggressive Playback Controller

This is a **major release** that introduces a revolutionary hyper-aggressive playback controller. The new architecture eliminates race conditions and ensures seamless, continuous music playback without the skipping issues that plague native Sonos.

### 🎯 Core Architecture Changes
- **New Playback Controller**: Single-threaded command-queue architecture eliminates race conditions
- **Hyper-Aggressive Playback**: 0.5-second monitoring ensures seamless song transitions
- **State Management**: Controller tracks internal state, overriding unreliable Sonos hardware state
- **Supreme Master Mode**: TinySonos takes control from external sources (Alexa, Apple Music) when queue has songs
- **User Command Respect**: Explicitly honors stop/pause commands from UI while aggressively auto-playing queue

### ✨ New Features
- **Feature Flag System**: `USE_NEW_CONTROLLER` environment variable (default: "true") enables instant rollback
- **Dual Code Paths**: Legacy and new controller paths for safe migration
- **Monitoring Thread**: Detects song endings and auto-plays next track with 0.5s polling
- **External Source Takeover**: Automatically stops external players when TinySonos has queued songs
- **Smart Album Art**: Uses controller's album art for managed content, Sonos art for external sources
- **Enhanced Queue Display**: Shows currently playing track with ▶ icon, "Up Next" section for queued songs
- **Playlist Name Cleanup**: Removes .m3u8 extension from playlist display
- **Multiple Path Prefix Support**: DROPPREFIX environment variable now accepts comma-separated list
- **Auto-Start Playback**: Automatically starts playing when adding songs/playlists to empty queue

### 🎨 UI/UX Improvements
- **Control Panel State Display**: Shows current playback state (playing/paused/stopped) with button highlighting
- **Bottom Controls Action Display**: Shows next available action (play when stopped, pause when playing)
- **Speaker Table Auto-Width**: Table only expands to fit content, left-justified in container
- **Album Art Reliability**: Polling updates ensure album art displays even when SSE events are missed
- **State Initialization**: Page load now fetches initial state to set correct button highlights

### 🛠️ Developer Tools
- **Metadata Checker**: New `tools/check_metadata.py` script to verify audio file metadata and album art
  - Supports MP3, M4A/MP4, FLAC formats
  - Shows embedded album artwork presence, format, and size
  - Displays title, artist, album, genre metadata

### 🐛 Bug Fixes
- Fixed song skipping issues when clicking next button
- Fixed album art flipping to placeholder during long song playback
- Fixed control panel buttons not highlighting correctly on page load
- Fixed /setzone endpoint to return proper JSON response
- Fixed auto-play not working when loading playlist into empty queue
- Fixed time counter running when playback stopped
- Fixed playlist not continuing after first song (added monitoring thread)

### 📝 Code Quality
- New modular architecture: `src/controller.py`, `src/commands.py`, `src/adapter.py`
- Comprehensive logging for debugging and monitoring
- Thread-safe state access with read/write locks
- Statistics tracking (songs played, auto-plays, commands processed)
- Clean separation of concerns (command queue, controller, adapter)

### ⚙️ Configuration
- `USE_NEW_CONTROLLER`: Enable/disable new controller (default: "true")
- `DROPPREFIX`: Comma-separated list of path prefixes to remove from file paths

### 🔄 Migration Notes
- Existing installations automatically use new controller
- Set `USE_NEW_CONTROLLER=false` to revert to legacy behavior if needed
- Note: the legacy controller and `USE_NEW_CONTROLLER` are no longer part of TinySonos
- All endpoints maintain backward compatibility

## v0.0.27
- **UI/UX Enhancements**:
  - Redesigned disconnect button with eject icon (⏏) replacing "do not enter" emoji
  - Integrated Main Volume control into speaker table for consistent layout
  - Added styled speaker panel with surface background, rounded corners, and shadow
  - Aligned player and speaker panels with consistent top spacing
  - Alphabetically sorted speaker names in speaker list
  - Improved dark mode theme with better contrast and readability
  - Added top border to "Songs in Queue" heading for visual separation
  - Enhanced CSS with theme-aware variables for colors, surfaces, and shadows
  - Improved null-safety in DOM updates to prevent JavaScript errors
- **Code Quality**:
  - Refactored speaker table rendering for better maintainability
  - Added safety checks for DOM element updates to prevent null reference errors
  - Improved CSS organization and consistency

## v0.0.26
- Added Server-Sent Events (SSE) for real-time updates without polling
  - Real-time track changes, playback state, volume, and speaker updates
  - Automatic reconnection with exponential backoff
  - Graceful fallback to polling when SSE disconnected
- Improved play/pause button UX to show next action instead of current state
- Added "Disconnect" control to clear external music sources (Apple Music, Spotify, etc.)
- Enhanced browser refresh handling with clean SSE reconnection
- Added speaker join/unjoin functionality via web interface
- Clickable speaker status indicators to activate/deactivate speakers in group
- Enhanced speaker table display with Up/Down volume buttons
- Added `requirements.txt` for Python dependencies
- Improved documentation with local development setup instructions
- Suppressed connection reset error stack traces for cleaner logs

## v0.0.25
- Enhanced speaker volume control with individual sliders
- Improved multi-speaker management interface
- Added mute functionality for individual speakers
- Refined speaker table layout

## v0.0.24
- Bug fixes and stability improvements
- Code cleanup and optimization

## Earlier Versions (v0.0.1 - v0.0.23)

### Core Features
- **Web-Based Control Panel** - Interactive Sonos controller with modern UI
- **Media Server** - HTTP server on port 54000 for streaming local files to Sonos
- **API Server** - RESTful API on port 8001 for control and automation
- **Playlist Support** - M3U/M3U8 playlist loading and playback
- **Album Browser** - Browse music by albums, artists, recently added
- **Queue Management** - Manage playback queue with shuffle/repeat modes
- **Volume Control** - Group and individual speaker volume management
- **Plex Integration Tools**:
  - PlexExportM3U.py - Export Plex playlists to M3U format
  - PlexExportSongs.py - Export Plex metadata and album art
- **Docker Support** - Containerized deployment option
- **Auto-Discovery** - Automatic Sonos system detection

### Technical Details
- Built with Python 3
- Uses SoCo library for Sonos API integration
- Range HTTP server for media streaming
- Threading for concurrent API and media serving
- JSON-based metadata database support

## Initial Release (November 2022)
First public release of TinySonos - A simple web service to control Sonos speakers and play files from your local computer.
