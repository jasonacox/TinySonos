# TinySonos - Web Based Sonos Controller
# -*- coding: utf-8 -*-
"""
Web Based Control Panel and Jukebox for Sonos WiFi Speaker System. This provides
ability to control and play audio files from a localhost/server on a Sonos system,
including multiple audio file formats and m3u playlist.

Author: Jason A. Cox
Date: November 23, 2022
For more information see https://github.com/jasonacox/tinysonos

Description
    Server provides web based control panel on local TCP 8001 and a Sonos
    compatible media file server on TCP 54000.  

    Setup - edit defaults below or send as environmental variables
    Install - pip3 install requests soco rangehttpserver
    Run - python3 server.py
    Test - http://localhost:8001

Credits:
    * https://github.com/SoCo/SoCo
    * https://github.com/avantrec/soco-cli

"""

# Modules
import threading
import time
import logging
import io
import itertools
import json
import requests
import resource
import sys
import socket
import os
import queue
import random
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from RangeHTTPServer import RangeRequestHandler  # type: ignore
from urllib.parse import parse_qs, urlsplit
import soco # type: ignore

from src.changes import ChangeError, FileError, plain_text
from src.edits import Edits
from src.library import MAX_COVER, MUSIC, UPLOADS as UPLOAD_FOLDER, MusicFolder, URL_PREFIX
from src.pin import Pin
from src.playlists import Playlists, PlaylistError, find_m3u, list_m3u, read_m3u, song_path
from src.search import SongIndex
from src.uploads import MAX_SONG, RESERVE, Uploads

BUILD = "0.8.1"

# Defaults
APIPORT = 8001
MEDIAPORT = 54000
DEBUGMODE = False
MEDIAPATH = "/Volumes/Plex"  # Location of media files
MAXPAYLOAD = 4000            # Reject payload if above this size
PATIENCE = 60                # Seconds without data until an upload is given up
DROPPREFIX = ["/media"]      # Optional - Omit media filename prefix(es)

# Environment config
MEDIAPATH = os.getenv("MEDIAPATH", MEDIAPATH)
M3UPATH = os.getenv("M3UPATH", MEDIAPATH)
MEDIAHOST = os.getenv("MEDIAHOST", None)
# Where the albums come from: "folder" reads the music files, "plex" uses a Plex
# export, "auto" uses a Plex export if there is one
LIBRARY = os.getenv("LIBRARY", "auto").lower()
# Parse DROPPREFIX as comma-separated list
dropprefix_env = os.getenv("DROPPREFIX", ",".join(DROPPREFIX))
DROPPREFIX = [prefix.strip() for prefix in dropprefix_env.split(",") if prefix.strip()]
DEBUGMODE = os.getenv("DEBUGMODE", str(DEBUGMODE)).lower() in ("true", "1", "yes")

DATAPATH = os.getenv("DATAPATH")
PLAYLISTPATH = os.getenv("PLAYLISTPATH")    # For the playlists made in the page, otherwise in DATAPATH
UPLOADS = os.getenv("UPLOADS", "").lower() in ("true", "1", "yes", "on")    # Music can be added in the page
KEEPFREE = os.getenv("KEEPFREE")            # MB that uploads leave free on the disk
IN_CONTAINER = bool(os.getenv("TINYSONOS_CONTAINER"))  # Set by the Dockerfile
pin = Pin(os.getenv("PIN"))

def find_datapath():
    """Return a folder for what TinySonos has to remember, created if needed, or None"""
    wanted = DATAPATH
    for path in [wanted] if wanted else ["/data", os.path.expanduser("~/.tinysonos")]:
        try:
            if path != "/data" or wanted:   # The container has it
                os.makedirs(path, exist_ok=True)
            if os.access(path, os.W_OK):
                return path
        except OSError:
            pass
    if not find_datapath.warned:
        find_datapath.warned = True
        log.warning("No folder to write to, set DATAPATH. Until then, every start reads the whole music folder, and the queue is lost.")
    return None

find_datapath.warned = False

# Static Assets
web_root = os.path.join(os.path.dirname(__file__), "web")

# ContentType Map - File ext to filetype
CTMAP = {
            '': 'application/octet-stream',
            '.manifest': 'text/cache-manifest',
            '.html': 'text/html',
            '.png': 'image/png',
            '.jpg': 'image/jpg',
            '.svg':	'image/svg+xml',
            '.css':	'text/css',
            '.js':'application/x-javascript',
            '.wasm': 'application/wasm',
            '.json': 'application/json',
            '.xml': 'application/xml',
            '.mp3': 'audio/mpeg', 
            '.aac': 'audio/aac',
            '.flac': 'audio/flac',
            '.wav': 'audio/wav',
            '.aif': 'audio/aiff',
            '.aiff': 'audio/aiff',
            '.wma': 'audio/x-ms-wma',
            '.m4a': 'audio/mp4', 
            '.mp4': 'audio/mp4',
            '.ogg': 'audio/ogg',
            '.oga': 'audio/ogg',
            '.gz': 'application/gzip', 
            '.Z': 'application/octet-stream', 
            '.bz2': 'application/x-bzip2', 
            '.xz': 'application/x-xz',
        }

# Logging
log = logging.getLogger(__name__)
logging.basicConfig(format='%(levelname)s:%(message)s',level=logging.INFO)
log.setLevel(logging.INFO)

# Global Stats
serverstats = {}
serverstats['tinysonos'] = BUILD
serverstats['soco'] = soco.__version__
serverstats['gets'] = 0
serverstats['posts'] = 0
serverstats['errors'] = 0
serverstats['timeout'] = 0
serverstats['api'] = {}
serverstats['ts'] = int(time.time())         # Timestamp for Now
serverstats['start'] = int(time.time())      # Timestamp for Start 
zone = None         # Address of the speaker that was chosen. None until one is found.

# Global Song Metabase
db = {}
db_added = {}
db_albums = {}
db_artists = {}
db_songs = {}
db_songkey = {}
db_filetime = 0     # Times of the loaded files, 0 to load them again
db_lock = threading.Lock()
plex_found = False
song_index = SongIndex({})

# Global Variables
running = True

# SSE (Server-Sent Events) Support
sse_clients = []  # List of SSE client queues

# Set up Sonos
from src.discovery import NoSpeaker, discover_speakers, find_coordinator, find_zone
from src.memory import QueueMemory
from src.zone import reachable as speaker_reachable
queue_memory = QueueMemory(find_datapath, lambda: "http://%s:%d" % (MEDIAHOST, MEDIAPORT))
# The room where the music was before a restart, or else the first one that answers
last_zone = queue_memory.load().zone
sonos = find_zone(last_zone)
zone_missing = bool(last_zone) and sonos is None
sonos = sonos or find_coordinator() or NoSpeaker()
zone = sonos.ip_address
if zone is None:
    log.error("No Sonos speakers found on the network yet, looking for one - is a speaker "
              "powered on and on the same subnet as TinySonos?")

# Initialize controller architecture
from src.controller import PlaybackController
from src.adapter import ControllerAdapter

log.info("=" * 60)
log.info("CONTROLLER ARCHITECTURE")
log.info("=" * 60)

# Create controller
controller = PlaybackController(
    sonos=sonos,
    db=db,
    db_songkey=db_songkey,
    mediahost=MEDIAHOST,  # Detected below if not set
    mediaport=MEDIAPORT,
    mediapath=MEDIAPATH
)

# Create adapter for backward compatibility
adapter = ControllerAdapter(controller)

# Start controller thread
controller.start()

# Connect SSE callbacks for real-time client updates
controller.on_track_changed = lambda data: sse_broadcast('track_changed', data)
controller.on_queue_changed = lambda data: sse_broadcast('queue_changed', data)
controller.on_state_changed = lambda data: sse_broadcast('playback_state', data)
controller.on_volume_changed = lambda data: sse_broadcast('volume_changed', data)
controller.on_position_changed = lambda data: sse_broadcast('position_changed', data)

def zone_changed(speaker):
    """Another speaker leads the zone now: use it for the API as well"""
    global sonos, zone
    sonos = speaker
    zone = speaker.ip_address

controller.on_zone_changed = zone_changed

log.info("PlaybackController: Started successfully")
log.info("Adapter: Created")
log.info("SSE Callbacks: Connected to controller")
log.info("=" * 60)

# Helpful Functions

def get_static(web_root, fpath):
    """Return static file with content type"""
    if fpath.split('?')[0] == "/":
        fpath = "index.html"
    if fpath.startswith("/"):
        fpath = fpath[1:]
    fpath = fpath.split("?")[0]
    root = os.path.realpath(web_root)
    freq = os.path.realpath(os.path.join(root, fpath))
    if freq.startswith(root + os.sep) and os.path.isfile(freq):  # Nothing outside of web_root
        ext = os.path.splitext(fpath)[1]
        if ext in CTMAP:
            ftype = CTMAP[ext]
        else:
            ftype = 'text/plain'
        log.debug("MEDIA: url = {} contenttype = {}".format(fpath,ftype))
        with open(freq, 'rb') as f:
            return f.read(), ftype
    return None, None

def detect_ip_address(interval=5):
    """Return the local ip-address. Waits for the network, which can start later than TinySonos."""
    told = False
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                return s.getsockname()[0]
        except OSError as e:
            if not told:
                log.warning(f"Waiting for the network ({e}). If it has no way to the internet, set MEDIAHOST.")
                told = True
            time.sleep(interval)

def use_plex_export():
    """
    Tell where the music database comes from: True for the files of a Plex
    export, False for the music folder itself.
    """
    global plex_found
    if LIBRARY in ("plex", "folder"):
        return LIBRARY == "plex"
    # Once found, it stays the source: a network drive that is away for a
    # moment is no reason to read the whole folder
    plex_found = plex_found or os.path.isfile("%s/db.json" % MEDIAPATH)
    return plex_found

def set_library(new_db, added, albums, artists, songs, songkey):
    """ Use a new music database everywhere """
    global db, db_added, db_albums, db_artists, db_songs, db_songkey, song_index
    index = SongIndex(new_db)
    db, db_added, db_albums, db_artists, db_songs, db_songkey = new_db, added, albums, artists, songs, songkey
    song_index = index
    # These replace the previous dicts, so hand them to the controller as well
    controller.db = db
    controller.db_songkey = db_songkey
    log.info("DB Loaded: %d albums, %d songs, %d artists" % (len(db_albums), len(db_songs), len(db_artists)))

def current_albums(keys):
    """
    Yields (name, key, album) for lists of album keys by name. The library can
    be replaced at any time, so an album of the previous one can be gone.
    """
    known = db
    for name in keys:
        for key in keys[name]:
            if str(key) in known:
                yield name, key, known[str(key)]

def library_from_folder(library):
    """ The music folder has a new library """
    with db_lock:  # An export can appear at this moment
        if use_plex_export():
            return
        set_library(*library)
    sse_broadcast('library_changed', {})

def library_status():
    """ What the library is made from, and how far reading it is """
    if use_plex_export():
        return {'source': 'plex', 'scanning': False, 'done': 0, 'total': 0, 'error': '',
                'songs': len(db_songkey), 'albums': len(db)}
    return music_folder.status()

def folder_status_changed(status):
    """ Reading the music folder goes on """
    if not use_plex_export():
        sse_broadcast('library_status', status)

music_folder = MusicFolder(MEDIAPATH, find_datapath, library_from_folder, folder_status_changed,
                           lambda: edits.songs())

def load_db():
    """
    Make sure that the music database is loaded and current. A Plex export
    writes its files one after the other, so all of them are compared.
    """
    global db_filetime
    if not use_plex_export():
        music_folder.start()  # Looks for changes by itself
        return
    names = ("db", "db.added", "db.albums", "db.artists", "db.songs", "db.songkey")
    with db_lock:  # Several pages can ask at the same time
        try:
            filetime = [os.path.getmtime("%s/%s.json" % (MEDIAPATH, name)) for name in names]
            if filetime == db_filetime:
                return
            log.info("Loading song metabase")
            loaded = []
            for name in names:
                with open("%s/%s.json" % (MEDIAPATH, name)) as f:
                    loaded.append(json.load(f))
            set_library(*loaded)
        except OSError:
            log.info("Error loading song metabase data.")
            return  # Try again next time
        except Exception as e:
            # Not complete, e.g. while an export is writing it. Keep the old one until it changes.
            log.warning(f"Song metabase is not valid: {e}")
        db_filetime = filetime

def album_cover(key):
    """ Returns (image, content type) of an album, or None """
    if use_plex_export():
        try:
            with open("%s/album-art/%s.png" % (MEDIAPATH, key), 'rb') as f:
                return f.read(), 'image/png'
        except OSError:
            return None
    return music_folder.cover(key)

# Determine my Hostname
if MEDIAHOST is None:
    MEDIAHOST = detect_ip_address()
controller.mediahost = MEDIAHOST

def lasts(folder):
    """ False if a folder is only in the container, and gone after its next update """
    while IN_CONTAINER and not os.path.ismount(folder):
        if folder == os.path.dirname(folder):
            return False
        folder = os.path.dirname(folder)
    return not IN_CONTAINER or folder != os.path.dirname(folder)    # The root is a mount as well

def data_folder(what):
    """ Returns DATAPATH for what the page changes. Raises ChangeError if it would not last. """
    data = find_datapath()
    if data is None:
        raise ChangeError("TinySonos has no folder to write to. Set DATAPATH.")
    data = os.path.abspath(data)
    if not lasts(data):
        raise ChangeError("To keep %s, add -v tinysonos:%s to the docker run command." % (what, data))
    return data

def playlist_folder():
    """ Returns the folder for the playlists made in the page. Raises PlaylistError if they would not last. """
    if PLAYLISTPATH:
        # Not created: it can be a network drive that is away for a moment
        folder = os.path.abspath(PLAYLISTPATH)
        if not lasts(folder):
            raise PlaylistError("To keep playlists, PLAYLISTPATH must be in a volume of the container.")
    else:
        try:
            folder = os.path.join(data_folder("playlists"), "playlists")
        except ChangeError as e:
            raise PlaylistError(str(e))
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            pass
    if not os.access(folder, os.W_OK):
        raise PlaylistError("TinySonos can not write to its playlist folder, %s." % folder)
    return folder

playlists = Playlists(playlist_folder, MEDIAPATH, lambda: list_m3u(M3UPATH),
                      lambda: sse_broadcast('playlists_changed', {}))

def edits_folder():
    """ Returns the folder for corrections of names and covers. Raises ChangeError if there is none. """
    if use_plex_export():
        raise ChangeError("The names come from the Plex export. Change them in Plex.")
    return data_folder("corrections")

edits = Edits(edits_folder, lambda: music_folder.changed())

def check_uploads():
    """ Raises ChangeError if no music can be added now """
    if not UPLOADS:
        raise ChangeError("Adding music is switched off.")
    if use_plex_export():
        raise ChangeError("The music comes from a Plex export. Set LIBRARY=folder to add music here.")
    folder = os.path.abspath(MEDIAPATH)
    if not os.path.isdir(folder):
        raise ChangeError("The music folder is not available.")
    if not lasts(folder):
        raise ChangeError("To keep music, %s must be in a volume of the container." % folder)
    if not os.access(folder, os.W_OK):
        raise ChangeError("TinySonos can not write to the music folder. With Docker, mount it without :ro.")

def space_to_keep(text):
    """ Bytes that uploads leave free on the disk, from a setting in MB """
    if text and not re.fullmatch("[0-9]{1,9}", text):
        log.warning(f"KEEPFREE must be a number of MB, not {text!r}. Using {RESERVE // 1_000_000}.")
        text = None
    return int(text) * 1_000_000 if text else RESERVE

uploads = Uploads(music_folder, check_uploads, lambda path: edits.has(path), space_to_keep(KEEPFREE))

def music_status():
    """ What the page can do with the music, and why not """
    adding, editing = uploads.problem(), edits.problem()
    if not pin.valid:
        adding = editing = "The PIN must have 4 to 12 digits."
    return {'uploads': not adding, 'uploads_problem': adding if UPLOADS else '',
            'editing': not editing, 'editing_problem': editing,
            'folder': URL_PREFIX + UPLOAD_FOLDER + '/', 'types': MUSIC}

def album_of(data):
    """ Returns the album that a request names as {"album": key}. Raises ChangeError if there is none. """
    album = db.get(str(data.get('album')))
    if album is None or use_plex_export():
        raise ChangeError("This album is no longer there")
    return album

def tracks_of(data):
    """ Returns the songs that a request names as {"album": key} or {"song": key} """
    if 'song' not in data:
        return list(album_of(data)['tracks'].values())
    key = str(data['song'])
    album = db.get(str(db_songkey.get(key, [None])[0]), {})
    tracks = [track for track in album.get('tracks', {}).values() if track['key'] == key]
    if not tracks or use_plex_export():
        raise ChangeError("This song is no longer there")
    return tracks

def file_of(track):
    """ Path of a song in the music folder """
    return track['path'][0][len(URL_PREFIX):]

def edit_music(data):
    """ Correct the names of a song or an album. Only names that are given change. """
    names = {}
    for field in ('title', 'artist'):
        if field in data:
            if not isinstance(data[field], str):
                raise ChangeError("A name must be a text")
            names[field] = plain_text(data[field])
            if len(names[field]) > 200:
                raise ChangeError("This name is too long")
    tracks = tracks_of(data)
    if 'song' in data:
        edits.change({file_of(track): names for track in tracks})
        return {}
    album = album_of(data)

    def changes(corrected):
        # The library gets corrections a little later, so look at them and at the files
        result = {}
        for track in tracks:
            path = file_of(track)
            now, (_, song) = corrected.get(path, {}), music_folder.files.get(path, (None, None))
            artist = now.get('artist') or song and song.artist or track['artist']
            album_artist = now.get('albumartist') or song and song.albumartist or album['artist']
            result[path] = {new: names[old] for old, new in (('title', 'album'), ('artist', 'albumartist')) if old in names}
            # An album has the same artist on every song, unless it is a compilation
            if 'artist' in names and artist == album_artist:
                result[path]['artist'] = names['artist']
        return result
    edits.change(changes)
    return {}

# Changes of the music: what each request does with its JSON data
MUSIC_CHANGES = {
    '/music/check': lambda data: uploads.check(data.get('size')),
    '/music/edit': edit_music,
    '/music/nocover': lambda data: edits.change({file_of(track): {'cover': ''} for track in tracks_of(data)}) or {},
    '/music/delete': lambda data: uploads.delete([file_of(track) for track in tracks_of(data)]),
    '/music/undo': lambda data: uploads.undo(data.get('id')),
}

def set_cover(stream, length, options):
    """ Use an image as the cover of an album """
    paths = [file_of(track) for track in album_of(options)['tracks'].values()]
    data = stream.read(length)
    if len(data) != length:
        raise ChangeError("The upload was interrupted")
    edits.set_cover(paths, data)
    return {}

# Requests that send a file: its largest size, and what they do with it and the options in the address
FILES = {
    '/music/upload': (MAX_SONG, lambda stream, length, options: uploads.add(
        stream, length, options.get('name', ''), options.get('folder', ''), 'again' in options)),
    '/music/foldercover': (MAX_COVER, lambda stream, length, options: uploads.add_cover(
        stream, length, options.get('beside', ''))),
    '/music/cover': (MAX_COVER, set_cover),
}

def find_playlist(name):
    """ Returns the path of a playlist, made in the page or in M3UPATH, or None """
    return playlists.path(name) or find_m3u(M3UPATH, name)

def read_playlist(name):
    """ Returns the songs of a playlist, or None """
    path = find_playlist(name)
    try:
        return [with_current_names(song) for song in read_m3u(path, MEDIAPATH)] if path else None
    except OSError as e:
        log.warning(f"Playlist not read: {e}")
        return None

def song_for_queue(song):
    """ Add what the queue needs to a song with a path on the music server """
    return {**song, 'path': "http://%s:%d%s" % (MEDIAHOST, MEDIAPORT, requests.utils.quote(song['path'])),
            'album_art': controller.cover_url(song.get('akey'))}

def with_current_names(song):
    """ A playlist keeps the names from the time when the song was added: use those of the library """
    key = str(song.get('skey'))
    if use_plex_export() or key not in db_songkey:
        return song
    current = library_entry(key)
    if not current or current['path'] != song.get('path'):
        return song
    return {**song, **{field: current[field] for field in ('title', 'artist', 'album', 'akey')}}

def library_song(key):
    """ Returns a song of the library for the queue, or None """
    song = library_entry(key)
    return song and song_for_queue(song)

def library_entry(key):
    """ Returns a song of the library, or None """
    albumkey = db_songkey.get(key, [None])[0]
    album = db.get(str(albumkey), {})
    item = next((track for track in album.get('tracks', {}).values() if track.get('key') == key), None)
    if item is None:
        return None
    return {
        'id': item['key'], 'title': item['song'], 'artist': item['artist'], 'length': item['length'],
        'album': album['title'], 'akey': albumkey, 'skey': key,
        # One slash, or the controller does not recognize the file when Sonos asks for it
        'path': '/' + item['path'][0].lstrip('/')}

def songs_for_playlist(what):
    """ Returns the songs that a request names, as {"song": key}, {"album": key}, {"queued": qid}, {"queue": true} or {"playlist": file} """
    if not isinstance(what, dict) or len(what) != 1:
        raise PlaylistError("Nothing to add")
    kind, key = next(iter(what.items()))
    songs = []
    if kind == 'song':
        songs = [library_song(str(key))]
    elif kind == 'album' and str(key) in db:
        songs = adapter.get_album_songs(str(key))
    elif kind == 'queued':
        songs = [song for song in adapter.get_queue_copy() if song.get('qid') == key]
    elif kind == 'queue':
        songs = [adapter.get_playing_copy()] + adapter.get_queue_copy()
    elif kind == 'playlist':
        songs = read_playlist(str(key)) or []
    songs = [{**song, 'path': song_path(song['path']) if kind != 'playlist' else song['path']}
             for song in songs if song and song.get('path')]
    if not songs:
        raise PlaylistError("The queue is empty" if kind == 'queue' else "This music was not found")
    return songs

# Changes of playlists: what each request does with its JSON data
PLAYLIST_CHANGES = {
    '/playlists/new': lambda data: playlists.create(data.get('name'), songs_for_playlist(data['add']) if data.get('add') else []),
    '/playlists/add': lambda data: playlists.add(data.get('file'), songs_for_playlist(data.get('add'))),
    '/playlists/rename': lambda data: playlists.rename(data.get('file'), data.get('name')),
    '/playlists/delete': lambda data: playlists.delete(data.get('file')),
    '/playlists/remove': lambda data: playlists.remove(data.get('file'), data.get('rev'), data.get('index')),
    '/playlists/move': lambda data: playlists.move(data.get('file'), data.get('rev'), data.get('index'), data.get('to')),
    '/playlists/undo': lambda data: playlists.undo(data.get('id')),
}


# GET requests
#
# Each address has a function. What it returns is sent as JSON, or it returns
# an Answer. Those of an address that ends with / get the rest of the address.

GET, GET_BELOW, GET_ADDING = {}, {}, {}

def get(address):
    """Answer requests for this address, or for everything below it if it ends with /"""
    def register(action):
        (GET_BELOW if address.endswith('/') else GET)[address] = action
        return action
    return register

def get_adding(address):
    """The same for an address that adds music. It also gets when: 'now', 'next' or None for the end of the queue."""
    def register(action):
        GET_ADDING[address] = action
        return action
    return register

class Answer:
    """Something else than JSON with status 200"""
    def __init__(self, content, content_type, status=200, cache=None):
        self.content, self.content_type, self.status, self.cache = content, content_type, status, cache

OK = {"Response": "OK"}
BAD_VOLUME = {"Error": "The volume must be a number, up, down or mute"}
NOT_FOUND = Answer(b'404 Error', 'text/plain', 404)

def answer_get(address):
    """Returns what to send for a GET request"""
    cover = re.match(r'/album-art/(\d+)\.png$', address)
    if cover:
        # Album covers, also from the media server. The web page reads their
        # colors, which browsers only allow for images from its own server.
        content, content_type = album_cover(cover.group(1)) or (b'', 'image/png')
        return Answer(content, content_type, cache='max-age=86400' if content else 'no-store')
    # Paths that add music can end with ?when=now or ?when=next
    option = re.search(r'\?when=(now|next)$', address)
    path = address[:option.start()] if option else address
    if path in GET:
        return GET[path]()
    for start, action in GET_BELOW.items():
        if path.startswith(start):
            return action(path[len(start):])
    for start, action in GET_ADDING.items():
        if path.startswith(start):
            return action(path[len(start):], option and option.group(1))
    # First check to see if song metabase has changed and load
    load_db()
    content, content_type = get_static(web_root, address)
    # New page after an update
    return Answer(content, content_type, cache='no-cache') if content else NOT_FOUND

# What is playing

def leader():
    """The speaker that leads the zone now. The controller only follows changes while it plays."""
    return sonos if zone is None else soco.SoCo(zone).group.coordinator

@get('/current')
def current_track():
    """What the speaker is playing, also if it is not from TinySonos"""
    try:
        speaker = leader()
        track = speaker.get_current_track_info().copy()
        track['state'] = speaker.get_current_transport_info()['current_transport_state']
        return track
    except Exception as e:
        if zone is not None:
            log.warning(f"Timeout getting current track info: {e}")
        return {"title": "", "artist": "", "album": "", "position": "0:00:00", "duration": "0:00:00", "state": "STOPPED"}

@get('/location')
def location():
    """The same, with the state of the controller"""
    speaker = leader()
    track = speaker.get_current_track_info()
    track['sonos_state'] = speaker.get_current_transport_info()['current_transport_state']
    full_state = adapter.get_full_state()
    track['state'] = full_state['state']
    # Use controller's album_art if we're managing playback
    # Otherwise keep Sonos's album_art (for external sources like Alexa, Apple Music)
    if full_state['playing'] and 'album_art' in full_state['playing']:
        track['album_art'] = full_state['playing']['album_art']
    return track

@get('/state')
def playback_state():
    full_state = adapter.get_full_state()
    return {
        'state': full_state['state'],
        'zone': zone,
        'repeat': full_state['repeat'],
        'shuffle': full_state['shuffle'],
        'volume': None if zone is None else sonos.group.volume,
        'waiting': controller.waits_for_speaker()
    }

@get('/playing')
def current_song():
    return adapter.get_playing_copy()

@get('/queuedepth')
def queue_depth():
    return {"queuedepth": len(adapter.get_queue_copy())}

@get('/stats')
def stats():
    serverstats['ts'] = int(time.time())
    serverstats['mem'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    serverstats['controller'] = controller.get_stats()
    return serverstats

# Playback. The controller carries these out one after the other.

def get_command(address, name):
    """An address that only sends a command to the controller"""
    @get(address)
    def send():
        getattr(adapter, name)()
        return OK

get_command('/play', 'enqueue_play')
get_command('/pause', 'enqueue_pause')
get_command('/stop', 'enqueue_stop')
get_command('/next', 'enqueue_next')
get_command('/prev', 'enqueue_prev')
get_command('/volumeup', 'enqueue_volume_up')
get_command('/volumedown', 'enqueue_volume_down')
get_command('/toggle/repeat', 'enqueue_toggle_repeat')
get_command('/toggle/shuffle', 'enqueue_toggle_shuffle')
get_command('/queue/clear', 'enqueue_clear_queue')
get_command('/queue/undo', 'enqueue_queue_undo')

@get('/seek/')
def seek(wanted):
    """Go to a position in the current song, in seconds"""
    match = re.match(r'(\d{1,6})(?:/(\d+))?$', wanted)
    if not match:
        return {"Error": "The position must be a number of seconds"}
    adapter.enqueue_seek(int(match.group(1)), int(match.group(2)) if match.group(2) else None)
    return OK

@get('/volume/')
def set_volume(wanted):
    level = wanted.split('/')[0]
    if level == "up":
        adapter.enqueue_volume_up()
    elif level == "down":
        adapter.enqueue_volume_down()
    elif level == "mute":
        adapter.enqueue_set_volume(0)
    elif level.isdigit():
        adapter.enqueue_set_volume(int(level))
    else:
        return BAD_VOLUME
    return OK

@get('/disconnect')
def disconnect():
    """Disconnect from external music sources by stopping and clearing the queue of the speaker"""
    try:
        speaker = leader()
        speaker.stop()
        speaker.clear_queue()
    except Exception as e:
        log.debug(f"Disconnect: {e}")
    return OK

# The queue

@get('/queue')
def show_queue():
    return adapter.get_queue_copy()

@get('/queue/undo/')
def undo_removal(qid):
    if not re.match(r'\d+$', qid):
        return NOT_FOUND
    adapter.enqueue_queue_undo(int(qid))
    return OK

def edit_queue(match, edit):
    """Edit one song of the queue, named by its qid"""
    qid = int(match.group(1)) if match else None
    if qid is None or not any(song.get('qid') == qid for song in adapter.get_queue_copy()):
        return {"Error": "This song is not in the queue"}
    edit(qid)
    return OK

@get('/queue/remove/')
def remove_from_queue(qid):
    return edit_queue(re.match(r'(\d+)$', qid), adapter.enqueue_queue_remove)

@get('/queue/play/')
def play_from_queue(qid):
    return edit_queue(re.match(r'(\d+)$', qid), adapter.enqueue_queue_play)

@get('/queue/move/')
def move_in_queue(wanted):
    match = re.match(r'(\d+)/(\d+)$', wanted)
    return edit_queue(match, lambda qid: adapter.enqueue_queue_move(qid, int(match.group(2))))

# Adding music

@get_adding('/playlist/')
def add_playlist(file, when):
    songs = read_playlist(requests.utils.unquote(file))
    if songs is None:
        return {"Error": "Playlist not found"}
    if adapter.shuffle:
        random.shuffle(songs)
    adapter.enqueue_add_songs([song_for_queue(song) for song in songs], when)
    return {"Response": "Added {} Songs".format(len(songs))}

@get_adding('/addsong/')
def add_song(key, when):
    song = library_song(key)
    if song is None:
        return {"Error": f"Song {key} not found"}
    adapter.enqueue_add_songs([song], when)
    return {"Response": "Added 1 Song"}

@get_adding('/playfile/')
def add_file(path, when):
    """Add a file of the media server, by its path"""
    adapter.enqueue_add_songs([{'path': "http://%s:%d/%s" % (MEDIAHOST, MEDIAPORT, path)}], when)
    return {"Response": "Added 1 Song"}

@get_adding('/albumadd/')
def add_album(key, when):
    found = album(key)
    if found is None:
        return None
    adapter.enqueue_add_album(key, when)
    return {"Response": "Added %d Songs" % len(found["tracks"])}

# Speakers

@get('/speakers')
def speakers():
    """All speakers by name, and which of them play our music"""
    members = [] if zone is None else soco.SoCo(zone).group.members
    found = {}
    for speaker in discover_speakers():
        found[speaker.player_name] = {
            "ip": speaker.ip_address,
            "coordinator": speaker.group.coordinator == speaker,
            "state": speaker in members,
            "volume": speaker.volume,
        }
    return found

@get('/speaker_join/')
def join_speaker(ip):
    """Add a speaker to the zone"""
    if zone is None:
        return set_zone(ip)     # The first one
    try:
        coordinator, speaker = leader(), soco.SoCo(ip)
        if speaker.ip_address != coordinator.ip_address:    # It can not join itself
            speaker.join(coordinator)
        log.info(f"Speaker {speaker.player_name} joined the group of {coordinator.player_name}")
        return {"Response": f"Speaker {speaker.player_name} joined group"}
    except Exception as e:
        log.exception(f"Error joining speaker {ip}")
        return {"Response": f"Error: {e}"}

@get('/speaker_unjoin/')
def unjoin_speaker(ip):
    """Remove a speaker from its group"""
    try:
        speaker = soco.SoCo(ip)
        speaker.unjoin()
        log.info(f"Speaker {speaker.player_name} left its group")
        return {"Response": f"Speaker {speaker.player_name} left group"}
    except Exception as e:
        log.exception(f"Error removing speaker {ip} from its group")
        return {"Response": f"Error: {e}"}

@get('/speaker_vol/')
def set_speaker_volume(wanted):
    """Set the volume of one speaker"""
    ip, level = wanted.split('/')
    speaker = soco.SoCo(ip)
    if level == "up":
        speaker.volume += 1
    elif level == "down":
        speaker.volume -= 1
    elif level == "mute":
        speaker.volume = 0
    elif level.isdigit():
        speaker.volume = int(level)
    else:
        return BAD_VOLUME
    return OK

@get('/setzone/')
def set_zone(ip):
    """Play on another speaker and its group. The controller moves the music."""
    global zone, sonos
    try:
        speaker = soco.SoCo(ip)
        if not speaker_reachable(speaker):
            raise ConnectionError(f"{ip} does not answer")
        sonos, zone = speaker.group.coordinator, ip
        adapter.enqueue_switch_zone(zone)
        log.info(f"Switched coordinator to {zone} ({sonos.player_name})")
        return {"Response": "OK", "coordinator": zone, "name": sonos.player_name}
    except Exception as e:
        log.error(f"Failed to switch to zone {ip}: {e}")
        return {"Error": str(e)}

@get('/rescan')
def rescan():
    """Look for speakers again. The zone only changes if it no longer answers."""
    global zone, sonos
    if zone is None:
        look_for_first_speaker()
    elif not speaker_reachable(sonos):
        coordinator = find_coordinator()
        if coordinator is not None:
            sonos, zone = coordinator, coordinator.ip_address
            adapter.enqueue_switch_zone(zone)
    return {"Response": "OK", "zone": zone}

@get('/sonos')
def sonos_ids():
    return {'household_id': sonos.household_id, 'uid': sonos.uid}

# Playlists

@get('/listm3u')
@get('/playlists')
def playlist_names():
    return sorted(set(playlists.names() + list_m3u(M3UPATH)))

@get('/playlists/status')
def playlist_status():
    """All playlists, and whether they can be changed"""
    own = set(playlists.files())
    problem = playlists.problem() if pin.valid else "The PIN must have 4 to 12 digits."
    return {"playlists": [{"file": file, "editable": file in own and not problem} for file in playlist_names()],
            "editing": not problem, "problem": problem, "pin": pin.needed}

@get('/playlists/show/')
def show_playlist(file):
    """One playlist, with what the page needs to change it"""
    file = requests.utils.unquote(file)
    try:
        if file in playlists.files():
            shown = {**playlists.read(file), "editable": pin.valid}
        else:
            path = find_playlist(file)
            if not path:
                return {"Error": "Playlist not found"}
            shown = {"songs": read_m3u(path, MEDIAPATH), "editable": False}
    except (PlaylistError, OSError) as e:
        log.warning(f"Playlist not read: {e}")
        return {"Error": "The playlist could not be read"}
    shown["songs"] = [with_current_names(song) for song in shown["songs"]]
    for song in shown["songs"]:
        song["known"] = str(song["skey"]) in db_songkey
    return shown

@get('/showplaylist/')
def playlist_songs(file):
    songs = read_playlist(requests.utils.unquote(file))
    return {"Error": "Playlist not found"} if songs is None else songs

# The library

@get('/albumlist/')
def album_list(start):
    """Albums whose title starts like this"""
    load_db()  # Pages stay open for days: notice new album data
    return [{"key": key, **{field: album[field] for field in ("title", "thumbfile", "artist", "added")},
             "tracks": len(album["tracks"])}
            for title, key, album in current_albums(db_albums) if title.lower().startswith(start.lower())]

@get('/search/')
def search(wanted):
    """Find songs by title and artist"""
    load_db()
    songs, total = song_index.search(requests.utils.unquote(wanted))
    return {"songs": songs, "total": total}

@get('/album/')
def album(key):
    return db.get(key) if key.isdigit() else None

def with_song_count(albums):
    return [{**album, "key": key, "songs": len(album["tracks"])} for _, key, album in albums]

@get('/albums/recent')
def recent_albums():
    """The last 50 albums that were added"""
    return with_song_count(itertools.islice(current_albums({when: [key] for when, key in db_added.items()}), 50))

@get('/albums/all')
def all_albums():
    return with_song_count(current_albums(db_albums))

@get('/db')
def whole_library():
    return db

@get('/library')
def show_library_status():
    return library_status()

@get('/music/status')
def show_music_status():
    return {**music_status(), "pin": pin.needed}

@get('/loaddb')
def reload_library():
    global db_filetime
    db_filetime = 0
    load_db()
    music_folder.rescan()  # In its own time; the event library_changed tells when it is done
    return {"Response": "DB Loaded: %d albums, %d songs, %d artists" % (len(db_albums), len(db_songs), len(db_artists))}


# Handlers

class ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True

## MEDIA Server Handler

class mediahandler(RangeRequestHandler):
    def __init__(self, *args, **kwargs):
        self.extensions_map = CTMAP
        super().__init__(*args, directory=MEDIAPATH, **kwargs)

    def log_message(self, format, *args):
        if DEBUGMODE:
            sys.stderr.write("%s - - [%s] %s\n" %
                         (self.address_string(),
                          self.log_date_time_string(),
                          format%args))
        else:
            pass

    def address_string(self):
        # replace function to avoid lookup delays
        host, hostport = self.client_address[:2]
        return host

    def send_head(self):
        # GET and HEAD: the controller needs to know which files Sonos asks for
        controller.note_media_request(self.requested_path)
        wanted = re.match(r'/album-art/(\d+)\.png$', self.path)
        cover = album_cover(wanted.group(1)) if wanted and not use_plex_export() else None
        if cover:
            self.range = None
            self.send_response(200)
            self.send_header('Content-Type', cover[1])
            self.send_header('Content-Length', str(len(cover[0])))
            self.end_headers()
            return io.BytesIO(cover[0])
        return super().send_head()

    def do_HEAD(self):
        self.requested_path = self.path
        self.drop_prefix()
        super().do_HEAD()

    def do_GET(self):
        log.debug("GET - Path = {}".format(self.path))
        self.requested_path = self.path
        self.drop_prefix()
        try:
            super().do_GET()
        except Exception as e:
            # It's normal to hit some exceptions with Sonos
            log.debug("Exception ignored: {}".format(e))

    def drop_prefix(self):
        if self.path.startswith(URL_PREFIX):
            # From the library of the music folder: exactly this file
            path = self.path[len(URL_PREFIX) - 1:]
            if os.path.exists(self.translate_path(path)):
                self.path = path
                return
        # Remove any matching prefix from DROPPREFIX array
        original_path = self.path
        for prefix in DROPPREFIX:
            if self.path.startswith(prefix):
                self.path = self.path[len(prefix):]
                break
        if original_path != self.path:
            log.debug("    - converted Path = {}".format(self.path))

## API Server Handler

class Body:
    """The body of a request, which ends where the browser said"""
    def __init__(self, stream, length):
        self.stream, self.left = stream, length

    def read(self, size):
        data = self.stream.read(min(size, self.left))
        self.left -= len(data)
        return data

    def skip(self):
        """Read the rest"""
        try:
            while self.left and self.read(1 << 18):
                pass
        except OSError:
            pass

class apihandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        if DEBUGMODE:
            sys.stderr.write("%s - - [%s] %s\n" %
                         (self.address_string(),
                          self.log_date_time_string(),
                          format%args))
        else:
            pass

    def address_string(self):
        # replace function to avoid lookup delays
        host, hostport = self.client_address[:2]
        return host
    
    def handle(self):
        """Handle multiple requests if necessary, suppressing connection reset errors."""
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError) as e:
            # Normal during browser refresh - log at debug level only
            log.debug(f"Connection closed by client: {e}")
        except Exception as e:
            # Log other exceptions normally
            log.error(f"Error handling request: {e}")

    def do_POST(self):
        """Change playlists and music. Everything that changes files is a POST request, with JSON or a file."""
        serverstats['posts'] += 1
        address = urlsplit(self.path)
        status, answer = self.receive(address) if address.path in FILES else self.change()
        if "Error" in answer:
            serverstats['errors'] += 1
        payload = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header('Content-type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def change(self):
        """Carry out a POST request; returns (status, answer)"""
        length = self.headers.get('Content-Length', '')
        if not re.fullmatch('[0-9]{1,9}', length) or int(length) > MAXPAYLOAD:
            return 413, {"Error": "The request is too large or has no length"}
        body = self.rfile.read(int(length))
        # Other websites can not send JSON here, because browsers ask first
        if self.headers.get_content_type() != 'application/json':
            return 415, {"Error": "The request must be JSON"}
        action = PLAYLIST_CHANGES.get(self.path) or MUSIC_CHANGES.get(self.path)
        if action is None:
            return 404, {"Error": "Not found"}
        refused = pin.refuse(self.headers.get('X-TinySonos-PIN'), self.client_address[0])
        if refused:
            return 403, {"Error": refused, "pin": True}
        try:
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return 400, {"Error": "The request is not valid"}
        return self.answer(lambda: action(data))

    def answer(self, action):
        """Carry out a change; returns (status, answer)"""
        try:
            return 200, {"Response": "OK", **action()}
        except FileError as e:
            return 409, {"Error": str(e), "file": True}
        except ChangeError as e:
            return 409, {"Error": str(e)}
        except Exception as e:
            log.error(f"Error in {self.path}: {type(e).__name__} {e}")
            return 500, {"Error": "This could not be changed"}

    def receive(self, address):
        """Receive a file with a POST request; returns (status, answer)"""
        limit, action = FILES[address.path]
        length = self.headers.get('Content-Length', '')
        if not re.fullmatch('[0-9]{1,12}', length) or int(length) > limit:
            return 413, {"Error": "This file is too large", "file": True}
        self.connection.settimeout(PATIENCE)    # A device that is gone must not keep this waiting
        body = Body(self.rfile, int(length))
        # Other websites can not send this type, because browsers ask first
        if self.headers.get('Content-Type') != 'application/octet-stream':
            result = 415, {"Error": "The request must be a file"}
        else:
            refused = pin.refuse(self.headers.get('X-TinySonos-PIN'), self.client_address[0])
            options = {name: values[0] for name, values in parse_qs(address.query).items()}
            result = (403, {"Error": refused, "pin": True}) if refused else \
                self.answer(lambda: action(body, int(length), options))
        body.skip()     # Otherwise the browser does not get to see the answer
        return result

    def do_GET(self):
        if self.path == '/events':
            return self.stream_events()
        try:
            answer = answer_get(self.path)
        except Exception as e:      # Mostly a speaker that does not answer
            log.warning(f"Error in {self.path}: {type(e).__name__} {e}")
            answer = Answer(b'500 Error', 'text/plain', 500)
        if not isinstance(answer, Answer):
            failed = isinstance(answer, dict) and ("Error" in answer or str(answer.get("Response")).startswith("Error"))
            answer = Answer(json.dumps(answer).encode(), 'application/json')
        else:
            failed = answer.status != 200
        serverstats['gets'] += 1
        if failed:
            serverstats['errors'] += 1
        try:
            self.send_response(answer.status)
            self.send_header('Content-type', answer.content_type)
            self.send_header('Content-Length', str(len(answer.content)))
            if answer.cache:
                self.send_header('Cache-Control', answer.cache)
            self.end_headers()
            self.wfile.write(answer.content)
        except OSError as e:
            log.debug(f"Error sending the answer: {e}")

    def stream_events(self):
        """Server-Sent Events for real-time updates of the page"""
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'keep-alive')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.end_headers()
        events = queue.Queue()
        sse_clients.append(events)
        log.info(f"SSE: New client connected, total clients: {len(sse_clients)}")
        try:
            self.wfile.write(b'event: connected\ndata: {"status": "connected"}\n\n')
            self.wfile.flush()
            while running:
                try:
                    event = events.get(timeout=1.0)
                    self.wfile.write(f'event: {event["type"]}\ndata: {json.dumps(event["data"])}\n\n'.encode('utf-8'))
                except queue.Empty:
                    self.wfile.write(b': keepalive\n\n')    # Also shows whether the page is still there
                self.wfile.flush()
        except OSError:
            log.info("SSE: Client disconnected")
        finally:
            sse_clients.remove(events)
            log.info(f"SSE: Client removed, remaining clients: {len(sse_clients)}")

def restore_queue():
    """ Go on with the queue of the last run, and keep it from now on """
    data = find_datapath()
    if data and not lasts(os.path.abspath(data)):
        log.info("To keep the queue when the container is replaced, add -v tinysonos:%s to the docker run command." % data)
    controller.restore(queue_memory.load(), queue_memory, missing=zone_missing)
    queue_memory.start()
    if last_zone or controller.needs_speaker():
        threading.Thread(target=look_for_speakers, name="LookForSpeakers", daemon=True).start()

def has_leader(speaker):
    """ True if the speaker that led the room in the last run is in this group """
    return any(member.uid == last_zone[0] for member in speaker.group.members)

def look_for_first_speaker():
    """ Nothing answered yet: use the room of the last run, or else any other. The controller decides. """
    found = find_zone(last_zone)
    if found:
        controller.zone_found(found)
    else:
        found = find_coordinator()
        if found:
            controller.speaker_found(found)

def look_for_speakers(patience=600, interval=15):
    """
    Return to the room of the last run if its speakers start later than
    TinySonos, e.g. after a power cut. Any of them will do at first. If there
    is no speaker at all, look for as long as it takes.
    """
    try:    # In this thread, because it can ask the speaker, and the page must not wait for that
        if last_zone and not zone_missing and has_leader(sonos):
            return
    except Exception as e:
        log.debug(f"Error looking at the speakers of the last run: {e}")
    if last_zone:
        log.info("Not all speakers of the last run answer yet, looking for them")
    until = time.monotonic() + patience
    while controller.needs_speaker() or time.monotonic() < until:
        time.sleep(interval)
        try:
            if controller.needs_speaker():
                until = time.monotonic() + patience     # The others need time from when the first one is there
                look_for_first_speaker()
                continue
            if not controller.looks_for_zone():
                return
            found = find_zone(last_zone)
            if found:
                controller.zone_found(found)
                if has_leader(found):
                    return
        except Exception as e:
            log.debug(f"Error looking for speakers: {e}")

# Threads

def sse_broadcast(event_type, data):
    """Send event to all connected SSE clients"""
    if not sse_clients:
        return
    
    event = {
        'type': event_type,
        'data': data
    }
    
    # Send to all clients
    for client_queue in sse_clients:
        try:
            client_queue.put_nowait(event)
        except queue.Full:
            log.warning("SSE: Client queue full, skipping event")

def api(port):
    """
    API Server - Thread to listen for commands on port 
    """
    log.info("Started API server thread on %d", port)

    with ThreadingHTTPServer(('', port), apihandler) as server:
        try:
            while running:
                server.handle_request()
        except Exception as e:
            log.error(f"API server stopped: {e}")
    log.info('api Exit')

def media(port):
    """
    Media Server - Thread to listen for requests 
    """
    log.info("Started Media server thread on %d", port)

    with ThreadingHTTPServer(('', port), mediahandler) as server:
        try:
            while running:
                server.handle_request()
        except Exception as e:
            log.error(f"Media server stopped: {e}")
    log.info('media Exit')

# MAIN Thread
if __name__ == "__main__":
    # creating thread
    apiServer = threading.Thread(target=api, args=(APIPORT,))
    mediaServer = threading.Thread(target=media, args=(MEDIAPORT,))
    
    log.info("Controller Mode: Jukebox handled by PlaybackController")
    
    log.info(
        "TinySonos [v%s - SoCo %s] - Web Based Sonos Controller and Jukebox"
        % (BUILD, soco.__version__)
    )

    # try to load metabase
    load_db()

    # start threads. The queue comes before anyone can ask for it, or add to it.
    mediaServer.start()
    restore_queue()
    apiServer.start()

    log.info(" - API Endpoint on http://%s:%d" % (MEDIAHOST, APIPORT))
    log.info(" - Media Endpoint on http://%s:%d" % (MEDIAHOST, MEDIAPORT))
    log.info(" - SSE Events on http://%s:%d/events" % (MEDIAHOST, APIPORT))

    try:
        while(True):
            time.sleep(2)
    except (KeyboardInterrupt, SystemExit):
        running = False
        queue_memory.stop()
        # Close down threads
        requests.get("http://%s:%d/stopthread" % (MEDIAHOST, APIPORT))
        requests.get("http://%s:%d/stopthread" % (MEDIAHOST, MEDIAPORT))
        log.info("End")

    # threads completely executed
    log.info("Done!")
