"""
Tests for keeping the music going while speakers disappear, return or are moved.
"""

import time

import pytest
import requests
from soco.exceptions import SoCoSlaveException

from src.commands import CommandType
from src.controller import PlaybackController
from tests.mock_sonos import MockSonos
from tests.test_monitor import POLL, play, queued, send, title, wait_for

SETTLE = POLL * 30  # Several zone checks


class Group:
    def __init__(self, coordinator, members):
        self.coordinator, self.members, self.volume = coordinator, members, 10


class Speaker(MockSonos):
    """A speaker in a household: groups are shared, and only coordinators take commands"""

    def __init__(self, name, groups):
        super().__init__(ip_address=name, player_name=name, song_duration=None)
        self.uid, self.groups = name, groups
        self.current_track_info.update(position='0:01:00', duration='0:03:00')

    @property
    def all_groups(self):
        return {g for g in self.groups}

    @property
    def group(self):
        return next(g for g in self.groups if self in g.members)

    @group.setter
    def group(self, value):
        pass

    def check(self, coordinator_only=True):
        if not self.online:
            raise requests.exceptions.ConnectTimeout(self.uid)
        if coordinator_only and self.group.coordinator is not self:
            raise SoCoSlaveException(self.uid)

    def leave(self):
        """Leave the group; another member leads it and goes on with the music"""
        group = self.group
        group.members.remove(self)
        if not group.members:
            self.groups.remove(group)
        elif group.coordinator is self:
            group.coordinator = group.members[0]
            group.coordinator.state, group.coordinator.current_uri = self.state, self.current_uri

    def unjoin(self, **_):
        self.check(False)
        self.leave()
        self.state, self.current_uri = "STOPPED", None
        self.groups.append(Group(self, [self]))

    def join(self, coordinator, **_):
        self.check(False)
        self.leave()
        self.call_log.append(('join', coordinator.uid))
        coordinator.group.members.append(self)

    def stop(self):
        self.check()
        super().stop()

    def play_uri(self, uri):
        self.check()
        super().play_uri(uri)

    def get_current_transport_info(self):
        self.check(False)
        return super().get_current_transport_info()

    def get_current_track_info(self):
        self.check(False)
        return super().get_current_track_info()


@pytest.fixture
def house():
    """Speakers a, b, c play together; d is somewhere else"""
    groups = []
    a, b, c, d = (Speaker(name, groups) for name in 'abcd')
    groups += [Group(a, [a, b, c]), Group(d, [d])]
    return a, b, c, d


@pytest.fixture
def controller(house):
    ctrl = PlaybackController(house[0], {}, {}, "test", 1, "/test")
    ctrl.POLL_INTERVAL = POLL
    ctrl.ZONE_INTERVAL = POLL * 2
    ctrl.start()
    play(ctrl, house[0], 'ABC')
    time.sleep(SETTLE)  # The zone is known
    yield ctrl
    ctrl.stop()
    ctrl.monitor_thread.join(timeout=5)
    ctrl.zone_thread.join(timeout=5)


def members(speaker):
    return {s.uid for s in speaker.group.members}


def next_song_plays(controller, speaker):
    """The song on this speaker ends and the next one starts there"""
    before = title(controller)
    wait_for(lambda: controller.sonos is speaker and speaker.state == "PLAYING")
    time.sleep(SETTLE)
    speaker.state = "STOPPED"
    wait_for(lambda: title(controller) not in (before, None))
    assert speaker.state == "PLAYING"


def test_nothing_happens_while_all_is_well(controller, house):
    a, b, c, d = house
    time.sleep(SETTLE)
    assert a.get_call_count('play_uri') == 1
    assert not any(s.get_call_count('join') for s in house)


@pytest.mark.parametrize('rebooted', [False, True])
def test_missing_speaker_returns(controller, house, rebooted):
    """Music goes on without it, and it is added when it comes back by itself"""
    a, b, c, d = house
    if not rebooted:
        b.online = False
        time.sleep(SETTLE)
    b.leave()
    b.groups.append(Group(b, [b]))
    if rebooted:  # Back before any check noticed that it was away
        b.boot_seqnum += 1
    assert a.state == "PLAYING"
    b.online = True
    wait_for(lambda: members(a) == {'a', 'b', 'c'})
    assert a.get_call_count('play_uri') == 1


def test_missing_speaker_that_plays_something_else_is_left_alone(controller, house):
    a, b, c, d = house
    b.online = False
    time.sleep(SETTLE)
    b.leave()
    b.groups.append(Group(b, [b]))
    b.state, b.online = "PLAYING", True
    time.sleep(SETTLE)
    assert members(a) == {'a', 'c'}


def test_speaker_moved_away_stays_away(controller, house):
    a, b, c, d = house
    b.unjoin()
    time.sleep(SETTLE)
    c.join(d)
    time.sleep(SETTLE)
    assert members(a) == {'a'}
    assert b.get_call_count('join') == 0
    next_song_plays(controller, a)


def test_added_speaker_belongs_to_the_zone(controller, house):
    a, b, c, d = house
    d.join(a)
    time.sleep(SETTLE)
    d.online = False
    time.sleep(SETTLE)
    d.leave()
    d.groups.append(Group(d, [d]))
    d.online = True
    wait_for(lambda: 'd' in members(a))


def test_leader_moved_away_rest_goes_on(controller, house):
    """Sonos hands the group to b; songs must follow it and not a"""
    a, b, c, d = house
    changed = []
    controller.on_zone_changed = changed.append
    a.unjoin()
    wait_for(lambda: controller.sonos is b)
    time.sleep(SETTLE)
    assert changed == [b]
    assert members(b) == {'b', 'c'}
    assert b.get_call_count('play_uri') == 0  # Was never interrupted
    next_song_plays(controller, b)
    assert a.state == "STOPPED"


def test_leader_joins_another_group_rest_goes_on(controller, house):
    a, b, c, d = house
    a.join(d)
    next_song_plays(controller, b)
    assert members(d) == {'a', 'd'}


@pytest.mark.parametrize('falls_apart', [False, True])
def test_leader_disappears_and_returns(controller, house, falls_apart):
    """Another speaker continues the same song where it was, and a is added later"""
    a, b, c, d = house
    if falls_apart:
        for speaker in (b, c):
            speaker.unjoin()
    a.online = False
    wait_for(lambda: controller.sonos in (b, c) and controller.sonos.state == "PLAYING")
    leader = controller.sonos
    wait_for(lambda: members(leader) >= {'b', 'c'})
    assert title(controller) == 'A'
    assert ('seek', '0:01:00') in leader.call_log
    assert queued(controller) == ['B', 'C']

    a.state = "STOPPED"
    if a in leader.group.members or len(a.group.members) > 1:
        a.leave()
        a.groups.append(Group(a, [a]))
    a.online = True
    wait_for(lambda: members(leader) == {'a', 'b', 'c'})
    next_song_plays(controller, leader)


def test_short_glitch_of_the_leader_changes_nothing(controller, house):
    a, b, c, d = house
    controller.ZONE_INTERVAL = 1
    a.online = False
    time.sleep(POLL * 10)  # The monitor notices many times
    a.online = True
    time.sleep(SETTLE)
    assert controller.sonos is a
    assert a.get_call_count('play_uri') == 1
    assert members(a) == {'a', 'b', 'c'}


def test_all_speakers_gone_then_one_returns(controller, house):
    a, b, c, d = house
    for speaker in (a, b, c):
        speaker.online = False
    time.sleep(SETTLE)
    assert d.state == "STOPPED"
    c.online = True
    next_song_plays(controller, c)


def test_everyone_moved_away_stops_and_keeps_the_queue(controller, house):
    a, b, c, d = house
    for speaker in (c, b, a):
        speaker.join(d)
    wait_for(lambda: controller.state == "STOPPED")
    assert queued(controller) == ['A', 'B', 'C']
    assert d.get_call_count('play_uri') == 0


def test_paused_zone_is_not_touched(controller, house):
    a, b, c, d = house
    send(controller, CommandType.PAUSE)
    a.online = False
    time.sleep(SETTLE)
    assert controller.sonos is a
    assert b.state == "STOPPED"
