"""
Sonos speaker discovery helpers for TinySonos.

soco.discover() returns None (not an empty set) when no speakers answer,
so callers must not wrap it in list() directly.
"""

import logging
from typing import Callable, Iterable, List, Optional

import soco

from src import zone

log = logging.getLogger(__name__)


def discover_speakers(discover: Callable = soco.discover) -> List:
    """Return the list of discovered speakers (empty if none were found)."""
    found = discover()
    return list(found) if found else []


def find_coordinator(discover: Callable = soco.discover) -> Optional[object]:
    """Return the group coordinator of the first discovered speaker, or None."""
    speakers = discover_speakers(discover)
    if not speakers:
        log.warning("No Sonos speakers found on the network")
        return None
    return speakers[0].group.coordinator


def find_zone(uids: Iterable[str], discover: Callable = soco.discover) -> Optional[object]:
    """Return the coordinator of the group with the first of these speakers whose coordinator answers, or None."""
    uids = list(uids)
    speakers = {speaker.uid: speaker for speaker in discover_speakers(discover)} if uids else {}
    for uid in uids:
        if uid in speakers:
            coordinator = speakers[uid].group.coordinator
            if zone.reachable(coordinator):
                return coordinator
    return None
