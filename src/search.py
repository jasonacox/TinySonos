"""
Song search for TinySonos.
"""

import re
import unicodedata
from typing import Dict, List, Tuple


def fold(text) -> str:
    """
    Simplify text for comparing: no upper case, accents or punctuation, so that
    "beyonce" finds "Beyoncé" and "dont stop" finds "Don’t Stop". The web page
    does the same for albums (fold in app.js).
    """
    text = unicodedata.normalize('NFKD', str(text or ''))
    text = ''.join(c for c in text if not unicodedata.combining(c)).casefold()
    words = re.sub(r'[\W_]+', ' ', re.sub("['’‘`.]", '', text)).strip()
    return words or text.strip()  # Some names are only punctuation, like "+"


class SongIndex:
    """Search the songs of the music database by title and artist. Does not change once built."""

    def __init__(self, db: Dict):
        """
        Args:
            db: Albums by key, as in db.json
        """
        self.songs = []  # (folded title, folded title and artist, album key, track)
        self.db = db
        for album_key, album in db.items():
            for track in (album.get('tracks') or {}).values():
                title = fold(track.get('song'))
                artist = fold(track.get('artist') or album.get('artist'))
                self.songs.append((title, f'{title} {artist}', album_key, track))

    def search(self, text: str, limit: int = 100) -> Tuple[List[Dict], int]:
        """
        Find songs that contain every word of the text in the title or artist.

        Returns:
            The best matches, at most limit, and the number of all matches
        """
        wanted = fold(text)
        words = wanted.split()
        if not words:
            return [], 0

        found = []
        for title, everything, album_key, track in self.songs:
            if all(word in everything for word in words):
                rank = (0 if title == wanted else 1 if title.startswith(wanted) else 2 if wanted in title
                        else 3 if all(word in title for word in words) else 4)
                found.append((rank, title, everything, len(found), album_key, track))
        found.sort(key=lambda match: match[:4])
        return [self._describe(album_key, track) for *_, album_key, track in found[:limit]], len(found)

    def _describe(self, album_key: str, track: Dict) -> Dict:
        album = self.db[album_key]
        return {
            'key': track.get('key'),
            'title': track.get('song') or '',
            'artist': track.get('artist') or album.get('artist') or '',
            'length': track.get('length'),
            'album': album.get('title') or '',
            'albumkey': album_key,
            'thumbfile': album.get('thumbfile'),
        }
