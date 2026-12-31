"""
Zone keeper for TinySonos: decides which speakers the music plays on.

Sonos WiFi speakers disappear and come back. As long as one speaker of the zone
answers, the music goes on there; missing speakers are added again when they
return. A speaker that someone moved to another group is left alone.
"""

import logging
import socket
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)


def reachable(speaker, timeout: float = 2.0) -> bool:
    """True if the speaker accepts connections (SoCo calls can block for 20 s)."""
    if speaker.ip_address is None:
        return False    # See NoSpeaker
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
    Only observes: the controller carries out the plan.

    plays_ours, used below, tells whether a speaker is playing our current song.
    """

    DEAD_CHECKS = 3  # Failed checks in a row before another speaker takes over

    def __init__(self):
        self.lock = threading.RLock()
        self.expected: Tuple[str, ...] = ()  # uids from before a restart, until the next check. Outlasts reset().
        self.reset()

    def reset(self):
        """Forget the zone; the next check learns it from the current group."""
        with self.lock:
            self.members: Dict[str, object] = {}  # By speaker uid. None if it was away since the start.
            self.missing = set()  # uids of members that went away without being moved
            self.boots: Dict[str, object] = {}  # Boot counter of each member
            self.dead_checks = 0

    def leader(self, current, plays_ours: Callable):
        """Quick check before a playback command: the speaker that leads the zone now."""
        with self.lock:
            if not self.members:
                return current
            group = self._zone_group(current, self._topology(current), reachable, plays_ours)
            return group.coordinator if group else current

    def check(self, get_current: Callable, plays_ours: Callable) -> Optional[ZonePlan]:
        """
        Compare the zone with the Sonos groups.

        Args:
            get_current: Returns the speaker the controller uses now
            plays_ours: See above

        Returns:
            The plan, or None if there is nothing to do (or nobody answers)
        """
        with self.lock:
            return self._check(get_current(), plays_ours)

    def _check(self, current, plays_ours) -> Optional[ZonePlan]:
        answering = self._probe([current, *self.members.values()])
        if not answering:
            self.missing.update(self.members)
            return None

        visible = self._topology(answering[0])
        if not self.members:
            if current.uid not in visible:
                return None
            self.members = {s.uid: s for s in visible[current.uid][1].members if s.uid in visible}
        expected, self.expected = self.expected, ()
        if current.uid in expected:
            # Those that are away are missing. Those that answer elsewhere were moved while TinySonos was away.
            away = [uid for uid in expected if uid not in self.members
                    and not (uid in visible and reachable(visible[uid][0]))]
            self.members.update(dict.fromkeys(away))
        # A speaker can return with another address, which makes it another object
        new = [visible[uid][0] for uid, s in self.members.items()
               if uid in visible and visible[uid][0] not in answering]
        self.members.update((s.uid, s) for s in new)
        up = {s.uid for s in answering + self._probe(new)}

        def is_up(speaker):
            return speaker.uid in up or (speaker.uid not in self.members and reachable(speaker))

        group = self._zone_group(current, visible, is_up, plays_ours)
        if current.uid not in up and not (group and plays_ours(group.coordinator)):
            # May be a short glitch: the others may still be playing, or fall
            # apart for a moment, which does not mean that anyone moved them
            self.missing.update(uid for uid in self.members if uid != current.uid)
            self.dead_checks += 1
            if self.dead_checks < self.DEAD_CHECKS:
                return None
        self.dead_checks = 0
        if group is None:
            return self._take_over(visible, up)
        join = self._sort_members(group, visible, up, plays_ours)
        if group.coordinator is current and not join:
            return None
        return ZonePlan(group.coordinator, join=join)

    @staticmethod
    def _probe(speakers) -> List:
        """The speakers that answer, without duplicates."""
        speakers = list({id(s): s for s in speakers if s}.values())
        if not speakers:
            return []
        with ThreadPoolExecutor(max_workers=8) as pool:
            return [s for s, ok in zip(speakers, pool.map(reachable, speakers)) if ok]

    @staticmethod
    def _topology(speaker) -> Dict:
        """
        Ask one speaker for all visible speakers: uid -> (speaker, group).
        The others are not asked anything (as SoCo's is_visible would), because
        some may be gone.
        """
        speaker.zone_group_state.clear_cache()
        visible_zones = speaker.visible_zones
        return {s.uid: (s, group) for group in speaker.all_groups if group.coordinator
                for s in group.members if s in visible_zones}

    def _zone_group(self, current, visible, is_up, plays_ours):
        """The group that carries on our zone, or None."""
        found = {id(visible[uid][1]): visible[uid][1] for uid in self.members if uid in visible}
        ours = [g for g in found.values() if g.coordinator.uid in self.members]
        if len(found) == 1 and ours and ours[0].coordinator is current:
            return ours[0] if is_up(current) else None

        usable = []
        for group in found.values():
            leader = group.coordinator
            if not is_up(leader):
                continue
            playing = plays_ours(leader)
            # Never take over a group that plays something else, or that is led by a stranger
            if playing or leader is current or (group in ours and not self._busy(leader, plays_ours)):
                size = sum(s.uid in self.members for s in group.members)
                usable.append(((playing, size, leader is current), group))
        return max(usable, key=lambda item: item[0])[1] if usable else None

    def _take_over(self, visible, up) -> Optional[ZonePlan]:
        """No group is left to control: pick a member whose coordinator is gone."""
        orphans = [visible[uid][0] for uid in self.members if uid in up and uid in visible
                   and visible[uid][1].coordinator.uid in set(self.members) - up]
        if orphans:
            self.missing.update(set(self.members) - {orphans[0].uid})
            return ZonePlan(orphans[0], detach=True, join=orphans[1:])
        if set(self.members) - up:
            return None  # Others were moved away; wait for the missing ones
        self.reset()
        return ZonePlan(None)

    def _sort_members(self, group, visible, up, plays_ours) -> List:
        """Update members and missing for the zone's group; returns speakers to add again."""
        join = []
        inside = {s.uid: s for s in group.members if s.uid in visible}
        for uid in set(self.members) - set(inside):
            if uid not in up or uid not in visible:
                self.missing.add(uid)
                continue
            speaker, other = visible[uid]
            alone = sum(s.uid in visible for s in other.members) == 1
            glitched = uid in self.missing or self._boots(speaker) != self.boots.get(uid)
            orphan = other.coordinator.uid in set(self.members) - up
            if orphan or (glitched and alone and not self._busy(speaker, plays_ours)):
                self.missing.add(uid)
                join.append(speaker)
            else:
                log.info(f"Zone: {speaker.ip_address} was moved to another group, leaving it alone")
                del self.members[uid]
                self.missing.discard(uid)
        for uid, speaker in inside.items():
            answers = uid in up or (uid not in self.members and reachable(speaker))
            self.members[uid] = speaker
            if answers:
                self.missing.discard(uid)
                self.boots[uid] = self._boots(speaker)
            else:
                self.missing.add(uid)
        return join

    @staticmethod
    def _boots(speaker):
        """Boot counter from the topology (boot_seqnum would ask the speaker itself)."""
        return speaker._boot_seqnum  # pylint: disable=protected-access

    @staticmethod
    def _busy(speaker, plays_ours) -> bool:
        """True if the speaker is playing something that is not ours."""
        state = speaker.get_current_transport_info()['current_transport_state']
        return state in ("PLAYING", "TRANSITIONING") and not plays_ours(speaker)
