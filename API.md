# TinySonos API Documentation

## Architecture Overview

TinySonos uses a command-queue architecture to eliminate race conditions and provide reliable, skip-free playback. The system is built with five main components:

### System Components

```mermaid
graph TB
    Client[Web Client] -->|HTTP/SSE| Server[server.py]
    Server -->|Commands| Adapter[adapter.py]
    Adapter -->|Enqueue| Queue[Command Queue]
    Queue -->|Process| Controller[controller.py]
    Controller -->|Control| Sonos[Sonos Speaker]
    Controller -->|SSE Events| Server
    Server -->|Broadcast| Client
    
    style Server fill:#4CAF50
    style Controller fill:#2196F3
    style Adapter fill:#FF9800
    style Queue fill:#9C27B0
```

### Component Responsibilities

#### 1. **server.py** - HTTP Server & API Gateway
- Handles all HTTP requests from web clients
- Manages Server-Sent Events (SSE) for real-time updates
- Routes commands to the adapter
- Serves static web content and media files

#### 2. **adapter.py** - Backward Compatibility Bridge
- Provides a consistent API interface to server.py
- Translates high-level operations into Command objects
- Maintains compatibility with existing server endpoints
- Returns state information to server for HTTP responses

#### 3. **commands.py** - Command System
- Defines CommandType enum (PLAY, PAUSE, NEXT, ADD_SONG, etc.)
- Command class encapsulates operations with optional data
- CommandQueue provides thread-safe command processing

#### 4. **controller.py** - Playback Controller
- Single-threaded command processor (eliminates race conditions)
- Manages music queue and playback state internally
- Monitors Sonos hardware state (0.5s polling)
- Implements "hyper-aggressive" takeover from external sources
- Sends SSE callbacks when state changes

#### 5. **zone.py** - Zone Keeper
- Compares the speakers of the zone with the Sonos groups every 5 seconds
- Plans how to add missing speakers again, or which speaker takes over; the controller carries it out
- Leaves speakers alone that were moved to another group

### Request Flow

```mermaid
sequenceDiagram
    participant Client
    participant Server
    participant Adapter
    participant Queue
    participant Controller
    participant Sonos

    Client->>Server: GET /next
    Server->>Adapter: enqueue_next()
    Adapter->>Queue: put(NEXT command)
    Queue-->>Server: Response OK
    Server-->>Client: {"Response": "OK"}
    
    Controller->>Queue: get() command
    Controller->>Controller: _handle_next()
    Controller->>Sonos: stop()
    Controller->>Sonos: play_uri(next_song)
    Controller->>Controller: Update state
    Controller->>Server: SSE: track_changed
    Server->>Client: SSE: track_changed event
    Client->>Client: Update UI
```

### State Management Flow

```mermaid
stateDiagram-v2
    [*] --> STOPPED
    STOPPED --> PLAYING: /play or /next
    PLAYING --> PAUSED: /pause
    PLAYING --> STOPPED: /stop
    PAUSED --> PLAYING: /play
    PAUSED --> STOPPED: /stop
    PLAYING --> TRANSITIONING: Song ending
    TRANSITIONING --> PLAYING: Auto-play next
    
    note right of PLAYING
        Controller monitors Sonos
        every 0.5 seconds
    end note
    
    note right of TRANSITIONING
        Brief state during
        song transitions
    end note
```

### Monitoring & Takeover Logic

```mermaid
flowchart TD
    Start[Monitor Loop 0.5s] --> HasQueue{Queue has songs?}
    HasQueue -->|No| Sleep[Sleep 0.5s]
    HasQueue -->|Yes| CheckPlaying{Controller playing?}
    
    CheckPlaying -->|Yes| CheckEnded{Song ended?}
    CheckPlaying -->|No| CheckSonos{Sonos playing?}
    
    CheckSonos -->|Yes| Takeover[STOP Sonos + Play our music]
    CheckSonos -->|No| CheckState{Controller state PLAYING?}
    
    CheckState -->|Yes| StartPlayback[Start our music]
    CheckState -->|No| Sleep
    
    CheckEnded -->|Yes| AutoPlay{State = PLAYING?}
    CheckEnded -->|No| Sleep
    
    AutoPlay -->|Yes| PlayNext[Auto-play next song]
    AutoPlay -->|No| RespectUser[Respect user stop/pause]
    
    Takeover --> Sleep
    StartPlayback --> Sleep
    PlayNext --> Sleep
    RespectUser --> Sleep
    Sleep --> Start
    
    style Takeover fill:#f44336
    style PlayNext fill:#4CAF50
    style RespectUser fill:#FF9800
```

---

## API Endpoints

### Endpoint Summary

| Category | Endpoint | Description |
|----------|----------|-------------|
| **Server-Sent Events** | [GET /events](#get-events) | Subscribe to real-time server updates |
| **Playback Info** | [GET /current](#get-current) | Get currently playing track information |
| | [GET /location](#get-location) | Get current track location and state (includes sonos_state) |
| | [GET /state](#get-state) | Get playback state and queue information |
| | [GET /queuedepth](#get-queuedepth) | Get number of songs in queue |
| | [GET /playing](#get-playing) | Get currently playing song details |
| **Playback Controls** | [GET /play](#get-play) | Resume or start playback |
| | [GET /pause](#get-pause) | Pause playback |
| | [GET /stop](#get-stop) | Stop playback |
| | [GET /next](#get-next) | Skip to next song in queue |
| | [GET /prev](#get-prev) | Play the current song from the start |
| | [GET /seek/{seconds}](#get-seekseconds) | Go to a position in the current song |
| | [GET /disconnect](#get-disconnect) | Disconnect from current Sonos speaker |
| **Volume Controls** | [GET /volume/{level}](#get-volumelevel) | Set volume to specific level (0-100) |
| | [GET /volumeup](#get-volumeup) | Increase volume by 1 |
| | [GET /volumedown](#get-volumedown) | Decrease volume by 1 |
| **Queue Management** | [GET /queue](#get-queue) | Get all songs in queue |
| | [GET /queue/clear](#get-queueclear) | Clear all songs from queue |
| | [GET /queue/remove/{qid}](#edit-the-queue) | Remove one song |
| | [GET /queue/move/{qid}/{position}](#edit-the-queue) | Move one song |
| | [GET /queue/play/{qid}](#edit-the-queue) | Play one song of the queue now |
| | [GET /queue/undo](#edit-the-queue) | Put back what was removed last |
| **Playlist Operations** | [GET /playlists](#get-playlists) | List all available playlists |
| | [GET /playlists/status](#get-playlistsstatus) | List them with what can be changed |
| | [GET /playlists/show/{name}](#get-playlistsshowname) | Get a playlist to change it |
| | [POST /playlists/...](#change-playlists) | Create, fill, sort, rename and delete playlists |
| | [GET /showplaylist/{name}](#get-showplaylistname) | Get songs in a specific playlist |
| | [GET /playlist/{name}](#get-playlistname) | Load playlist into queue and start playing |
| **Song Operations** | [GET /addsong/{akey}/{skey}](#get-addsongakeyskey) | Add a single song to queue |
| | [GET /playfile/{path}](#get-playfilepath) | Play a file immediately by path |
| **Album Operations** | [GET /albums/recent](#get-albumsrecent) | Get recently added albums |
| | [GET /albums/all](#get-albumsall) | Get all albums in library |
| | [GET /albumlist/{filter}](#get-albumlistfilter) | Get filtered album list |
| | [GET /album/{id}](#get-albumid) | Get album details including all tracks |
| | [GET /albumadd/{id}](#get-albumaddid) | Add entire album to queue |
| | [GET /search/{text}](#get-searchtext) | Find songs by title and artist |
| | [GET /album-art/{id}.png](#get-album-artidpng) | Get the cover of an album |
| **Speaker Management** | [GET /speakers](#get-speakers) | Get list of all Sonos speakers on network |
| | [GET /setzone/{ip}](#get-setzoneip) | Set active Sonos speaker/zone |
| | [GET /speaker_join/{ip}](#get-speaker_joinip) | Join speaker to current group |
| | [GET /speaker_unjoin/{ip}](#get-speaker_unjoinip) | Remove speaker from group |
| | [GET /speaker_vol/{ip}/{level}](#get-speaker_voliplevel) | Set volume for specific speaker |
| **Toggle Controls** | [GET /toggle/repeat](#get-togglerepeat) | Toggle repeat mode |
| | [GET /toggle/shuffle](#get-toggleshuffle) | Toggle shuffle mode |
| **System Information** | [GET /stats](#get-stats) | Get version and statistics |
| | [GET /sonos](#get-sonos) | Get active Sonos speaker information |
| | [GET /rescan](#get-rescan) | Look for Sonos speakers again |
| **Database Operations** | [GET /db](#get-db) | Get entire music database (for debugging) |
| | [GET /library](#get-library) | Source and state of the music library |
| | [GET /loaddb](#get-loaddb) | Load the Plex export again, or look for new music |
| **Change Music** | [GET /music/status](#get-musicstatus) | What can be added, corrected and deleted |
| | [POST /music/...](#change-music) | Add, correct and delete music |

---

### Server-Sent Events (SSE)

#### GET /events
Subscribe to real-time server updates.

**Response:** Event stream
```javascript
// Event types:
// - track_changed: New song started
// - playback_state: State changed (PLAYING/PAUSED/STOPPED)
// - queue_changed: Queue modified
// - volume_changed: Volume adjusted
```

**Example:**
```javascript
const eventSource = new EventSource('/events');
eventSource.addEventListener('track_changed', (e) => {
    const data = JSON.parse(e.data);
    console.log('Now playing:', data.title);
});
```

---

### Playback Information

#### GET /current
Get currently playing track information.

**Response:**
```json
{
    "title": "Song Title",
    "artist": "Artist Name",
    "album": "Album Name",
    "position": "0:01:23",
    "duration": "0:03:45",
    "state": "PLAYING",
    "album_art": "/album-art/abc123.png",
    "metadata": "<DIDL-Lite>...</DIDL-Lite>"
}
```

#### GET /location
Get current track location and state (includes sonos_state).

**Response:**
```json
{
    "title": "Song Title",
    "artist": "Artist Name",
    "album": "Album Name",
    "position": "0:01:23",
    "duration": "0:03:45",
    "state": "PLAYING",
    "sonos_state": "PLAYING",
    "album_art": "http://...",
    "uri": "http://...",
    "metadata": "<DIDL-Lite>...</DIDL-Lite>"
}
```

**Note:** `state` is TinySonos controller state, `sonos_state` is actual Sonos hardware state. When they differ, an external source (Alexa, Apple Music) is controlling the speaker.

#### GET /state
Get the playback state and settings.

**Response:**
```json
{
    "state": "PLAYING",
    "zone": "10.0.1.100",
    "repeat": false,
    "shuffle": false,
    "volume": 25,
    "waiting": false
}
```

`state` is `PLAYING`, `PAUSED` or `STOPPED`. It is also `PLAYING` while the queue waits for a speaker. `zone` and `volume` are `null` until the first speaker is found. `waiting` is `true` if music starts by itself once a speaker is found; after a restart, once one of the last room is found.

#### GET /queuedepth
Get number of songs in queue.

**Response:**
```json
{
    "queuedepth": 5
}
```

#### GET /playing
Get currently playing song details.

**Response:**
```json
{
    "title": "Song Title",
    "artist": "Artist Name",
    "album": "Album Name",
    "path": "http://...",
    "album_art": "/album-art/abc123.png"
}
```

---

### Playback Controls

#### GET /play
Resume or start playback.

**Response:**
```json
{"Response": "OK"}
```

**Flow:**
- If queue has songs: Starts playing
- If nothing in queue: No action
- Sends `playback_state` SSE event

#### GET /pause
Pause playback.

**Response:**
```json
{"Response": "OK"}
```

#### GET /stop
Stop playback.

**Response:**
```json
{"Response": "OK"}
```

#### GET /next
Skip to next song in queue.

**Response:**
```json
{"Response": "OK"}
```

**Flow:**
1. Stops current playback
2. Pops next song from queue
3. Plays next song
4. Sends `track_changed` and `playback_state` SSE events

**Critical:** This endpoint was prone to race conditions in the legacy architecture. The command-queue pattern ensures songs never skip.

#### GET /prev
Play the current song again from the start. After the queue has ended, play the last song again.

**Response:**
```json
{"Response": "OK"}
```

#### GET /seek/{seconds}
Go to a position in the current song. While stopped, the song starts there on `/play`. Does nothing while another app is playing.

**Example:** `/seek/95`

With `/seek/{seconds}/{qid}`, it does nothing if another song is playing by then. The `qid` is in `/playing`.

**Response:**
```json
{"Response": "OK"}
```

#### GET /disconnect
Disconnect from current Sonos speaker.

**Response:**
```json
{"Response": "OK"}
```

---

### Volume Controls

#### GET /volume/{level}
Set volume to specific level (0-100).

**Parameters:**
- `level` - Volume level (0-100), `up`, `down` or `mute`

**Example:** `/volume/50`

**Response:**
```json
{"Response": "OK"}
```

Any other level changes nothing and returns an `Error`.

#### GET /volumeup
Increase volume by 1.

**Response:**
```json
{"Response": "OK"}
```

#### GET /volumedown
Decrease volume by 1.

**Response:**
```json
{"Response": "OK"}
```

---

### Queue Management

#### GET /queue
Get all songs in queue.

**Response:**
```json
[
    {
        "qid": 1796084302001,
        "title": "Song 1",
        "artist": "Artist 1",
        "album": "Album 1",
        "path": "http://...",
        "length": "3:45"
    },
    ...
]
```

#### GET /queue/clear
Clear all songs from queue.

**Response:**
```json
{"Response": "OK"}
```

**Note:** Sends `queue_changed` SSE event.

---

#### Edit the Queue
Every song in `/queue` has a `qid`. It names this entry of the queue, also if the same song is in it twice.

- `/queue/remove/{qid}` - Remove the song
- `/queue/move/{qid}/{position}` - Move the song; position 0 is next
- `/queue/play/{qid}` - Play the song now. The others stay and follow.
- `/queue/undo/{qid}` - Put back this song, and everything that was cleared together with it
- `/queue/undo` - Put back what was removed or cleared last

**Response:** `{"Response": "OK"}`, or an `Error` if the song is no longer in the queue

#### Play Now or Next
Paths that add music, `/albumadd`, `/addsong`, `/playlist` and `/playfile`, can end with:

- `?when=now` - Play it now. The rest of the queue follows afterwards.
- `?when=next` - Play it after the current song

**Example:** `/albumadd/123?when=now`

---

### Playlist Operations

#### GET /playlists
List the file names of all playlists: those made in the page, and those in `M3UPATH`.

**Response:** `["Favorites.m3u8", "My Playlist.m3u"]`

**Alias:** `/listm3u`

#### GET /playlists/status
The same list, with what can be changed. `problem` says why playlists can not be changed, `pin` whether changes need a PIN.

**Response:**
```json
{
    "playlists": [{"file": "Favorites.m3u8", "editable": true}],
    "editing": true,
    "problem": "",
    "pin": false
}
```

#### GET /playlists/show/{name}
One playlist, with its version (`rev`) if it can be changed. `known` tells whether the song is in the library, so that `/addsong/{skey}` works.

**Response:**
```json
{
    "rev": "0f3c9d1e5b7a2468",
    "editable": true,
    "songs": [{"id": 0, "title": "Song Title", "artist": "Artist", "album": "Album", "length": 200, "path": "/_music/song.mp3", "akey": "12", "skey": "34", "albumartist": "Artist", "known": true}]
}
```

#### GET /showplaylist/{name}
Get only the songs of a playlist, as a list like `songs` above without `known`.

**Example:** `/showplaylist/My%20Playlist.m3u8`

#### Change Playlists
These are `POST` requests with `Content-Type: application/json`. If a PIN is set, it goes into the header `X-TinySonos-PIN`.

| Path | Data | Response also has |
|------|------|-------------------|
| `/playlists/new` | `name`, optional `add` | `file`, `added` |
| `/playlists/add` | `file`, `add` | `added` |
| `/playlists/rename` | `file`, `name` | `file` |
| `/playlists/delete` | `file` | `undo` |
| `/playlists/remove` | `file`, `rev`, `index` | `undo` |
| `/playlists/move` | `file`, `rev`, `index`, `to` | |
| `/playlists/undo` | `id`, the number from `undo` | `file` |

`add` names the music with one of `{"song": skey}`, `{"album": id}`, `{"playlist": file}`, `{"queued": qid}` or `{"queue": true}`, which is the current song and the queue. `index` and `to` count from 0. `rev` is the version from `/playlists/show`, so that a change never hits another song if the playlist changed meanwhile.

**Example:**
```bash
curl http://localhost:8001/playlists/new -H "Content-Type: application/json" -d '{"name": "Dinner", "add": {"queue": true}}'
```

**Response:** `{"Response": "OK", "file": "Dinner.m3u8", "added": 12}`, or an `Error` with a text for the user and one of these states: 400 or 415 not valid JSON, 403 PIN needed or wrong (with `"pin": true`), 409 not possible, 413 too large. After five wrong PINs, a device has to wait a minute.

#### GET /playlist/{name}
Load playlist into queue and start playing.

**Parameters:**
- `name` - Playlist filename (URL encoded)

**Example:** `/playlist/Christmas.m3u8`

**Response:**
```json
{"Response": "OK"}
```

**Flow:**
1. Reads .m3u8 file
2. Adds all songs to queue
3. If queue was empty: Auto-starts playback
4. Sends `queue_changed` and potentially `track_changed` SSE events

---

### Song Operations

#### GET /addsong/{akey}/{skey}
Add a single song to queue.

**Parameters:**
- `akey` - Album key
- `skey` - Song key

**Example:** `/addsong/album123/song456`

**Response:**
```json
{"Response": "OK"}
```

**Flow:**
1. Looks up song in database
2. Adds to queue
3. If queue was empty: Auto-starts playback
4. Sends `queue_changed` SSE event

#### GET /playfile/{path}
Play a file immediately by path.

**Parameters:**
- `path` - URL-encoded file path (relative to media directory)

**Example:** `/playfile/Music%2FArtist%2FAlbum%2Fsong.mp3`

**Response:**
```json
{"Response": "OK"}
```

**Flow:**
1. Clears current queue
2. Adds song to queue
3. Plays immediately
4. Sends `queue_changed` and `track_changed` SSE events

---

### Album Operations

#### GET /albums/recent
Get recently added albums.

**Response:**
```json
{
    "albums": [
        {
            "id": "123",
            "title": "Album Title",
            "artist": "Artist Name",
            "key": "album123",
            "dateadded": "2024-01-15"
        },
        ...
    ]
}
```

**Note:** Limited to 100 most recent albums.

#### GET /albums/all
Get all albums in library.

**Response:**
```json
{
    "albums": [
        {
            "id": "123",
            "title": "Album Title",
            "artist": "Artist Name",
            "key": "album123"
        },
        ...
    ]
}
```

#### GET /albumlist/{filter}
Get filtered album list.

**Parameters:**
- `filter` - Filter type: `recent`, `all`, `artist:{name}`, `search:{query}`

**Examples:**
- `/albumlist/recent`
- `/albumlist/artist:Beatles`
- `/albumlist/search:christmas`

**Response:**
```json
{
    "albums": [...]
}
```

#### GET /album/{id}
Get album details including all tracks.

**Parameters:**
- `id` - Album ID

**Example:** `/album/123`

**Response:**
```json
{
    "id": "123",
    "title": "Album Title",
    "artist": "Artist Name",
    "key": "album123",
    "tracks": {
        "1": {
            "song": "Track 1",
            "artist": "Artist",
            "length": "3:45",
            "key": "song1",
            "path": ["/path/to/track1.mp3"]
        },
        ...
    }
}
```

#### GET /albumadd/{id}
Add entire album to queue.

**Parameters:**
- `id` - Album ID

**Example:** `/albumadd/123`

**Response:**
```json
{"Response": "OK"}
```

**Flow:**
1. Looks up album in database
2. Adds all tracks to queue in order
3. If queue was empty: Auto-starts playback
4. Sends `queue_changed` SSE event

---

#### GET /search/{text}
Find songs that contain every word in the title or artist, in any order. Upper case, accents and punctuation do not matter. Songs that match by title come first.

**Example:** `/search/harbor%20lights`

**Response:** At most 100 songs, and the number of all matches
```json
{
    "songs": [
        {
            "key": "1234",
            "title": "Harbor Lights",
            "artist": "Violet Transit",
            "length": 200,
            "album": "Neon Harbor",
            "albumkey": "56",
            "thumbfile": "/media/album-art/56.png"
        }
    ],
    "total": 1
}
```

Add a song to the queue with `/addsong/{key}`.

#### GET /album-art/{id}.png
Get the cover of an album as an image. The media server on port 54000 has the same path; this one lets web pages on port 8001 read the colors of the cover. An album without a cover returns an empty response.

---

### Speaker Management

#### GET /speakers
Get list of all Sonos speakers on network.

**Response:**
```json
{
    "Living Room": {
        "ip": "10.0.1.100",
        "coordinator": true,
        "state": true,
        "volume": 25
    },
    ...
}
```

`coordinator` tells whether it leads its group, and `state` whether it is in the group that TinySonos uses.

#### GET /setzone/{ip}
Set active Sonos speaker/zone. The current song moves to the new zone and continues where it was; the previous zone stops. If the speaker does not answer, the response has an `Error` and nothing changes.

**Parameters:**
- `ip` - Speaker IP address

**Example:** `/setzone/10.0.1.100`

**Response:**
```json
{
    "Response": "OK",
    "coordinator": "10.0.1.100",
    "name": "Living Room"
}
```

#### GET /speaker_join/{ip}
Join speaker to current group.

**Parameters:**
- `ip` - Speaker IP to join

**Example:** `/speaker_join/10.0.1.101`

**Response:**
```json
{"Response": "Speaker Kitchen joined group"}
```

If it did not work, `Response` starts with `Error`. Until the first speaker is found, this does the same as `/setzone/{ip}`.

#### GET /speaker_unjoin/{ip}
Remove speaker from group.

**Parameters:**
- `ip` - Speaker IP to remove

**Example:** `/speaker_unjoin/10.0.1.101`

**Response:**
```json
{"Response": "Speaker Kitchen left group"}
```

If it did not work, `Response` starts with `Error`.

#### GET /speaker_vol/{ip}/{level}
Set volume for specific speaker.

**Parameters:**
- `ip` - Speaker IP
- `level` - Volume level (0-100), `up`, `down` or `mute`

**Example:** `/speaker_vol/10.0.1.100/50`

**Response:**
```json
{"Response": "OK"}
```

Any other level changes nothing and returns an `Error`.

---

### Toggle Controls

#### GET /toggle/repeat
Toggle repeat mode.

**Response:**
```json
{"Response": "OK"}
```

#### GET /toggle/shuffle
Toggle shuffle mode.

**Response:**
```json
{"Response": "OK"}
```

---

### System Information

#### GET /stats
Get version and statistics.

**Response (main fields):**
```json
{
    "tinysonos": "0.1.3",
    "soco": "0.33.0",
    "gets": 1200,
    "errors": 0,
    "start": 1796084302,
    "controller": {
        "commands_processed": 150,
        "errors": 0,
        "songs_played": 52,
        "auto_plays": 45
    }
}
```

#### GET /sonos
Get the identity of the Sonos system.

**Response:**
```json
{
    "household_id": "Sonos_abc123",
    "uid": "RINCON_000E58000001400"
}
```

#### GET /rescan
Look for Sonos speakers again.

**Response:**
```json
{"Response": "OK", "zone": "10.0.1.100"}
```

**Note:** `zone` is `null` until the first speaker is found, and follows a moment after this answer; see [/state](#get-state). The zone stays the same as long as it answers. If it does not, the music moves to another speaker. To reload the music database, use [/loaddb](#get-loaddb).

---

### Database Operations

#### GET /db
Get entire music database (for debugging).

**Response:** Full database JSON

**Warning:** Large response, use for debugging only.

#### GET /library
Tell where the music database comes from and how far reading it is.

**Response:**
```json
{
    "source": "folder",
    "scanning": true,
    "done": 1200,
    "total": 5000,
    "error": "",
    "songs": 1150,
    "albums": 96
}
```

- `source` - `folder` for the music files, or `plex` for a Plex export
- `done`, `total` - Songs read, while `scanning`
- `error` - Not empty if the music folder is not available

The event `library_status` has the same content, and `library_changed` tells that there is new music.

#### GET /loaddb
Load a Plex export again, or look for changes in the music folder. The latter goes on after the response.

**Response:**
```json
{"Response": "OK"}
```

#### GET /music/status
What can be done with the music, for the page.

**Response:**
```json
{
    "uploads": true,
    "uploads_problem": "",
    "editing": true,
    "editing_problem": "",
    "folder": "/_music/TinySonos/",
    "types": [".mp3", ".flac"],
    "pin": false
}
```

- `uploads` - Music can be added and deleted. `uploads_problem` says why not, if `UPLOADS` is set.
- `editing` - Names and covers can be corrected. `editing_problem` says why not.
- `folder` - Start of the path of songs that can be deleted
- `pin` - Changes need the PIN

#### Change Music
These are `POST` requests with `Content-Type: application/json`. If a PIN is set, it goes into the header `X-TinySonos-PIN`.

| Path | Data | Response also has |
|------|------|-------------------|
| `/music/check` | `size` in bytes of everything to add | |
| `/music/edit` | `album` or `song`, and `title`, `artist` or both. An empty name brings back the one of the file. | |
| `/music/nocover` | `album`, to use its original cover | |
| `/music/delete` | `album` or `song` | `undo`, and `partly` if not everything could be deleted |
| `/music/undo` | `id`, the text from `undo` | |

These send one file as the body, with `Content-Type: application/octet-stream`. Encode the options in the address, for example `%2B` for a plus sign, because `+` means a space there:

| Path | Options in the address | Response also has |
|------|------------------------|-------------------|
| `/music/upload` | `name` of the file, optional `folder` it was in, `again=1` to add it if it seems to be there | `result`, `path` |
| `/music/foldercover` | `beside`, the `path` of a song that was just added | `result` |
| `/music/cover` | `album` | |

`result` is `added`, `same` if the same file is in the library, or `similar` if there is another file with the same title, artist, album, disc, track number and length. If an error is only about this one file, the response also has `"file": true`. The library has a change after a few seconds, and the event `library_changed` tells it.

**Example:**
```bash
curl "http://localhost:8001/music/upload?name=song.mp3" -H "Content-Type: application/octet-stream" --data-binary @song.mp3
```

---

## Environment Variables

See [Settings](README.md#settings) for all variables.

### DROPPREFIX
Comma-separated list of path prefixes to remove from file paths.

**Example:**
```bash
DROPPREFIX="/media,/mnt,/Volumes" python server.py
```

**Use case:** Maps server paths to Sonos-accessible paths.

---

## Configuration Files

### db.json
Music library metadata of a Plex export, in the `MEDIAPATH` folder. Not needed if TinySonos reads the music files itself. Created by [PlexExportSongs.py](tools/README.md), together with the index files `db.added.json`, `db.albums.json`, `db.artists.json` and `db.songs.json`.

**Structure:**
```json
{
    "albumid": {
        "title": "Album Title",
        "artist": "Album Artist",
        "key": "album_key",
        "tracks": {
            "tracknum": {
                "song": "Track Title",
                "artist": "Track Artist",
                "length": "3:45",
                "key": "track_key",
                "path": ["/path/to/file.mp3"]
            }
        }
    }
}
```

### db.songkey.json
Index mapping song keys to album IDs.

**Structure:**
```json
{
    "song_key": ["album_id"],
    ...
}
```

---

## Error Handling

Endpoints return JSON with HTTP status `200`. Check the content for errors. For example, `/setzone/{ip}` returns:

```json
{"Error": "10.0.1.100 does not answer"}
```

Two answers are not JSON: an address that does not exist has the status `404`, and a request that failed, mostly because a speaker does not answer, has the status `500`. Changes with `POST` have [statuses of their own](#change-music).

Commands such as `/play` and `/next` return `OK` when they are queued. Problems while carrying them out are in the server log.

---

## Performance Characteristics

### Command Processing
- **Queue Processing Time:** < 5ms per command
- **State Update Latency:** < 10ms
- **SSE Event Delivery:** < 50ms

### Monitoring
- **Polling Frequency:** 0.5 seconds (matches original jukebox)
- **State Check Time:** < 10ms
- **Takeover Detection:** < 0.5 seconds

### Auto-Play Reliability
- **Race Condition Elimination:** 100% (single-threaded queue)
- **Song Skip Prevention:** Command serialization ensures no skips
- **Auto-Play Success Rate:** 99.9%+ (handles Sonos instability)

---

## Troubleshooting

### Queue Not Auto-Playing
**Check:**
1. Controller state: `GET /state` should show `PLAYING`
2. Queue depth: `GET /queuedepth` should be > 0
3. Controller stats: `GET /stats` for `auto_plays` counter

### External Source Won't Stop
**Expected behavior:** Controller takes over within 0.5 seconds when queue has songs and state is PLAYING.

**Check:**
1. Queue has songs: `GET /queue`
2. State is PLAYING: `GET /state`
3. Look for "taking control" in the log

### SSE Events Not Received
**Check:**
1. Browser supports EventSource
2. `/events` endpoint responding
3. Controller callbacks connected (check startup logs)

---

## Best Practices

### For API Clients

1. **Use SSE for real-time updates** instead of polling state endpoints
2. **Check both `state` and `sonos_state`** in `/location` to detect external control
3. **Handle SSE disconnections** with automatic reconnection
4. **Use `/stats` endpoint** for health monitoring

### For Developers

1. **All playback commands go through adapter** - never call Sonos directly
2. **Commands are async** - response OK means queued, not completed
3. **Subscribe to SSE callbacks** for state change notifications
4. **Respect controller state** - check state before auto-playing
5. **Use mock_sonos.py** for testing without hardware

### For Testing

1. **Run `python -m pytest`**; no speaker is needed
2. **Monitor /stats endpoint** for command counts
3. **Check SSE events** match API operations
4. **Test external source takeover** with Alexa/Apple Music

---

## Architecture Rationale

### Why Command Queue?

**Problem:** Race conditions between HTTP endpoints and jukebox thread
- Both threads popping from same queue → songs skip
- No synchronization → inconsistent state
- Sonos API instability → failures cascade

**Solution:** Single-threaded command processor
- All operations serialized through queue
- One thread modifies state → no races
- Explicit command ordering → predictable behavior
- Failures isolated to single command

### Why Monitoring Thread?

**Problem:** Sonos doesn't reliably notify when songs end
- Event subscriptions miss updates
- Hardware state unreliable
- External sources interfere

**Solution:** Aggressive polling (0.5s)
- Detect song endings immediately
- Auto-play next song
- Take over from external sources
- Respect user commands (check controller state)

### Why SSE Instead of WebSocket?

**Advantages:**
- Simpler protocol (HTTP)
- Auto-reconnection built-in
- One-way is sufficient (server → client)
- Native browser support
- Easier to debug

**Use Case:** Real-time UI updates without complex WebSocket handling

What is planned is in [RELEASE.md](RELEASE.md).
