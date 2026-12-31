"""
Sonos speaker discovery helpers for TinySonos.

soco.discover() returns None (not an empty set) when no speakers answer,
so callers must not wrap it in list() directly.
"""

from typing import Callable, Iterable, List, Optional

import requests
import soco

from src import zone


class NoSpeaker:
    """
    Takes the place of the speaker until one is found. To the rest of the
    program, it is a speaker that does not answer.
    """
    ip_address = uid = None

    def __getattr__(self, name):
        raise requests.exceptions.ConnectionError("No speaker was found yet")


def discover_speakers(discover: Callable = soco.discover) -> List:
    """Return the list of discovered speakers (empty if none were found)."""
    found = discover()
    return list(found) if found else []


def _coordinator(speaker) -> Optional[object]:
    """The speaker that leads the group of this one, or None: SoCo does not always know it."""
    return speaker.group.coordinator if speaker.group else None


def find_coordinator(discover: Callable = soco.discover) -> Optional[object]:
    """Return the group coordinator of the first discovered speaker that has one, or None."""
    return next(filter(None, map(_coordinator, discover_speakers(discover))), None)


def find_zone(uids: Iterable[str], discover: Callable = soco.discover) -> Optional[object]:
    """
    Return the coordinator of the group that has these speakers now, or None
    if none answers. A group led by one of them comes before one of a stranger,
    and otherwise the first speaker counts most.
    """
    uids = list(uids)
    speakers = {speaker.uid: speaker for speaker in discover_speakers(discover)} if uids else {}
    found = list(filter(None, (_coordinator(speakers[uid]) for uid in uids if uid in speakers)))
    found.sort(key=lambda coordinator: coordinator.uid not in uids)     # Keeps the order otherwise
    return next(filter(zone.reachable, found), None)
