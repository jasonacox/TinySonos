# TinySonos

[![Tests](https://github.com/jasonacox/TinySonos/actions/workflows/tests.yml/badge.svg)](https://github.com/jasonacox/TinySonos/actions/workflows/tests.yml)
[![Docker](https://img.shields.io/docker/pulls/jasonacox/tinysonos)](https://hub.docker.com/r/jasonacox/tinysonos)
[![License](https://img.shields.io/github/license/jasonacox/TinySonos)](LICENSE)

A jukebox for your [Sonos](https://www.sonos.com/) speakers. TinySonos plays the music files you own, and you control it from any browser in the house: a tablet on the wall, a kitchen touch screen, a phone or a computer. No cloud and no account.

<img width="800" alt="TinySonos on a tablet: the current song with its cover and controls on the left, playlists and albums on the right" src="docs/touch-ui.jpg">

## Quick Start

You need Sonos speakers, a folder with music, and a computer on the same network that runs Docker.

```bash
docker run -d \
  --name tinysonos \
  --network host \
  --restart unless-stopped \
  --user ${UID} \
  -v /path/to/music:/media:ro \
  -v tinysonos:/data \
  -e MEDIAPATH=/media \
  -e M3UPATH=/media \
  -e DROPPREFIX=/media \
  jasonacox/tinysonos
```

Change `/path/to/music` to your music folder. TinySonos finds the songs in it and reads titles, artists, albums and covers from the files. It never changes them. Then open `http://<computer>:8001` on any device.

Host networking lets TinySonos find the speakers. It works on Linux. On macOS and Windows, [run it with Python](#run-with-python) instead.

**Update:** `docker pull jasonacox/tinysonos`, then `docker rm -f tinysonos`, then the command above again. The queue is kept in memory, so it is empty after an update.

## Features

- **Music that keeps going:** the next song starts as soon as one ends. If a speaker drops off the WiFi, the others play on and it is added again when it returns.
- **Made for touch:** large controls for tablets and kitchen screens, colors from the album cover, and a wall view with a clock.
- **Just your files:** point it at a folder with music. No Plex or other program is needed.
- **Playlists and albums:** make playlists on the screen, play your M3U files, or browse albums with cover art. The search finds songs, albums, artists and playlists.
- **Your queue:** play something now, next or later, remove and move songs, and undo it.
- **Rooms:** group speakers, set the volume for each one, and move the music to another room.
- **Plays well with others:** pausing from the Sonos app or Alexa is respected, and speakers you move to another group are left alone.
- **Live updates:** every open screen shows the same song, queue and volume.
- **Simple API:** control everything with plain web requests. See [API.md](API.md).

When songs are queued and TinySonos is playing, it takes over from other sources, such as Apple Music, on its speakers. Press Pause or Stop to use the speakers for something else.

## On a Tablet or Kitchen Screen

Open `http://<computer>:8001` in its browser. On an iPad, tap **Share**, then **Add to Home Screen**, to open TinySonos full screen like an app. The screen button at the top shows the wall view.

If you prefer the previous page, open the menu at the top and choose **Classic page**.

## Your Music

TinySonos reads the music folder when it starts and looks for changes every 30 minutes. To see new music at once, open the menu at the top and choose **Look for new music**.

- **Files:** MP3, M4A, AAC, FLAC, OGG, WAV, AIFF and WMA. Which ones play depends on your Sonos speakers.
- **Albums:** songs with the same album and album artist belong together. Without an album artist, or without tags, they are grouped by folder. Folders like `CD 1` and `Disc 2 - Live` become one album. Two folders that both have a track 1 stay two albums, even if they have the same name.
- **Covers:** an image called `cover`, `folder`, `front` or `album` in the folder of the album, or the cover inside of the files.
- **Large collections:** the first time can take a while. The page shows how far it is, and music appears as it is found. What was read is kept in the `tinysonos` volume, so the next start is quick.

**Plex:** if the music folder has an [export of your Plex library](tools/README.md), TinySonos uses that instead of reading the files. Set `LIBRARY=folder` to read the files anyway.

## Playlists

Choose **New playlist**, or **Add to playlist** on any song, album or playlist. **Save as playlist** above the queue keeps what is playing now. Tap a song in a playlist to move or remove it.

- **Where they are:** in the `tinysonos` volume, so your music folder can stay read-only. They are normal M3U files. To keep them somewhere else, for example for other programs, set `PLAYLISTPATH` to an existing folder that TinySonos may write to.
- **Files from other programs:** put `.m3u` or `.m3u8` files in the `M3UPATH` folder. iTunes, VLC, Plex and others can export them. TinySonos plays them and never changes them. To edit one, add it to a new playlist.
- **PIN:** anyone who can open the page can change the playlists. Set `PIN` to 4 to 12 digits to ask for it before changes. Playing music never needs it. It keeps children and guests from changing things by accident, but it is not strong protection: it is sent unencrypted in your network.

Files from other programs contain the paths of your songs as that program saw them. `DROPPREFIX` removes the part that does not match. For example, `/volume1/music/song.mp3` needs `DROPPREFIX=/volume1/music` if your music folder is `/volume1/music`. Paths that are relative to the playlist need nothing.

## Settings

Set these as environment variables.

| Variable | Default | Meaning |
|----------|---------|---------|
| `MEDIAPATH` | `/Volumes/Plex` | Folder with your music |
| `M3UPATH` | same as `MEDIAPATH` | Folder with playlists from other programs |
| `PLAYLISTPATH` | `playlists` in `DATAPATH` | Folder for the playlists made in the page |
| `PIN` | none | 4 to 12 digits that are needed to change playlists |
| `DROPPREFIX` | `/media` | Start of the paths to remove, separated by commas |
| `MEDIAHOST` | detected | Address that the speakers use to get the music from this computer |
| `LIBRARY` | `auto` | `folder` reads the music files, `plex` uses a Plex export, `auto` uses an export if there is one |
| `DATAPATH` | `/data` in Docker, otherwise `~/.tinysonos` | Folder where TinySonos keeps what it read, and playlists |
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
python3 server.py
```

## Troubleshooting

| Problem | Try this |
|---------|----------|
| `No Sonos speakers found` | Put the computer on the same network as the speakers. With Docker, use `--network host` on Linux. |
| Songs are queued but nothing plays | Look at `docker logs tinysonos`. If Sonos cannot get the music, allow port 54000 in the firewall, or set `MEDIAHOST` to this computer's address. |
| Every song of a playlist is skipped | The paths do not match. Check `DROPPREFIX`. |
| **New playlist** is missing | The menu at the top says why. With Docker, add `-v tinysonos:/data`. |
| An album or song is missing | Open the menu and choose **Look for new music**. The log names files that could not be read. |
| A song is always skipped | Sonos cannot play that file. Check it with [`tools/check_metadata.py`](tools/README.md). |

## How It Works

One thread, the [controller](src/controller.py), makes every change to the queue and playback, one command at a time. Two others only watch and report to it: one follows the current song, the other ([zone keeper](src/zone.py)) looks after missing and moved speakers. [API.md](API.md) has the details and all endpoints.

## Contributing

Ideas, bug reports and pull requests are welcome. The tests need no speaker:

```bash
python -m pytest
```

See [RELEASE.md](RELEASE.md) for what changed and what is planned.

## Credits

- [SoCo](https://github.com/SoCo/SoCo), the Python library that talks to Sonos
- [soco-cli](https://github.com/avantrec/soco-cli), which showed how a simple web server can play local files on Sonos
- [music-player](https://github.com/anniedotexe/music-player) by Annie Wu, the basis of the player design
