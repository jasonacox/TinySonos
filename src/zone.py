"""
Zone keeper for TinySonos: decides which speakers the music plays on.

Sonos WiFi speakers disappear and come back. As long as one speaker of the zone
answers, the music goes on there; missing speakers are added again when they
return. A speaker that someone moved to another group is left alone.
"""

import logging
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

log = logging.getLogger(__name__)


def reachable(speaker, timeout: float = 2.0) -> bool:
    """True if the speaker accepts connections (SoCo calls can block for 20 s)."""
    try:
        socket.create_connection((speaker.ip_address, 1400), timeout=timeout).close()
        return True
    except OSError:
        return False


@dataclass
class ZonePlan:
    """What the controller has to do to keep the zone playing"""
    coordinator: Optional[object]  # Speaker to control; None if nobody is left in the zone
    detach: bool = False  # Its old coordinator is gone, so make it its own coordinator first
    join: List = field(default_factory=list)  # Speakers to add to its group


class ZoneKeeper:
    """
    Remembers the speakers of the zone and compares them with the Sonos groups.
    Only observes: the controller carries out the plan. Used by one thread.
    """

    DEAD_CHECKS = 3  # Failed checks in a row before another speaker takes over

    def __init__(self):
        self.reset()

    def reset(self):
        """Forget the zone; the next check learns it from the current group."""
        self.members: Dict[str, object] = {}  # By speaker uid
        self.missing = set()  # uids of members that went away without being moved
        self.boots: Dict[str, object] = {}  # Boot counter of each member
        self.dead_checks = 0

    def check(self, current, plays_ours: Callable) -> Optional[ZonePlan]:
        """
        Compare the zone with the Sonos groups.

        Args:
            current: Speaker the controller uses now
            plays_ours: Tells whether a speaker is playing our current song

        Returns:
            The plan, or None if there is nothing to do (or nobody answers)
        """
        speakers = list({id(s): s for s in [current, *self.members.values()]}.values())
        with ThreadPoolExecutor(max_workers=8) as pool:
            answering = [s for s, ok in zip(speakers, pool.map(reachable, speakers)) if ok]
        if not answering:
            self.missing.update(self.members)
            return None

        answering[0].zone_group_state.clear_cache()
        groups = {id(s): group for group in answering[0].all_groups
                  for s in group.members if s.is_visible}
        visible = {s.uid: (s, groups[id(s)]) for group in {id(g): g for g in groups.values()}.values()
                   for s in group.members if s.is_visible}
        up = {s.uid for s in answering}
        if not self.members:
            if current.uid not in visible:
                return None
            self.members = {s.uid: s for s in visible[current.uid][1].members if s.is_visible}
            up |= {uid for uid, s in self.members.items() if uid not in up and reachable(s)}

        group = self._zone_group(current, visible, up, plays_ours)
        if group is None:
            return self._take_over(visible, up)
        self.dead_checks = 0
        join = self._sort_members(group, visible, up, leader_lost=current.uid not in up)
        if group.coordinator is current and not join:
            return None
        return ZonePlan(group.coordinator, join=join)

    def _zone_group(self, current, visible, up, plays_ours):
        """The group that carries on our zone, or None."""
        found = {}
        for uid in self.members:
            if uid in visible:
                group = visible[uid][1]
                found[id(group)] = group
        usable = [g for g in found.values()
                  if (g.coordinator.uid in up and g.coordinator.uid in self.members)
                  or (g.coordinator.uid not in self.members and reachable(g.coordinator)
                      and plays_ours(g.coordinator))]
        if len(usable) < 2:
            return usable[0] if usable else None
        return max(usable, key=lambda g: (plays_ours(g.coordinator),
                                          sum(s.uid in self.members for s in g.members),
                                          g.coordinator is current))

    def _take_over(self, visible, up) -> Optional[ZonePlan]:
        """No group is left to control: pick a member whose coordinator is gone."""
        orphans = [visible[uid][0] for uid in self.members if uid in up and uid in visible
                   and visible[uid][1].coordinator.uid in self.members]
        if orphans:
            self.dead_checks += 1
            if self.dead_checks < self.DEAD_CHECKS:
                return None  # May be a short glitch, and the speakers may still be playing
            self.dead_checks = 0
            self.missing.update(set(self.members) - {orphans[0].uid})
            return ZonePlan(orphans[0], detach=True, join=orphans[1:])
        if set(self.members) - up:
            return None  # Others were moved away; wait for the missing ones
        self.reset()
        return ZonePlan(None)

    def _sort_members(self, group, visible, up, leader_lost: bool) -> List:
        """Update members and missing for the zone's group; returns speakers to add again."""
        join = []
        inside = {s.uid: s for s in group.members if s.is_visible}
        for uid in set(self.members) - set(inside):
            if uid not in up or uid not in visible:
                self.missing.add(uid)
                continue
            speaker, other = visible[uid]
            alone = sum(s.is_visible for s in other.members) == 1
            # A group falls apart when its leader goes away; nobody moved these speakers
            glitched = (leader_lost or uid in self.missing
                        or speaker.boot_seqnum != self.boots.get(uid))
            orphan = other.coordinator.uid in self.members and other.coordinator.uid not in up
            if orphan or (glitched and alone and not self._busy(speaker)):
                self.missing.add(uid)
                join.append(speaker)
            else:
                log.info(f"Zone: {speaker.player_name} was moved to another group, leaving it alone")
                del self.members[uid]
                self.missing.discard(uid)
        for uid, speaker in inside.items():
            self.members[uid] = speaker
            if uid in up or reachable(speaker):
                self.missing.discard(uid)
                self.boots[uid] = speaker.boot_seqnum
            else:
                self.missing.add(uid)
        return join

    @staticmethod
    def _busy(speaker) -> bool:
        """True if the speaker is playing something by itself."""
        return speaker.get_current_transport_info()['current_transport_state'] == "PLAYING"
