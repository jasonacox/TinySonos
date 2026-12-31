# TinySonos

[![Tests](https://github.com/jasonacox/TinySonos/actions/workflows/tests.yml/badge.svg)](https://github.com/jasonacox/TinySonos/actions/workflows/tests.yml)
[![Docker](https://img.shields.io/docker/pulls/jasonacox/tinysonos)](https://hub.docker.com/r/jasonacox/tinysonos)
[![License](https://img.shields.io/github/license/jasonacox/TinySonos)](LICENSE)

A jukebox for your [Sonos](https://www.sonos.com/) speakers. TinySonos plays the music files you own, and you control it from any browser in the house: a tablet on the wall, a kitchen touch screen, a phone or a computer. No cloud and no account.

<img width="800" alt="TinySonos on a tablet: the current song with its cover and controls on the left, playlists and albums on the right" src="docs/touch-ui.jpg">

## Quick Start

You need Sonos speakers and a computer on the same network that runs Docker.

```bash
docker run -d \
  --name tinysonos \
  --network host \
  --restart unless-stopped \
  --user "$(id -u)" \
  -v tinysonos-music:/media \
  -v tinysonos:/data \
  -e MEDIAPATH=/media \
  -e UPLOADS=True \
  jasonacox/tinysonos
```

Then open `http://<computer>:8001` on any device, choose **Add music**, and play it. Your music is kept in the Docker volume `tinysonos-music`, your playlists in `tinysonos`.

**You have a music folder already?** Use its path instead of `tinysonos-music`, for example `-v /home/me/music:/media`. TinySonos finds the songs in it and never changes these files. If you only want to play them, use `-v /home/me/music:/media:ro` and leave out `UPLOADS`.

Host networking lets TinySonos find the speakers. It works on Linux. On macOS and Windows, [run it with Python](#run-with-python) instead.

**Update:** `docker pull jasonacox/tinysonos`, then `docker rm -f tinysonos`, then the command above again. Your music, your playlists and the queue stay, and the music goes on where it was.

**Keep it at home:** the page has no login, so do not make its ports reachable from the internet.

## Features

- **Music that keeps going:** the next song starts as soon as one ends. If a speaker drops off the WiFi, the others play on and it is added again when it returns.
- **Made for touch:** large controls for tablets and kitchen screens, colors from the album cover, and a wall view with a clock.
- **Just your files:** add songs and whole albums from any device, or point it at a folder with music. No Plex or other program is needed.
- **Playlists and albums:** make playlists on the screen, play your M3U files, or browse albums with cover art. The search finds songs, albums, artists and playlists.
- **Your queue:** play something now, next or later, remove and move songs, and undo it. It is still there after a restart or an update.
- **Rooms:** group speakers, set the volume for each one, and move the music to another room.
- **Plays well with others:** pausing from the Sonos app or Alexa is respected, and speakers you move to another group are left alone.
- **Live updates:** every open screen shows the same song, queue and volume.
- **Simple API:** control everything with plain web requests. See [API.md](API.md).

When songs are queued and TinySonos is playing, it takes over from other sources, such as Apple Music, on its speakers. Press Pause or Stop to use the speakers for something else.

## On a Tablet or Kitchen Screen

Open `http://<computer>:8001` in its browser. On an iPad, tap **Share**, then **Add to Home Screen**, to open TinySonos full screen like an app. The screen button at the top shows the wall view:

<img width="500" alt="Wall view: a large album cover, the time, and the name of the song" src="docs/wall-view.jpg">

If you prefer the previous page, open the menu at the top and choose **Classic page**.

## Your Music

### Add Music

With `UPLOADS=True`, **Add music** sends songs or whole folders from a phone, tablet or computer. On a computer you can also drop them on the page. Songs that are there already are skipped.

- **Where they are:** in the folder `TinySonos` inside of your music folder. TinySonos never writes anywhere else in it, and leaves at least 500 MB free on the disk. For a small disk, set `KEEPFREE` to a lower number.
- **Correct names and covers:** open an album or a song and choose **Edit**. This works for all your music and never changes the files: corrections are kept in the `tinysonos` volume.
- **Delete:** also in **Edit**, only for music in that `TinySonos` folder, also if you put it there yourself. You can undo it at once. After that, the files stay in `TinySonos/.deleted` for at least 30 days.
- **Who can do this:** anyone who can open the page, unless you set a [PIN](#playlists).

### Music Folder

TinySonos reads the music folder when it starts and looks for changes every 30 minutes. To see new music at once, open the menu at the top and choose **Look for new music**.

- **Files:** MP3, M4A, AAC, FLAC, OGG/OGA, WAV, AIFF/AIF and WMA. Which ones play depends on your Sonos speakers.
- **Albums:** songs with the same album and album artist belong together. Without an album artist, or without tags, they are grouped by folder. Folders like `CD 1` and `Disc 2 - Live` become one album. Two folders that both have a track 1 stay two albums, even if they have the same name.
- **Covers:** an image called `cover`, `folder`, `front`, `album` or `albumart` in the folder of the album, ending in `.jpg`, `.jpeg` or `.png` (upper or lower case), or the cover inside of the files.
- **Large collections:** the first time can take a while. The page shows how far it is, and music appears as it is found. What was read is kept in the `tinysonos` volume, so the next start is quick.

### Plex

If the music folder has an [export of your Plex library](tools/README.md), TinySonos uses that instead of reading the files. Music can then not be added or corrected in the page. Set `LIBRARY=folder` to read the files anyway.

## Playlists

Choose **New playlist**, or **Add to playlist** on any song, album or playlist. **Save as playlist** above the queue keeps what is playing now. Tap a song in a playlist to move or remove it.

- **Where they are:** in the `tinysonos` volume, so your music folder can stay read-only. They are normal M3U files. To keep them somewhere else, for example for other programs, set `PLAYLISTPATH` to an existing folder that TinySonos may write to.
- **Files from other programs:** put `.m3u` or `.m3u8` files in the `M3UPATH` folder. iTunes, VLC, Plex and others can export them. TinySonos plays them and never changes them. To edit one, add it to a new playlist.
- **PIN:** anyone who can open the page can change the playlists and the music. Set `PIN` to 4 to 12 digits to ask for it before changes. Playing music never needs it. It keeps children and guests from changing things by accident, but it is not strong protection: it is sent unencrypted in your network.

Files from other programs contain the paths of your songs as that program saw them. `DROPPREFIX` removes the part that does not match. For example, `/volume1/music/song.mp3` needs `DROPPREFIX=/volume1/music` if your music folder is `/volume1/music`. Paths that are relative to the playlist need nothing.

## Settings

Set these as environment variables.

| Variable | Default | Meaning |
|----------|---------|---------|
| `MEDIAPATH` | `/Volumes/Plex` | Folder with your music |
| `M3UPATH` | same as `MEDIAPATH` | Folder with playlists from other programs |
| `PLAYLISTPATH` | `playlists` in `DATAPATH` | Folder for the playlists made in the page |
| `UPLOADS` | `False` | `True` allows adding music in the page. The music folder must not be read-only. |
| `KEEPFREE` | `500` | Space in MB that uploads leave free on the disk |
| `PIN` | none | 4 to 12 digits that are needed to change playlists and music |
| `DROPPREFIX` | `/media` | Start of the paths to remove, separated by commas |
| `MEDIAHOST` | detected | Address that the speakers use to get the music from this computer |
| `LIBRARY` | `auto` | `folder` reads the music files, `plex` uses a Plex export, `auto` uses an export if there is one |
| `DATAPATH` | `/data` in Docker, otherwise `~/.tinysonos` | Folder where TinySonos keeps what it read, playlists, corrections, and the queue |
| `DEBUGMODE` | `False` | `True` logs every web request |

| Port | Used for |
|------|----------|
| `8001` | Web page and API |
| `54000` | Music files, requested by the speakers |

## Run with Python

Python 3.10 and 3.13 are tested.

```bash
git clone https://github.com/jasonacox/TinySonos.git
cd TinySonos
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

export MEDIAPATH="/path/to/music"
export UPLOADS=True     # Leave this out if no music is to be added in the page
python3 server.py
```

## Troubleshooting

| Problem | Try this |
|---------|----------|
| The music does not go on after a restart | The queue is there, press Play. Music only goes on by itself within 10 minutes, in the same room, and if the speakers are not paused and play nothing else. It never does after the computer itself was restarted, for example after a power cut. On Windows, it always waits for Play. |
| The queue is empty after an update | With Docker, add `-v tinysonos:/data`. |
| An old queue comes back after every restart | Look at `docker logs tinysonos`. If the queue could not be saved, its files may belong to another user, for example if `--user` was added later. Remove them from the `tinysonos` volume: `docker exec -u 0 tinysonos sh -c 'rm -f /data/queue.json* /data/playback.json*'`. |
| The page does not open | Look at `docker logs tinysonos`. If it waits for a network that has no internet, set `MEDIAHOST` to this computer's address. With Docker, use `--network host` on Linux. |
| The page says that the speakers are not answering | Check that a speaker has power. TinySonos keeps looking. If it finds none, put the computer on the same network as the speakers. |
| Songs are queued but nothing plays | Look at `docker logs tinysonos`. If Sonos cannot get the music, allow port 54000 in the firewall, or set `MEDIAHOST` to this computer's address. |
| Every song of a playlist is skipped | The paths do not match. Check `DROPPREFIX`. |
| **New playlist** or **Edit** is missing | The menu at the top says why. With Docker, add `-v tinysonos:/data`. |
| **Add music** is missing | Set `UPLOADS=True`. If it is set, the menu at the top says why. |
| The music folder is not available, but you only emptied it | TinySonos keeps its library in case a drive is away. Copy a song into the folder and choose **Look for new music**. |
| TinySonos can not write to the music folder | Remove `:ro` after `/media`, and check that the user of `--user` may write there. |
| An album or song is missing | Open the menu and choose **Look for new music**. The log names files that could not be read. |
| A song is always skipped | Sonos cannot play that file. Check it with [`tools/check_metadata.py`](tools/README.md). |

## How It Works

One thread, the [controller](src/controller.py), makes every change to the queue and playback, one command at a time. Two others only watch and report to it: one follows the current song, the other ([zone keeper](src/zone.py)) looks after missing and moved speakers. [API.md](API.md) has the details and all endpoints.

## Contributing

Ideas, bug reports and pull requests are welcome. Please read the principles in [AGENTS.md](AGENTS.md) first. The tests need no speaker:

```bash
pip install -r requirements-dev.txt
python -m pytest
```

See [RELEASE.md](RELEASE.md) for what changed and what is planned.

## Credits

- [SoCo](https://github.com/SoCo/SoCo), the Python library that talks to Sonos
- [soco-cli](https://github.com/avantrec/soco-cli), which showed how a simple web server can play local files on Sonos
- [music-player](https://github.com/anniedotexe/music-player) by Annie Wu, the basis of the player design
