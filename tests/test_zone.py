"""
Tests for keeping the music going while speakers disappear, return or are moved.
"""

import time

import pytest
import requests
from soco.exceptions import SoCoSlaveException

from src.commands import CommandType, create_command
from src.controller import PlaybackController
from src.memory import QueueMemory, Remembered
from src.zone import ZoneKeeper
from tests.mock_sonos import MockSonos
from tests.test_monitor import POLL, play, queued, send, title, wait_for

SETTLE = POLL * 35  # Several zone checks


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

    def pause(self):
        self.check()
        super().pause()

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
    ctrl.ZONE_INTERVAL = POLL * 10  # As in production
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
        b._boot_seqnum += 1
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


@pytest.mark.parametrize('stopped', [False, True])
@pytest.mark.parametrize('falls_apart', [False, True])
def test_leader_disappears_and_returns(controller, house, falls_apart, stopped):
    """
    Another speaker continues the same song where it was, and a is added later,
    also if it is still playing our song by itself
    """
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

    if stopped:
        a.state = "STOPPED"
    if a in leader.group.members or len(a.group.members) > 1:
        a.leave()
        a.groups.append(Group(a, [a]))
    a.online = True
    wait_for(lambda: members(leader) == {'a', 'b', 'c'})
    next_song_plays(controller, leader)


def test_short_glitch_of_the_leader_changes_nothing(controller, house):
    a, b, c, d = house
    a.online = False
    time.sleep(POLL * 6)  # The monitor notices many times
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


@pytest.mark.parametrize('phase', range(5))
def test_song_never_follows_a_leader_that_was_moved(controller, house, phase):
    """Whenever it happens between two zone checks"""
    a, b, c, d = house
    time.sleep(controller.ZONE_INTERVAL * phase / 5)
    a.unjoin()
    time.sleep(SETTLE)
    assert controller.sonos is b
    assert (title(controller), b.state, a.state) == ('A', "PLAYING", "STOPPED")
    assert members(b) == {'b', 'c'}


@pytest.mark.parametrize('command, state, song', [(CommandType.NEXT, "PLAYING", 'B'),
                                                  (CommandType.STOP, "STOPPED", 'A'),
                                                  (CommandType.PAUSE, "PAUSED_PLAYBACK", 'A')])
def test_commands_reach_the_zone_right_after_its_leader_was_moved(controller, house, command, state, song):
    a, b, c, d = house
    controller.ZONE_INTERVAL = 60
    time.sleep(SETTLE)
    a.unjoin()
    send(controller, command)
    assert (b.state, title(controller)) == (state, song)
    assert a.state == "STOPPED"


@pytest.mark.parametrize('command', [CommandType.STOP, CommandType.PAUSE])
def test_stop_while_the_leader_is_gone_is_respected(controller, house, command):
    a, b, c, d = house
    a.online = False
    send(controller, command)
    time.sleep(SETTLE)
    assert controller.state != "PLAYING"
    assert all(s.get_call_count('play_uri') == 0 for s in (b, c))


def test_play_after_the_leader_was_moved_while_paused(controller, house):
    a, b, c, d = house
    send(controller, CommandType.PAUSE)
    a.join(d)
    time.sleep(SETTLE)
    send(controller, CommandType.PLAY)
    assert (controller.sonos, b.state, controller.state) == (b, "PLAYING", "PLAYING")


def test_zone_is_forgotten_when_stopped(controller, house):
    """Who was ungrouped while we were stopped stays ungrouped, also after a reboot"""
    a, b, c, d = house
    send(controller, CommandType.STOP)
    time.sleep(SETTLE)
    b.unjoin()
    b._boot_seqnum += 1
    send(controller, CommandType.PLAY)
    time.sleep(SETTLE)
    assert members(a) == {'a', 'c'}


def test_unrelated_dead_speaker_does_not_matter(controller, house):
    a, b, c, d = house
    d.online = False
    test_missing_speaker_returns(controller, house, rebooted=False)


# Switching to another zone

@pytest.fixture
def switch(controller, house, monkeypatch):
    speakers = {s.ip_address: s for s in house}
    monkeypatch.setattr('soco.SoCo', lambda ip: speakers[ip])
    return lambda ip: send(controller, CommandType.SWITCH_ZONE, zone_ip=ip)


def test_song_moves_to_the_new_zone(controller, house, switch):
    a, b, c, d = house
    switch('d')
    assert (title(controller), d.state, a.state) == ('A', "PLAYING", "STOPPED")
    assert ('seek', '0:01:00') in d.call_log
    assert queued(controller) == ['B', 'C']
    time.sleep(SETTLE)
    assert members(a) == {'a', 'b', 'c'}  # Its speakers are not pulled along
    next_song_plays(controller, d)
    assert a.state == "STOPPED"


def test_choosing_a_speaker_of_the_same_zone_changes_nothing(controller, house, switch):
    a, b, c, d = house
    switch('b')
    assert controller.sonos is a
    assert (a.state, a.get_call_count('play_uri'), a.get_call_count('stop')) == ("PLAYING", 1, 1)


def test_old_zone_playing_something_else_is_not_stopped(controller, house, switch):
    a, b, c, d = house
    a.current_uri = 'x-sonos-spotify:other'
    switch('d')
    assert (a.state, d.state) == ("PLAYING", "PLAYING")


@pytest.mark.parametrize('command, position', [(CommandType.PAUSE, '0:01:00'), (CommandType.STOP, None)])
def test_switching_while_silent_stays_silent_until_play(controller, house, switch, command, position):
    a, b, c, d = house
    send(controller, command)
    switch('d')
    time.sleep(SETTLE)
    assert d.state == "STOPPED"
    send(controller, CommandType.PLAY)
    assert (title(controller), d.state, a.state == "PLAYING") == ('A', "PLAYING", False)
    assert [call[1] for call in d.call_log if call[0] == 'seek'] == ([position] if position else [])


def test_switching_to_a_dead_zone_changes_nothing(controller, house, switch):
    a, b, c, d = house
    d.online = False
    switch('d')
    assert controller.sonos is a
    assert a.state == "PLAYING"


# The keeper by itself

def plays_ours(speaker):
    return speaker.state == "PLAYING" and speaker.current_uri == 'ours'


@pytest.fixture
def keeper(house):
    house[0].state, house[0].current_uri = "PLAYING", 'ours'
    keeper = ZoneKeeper()
    assert keeper.check(lambda: house[0], plays_ours) is None
    return keeper


def test_group_that_falls_apart_in_a_glitch_is_restored(keeper, house):
    a, b, c, d = house
    a.online = False
    assert keeper.check(lambda: a, plays_ours) is None
    b.unjoin()
    c.unjoin()
    a.online = True
    assert set(keeper.check(lambda: a, plays_ours).join) == {b, c}


def test_speaker_playing_something_else_never_takes_over(keeper, house):
    a, b, c, d = house
    b.unjoin()
    c.join(b)
    b.state, b.current_uri = "PLAYING", 'spotify'
    for waiting in (lambda speaker: False, plays_ours):
        plan = keeper.check(lambda: a, waiting)
        assert plan is None or plan.coordinator is a
    a.online = False
    for _ in range(5):
        assert keeper.check(lambda: a, plays_ours) is None


def test_speaker_returns_with_a_new_address(keeper, house):
    a, b, c, d = house
    b.online = False
    keeper.check(lambda: a, plays_ours)
    b.leave()
    again = Speaker('b', a.groups)
    again.groups.append(Group(again, [again]))
    assert keeper.check(lambda: a, plays_ours).join == [again]


@pytest.fixture
def restarted(house, tmp_path):
    """Starts TinySonos again after music played on a, b and c"""
    running = []

    def start(speaker, playing=True):
        ctrl = PlaybackController(speaker, {}, {}, "test", 1, "/test")
        ctrl.POLL_INTERVAL, ctrl.ZONE_INTERVAL, ctrl.GO_ON_RETRY = POLL, POLL * 10, POLL
        memory = QueueMemory(lambda: str(tmp_path), lambda: 'http://test:1', lambda: ('this one', 2.0))
        song = {'title': 'A', 'path': 'http://test:1/a.mp3', 'qid': 1}
        found = Remembered(playing=song if playing else {}, queue=[dict(song, title='B', path='http://test:1/b.mp3', qid=2)],
                           state='PLAYING' if playing else 'STOPPED', position='0:01:00', zone=['a', 'b', 'c'],
                           clock=('this one', 1.0))
        ctrl.start()
        running.append(ctrl)
        ctrl.restore(found, memory, False)
        return ctrl
    yield start
    for ctrl in running:
        ctrl.stop()
        ctrl.monitor_thread.join(timeout=5)
        ctrl.zone_thread.join(timeout=5)


def away(speaker):
    speaker.leave()
    speaker.groups.append(Group(speaker, [speaker]))
    speaker.online = False


@pytest.mark.parametrize('name, listed', [('a', True), ('b', True), ('b', False)])
def test_speaker_that_was_away_during_a_restart_returns(restarted, house, name, listed):
    """Also the one that led the zone, and one that the others do not know any more"""
    gone = house['abc'.index(name)]
    away(gone)
    if not listed:
        gone.groups.remove(gone.group)
    leader = house[0].group.coordinator if name == 'b' else house[1].group.coordinator
    ctrl = restarted(leader)
    wait_for(lambda: ctrl.state == 'PLAYING' and gone.uid in ctrl._keeper.missing)
    assert set(ctrl._keeper.members) == {'a', 'b', 'c'}
    time.sleep(SETTLE)
    if not listed:
        gone.groups.append(Group(gone, [gone]))
    gone.online = True
    wait_for(lambda: members(leader) == {'a', 'b', 'c'})
    assert leader.get_call_count('play_uri') == 1


@pytest.mark.parametrize('when', ['before', 'later'])
def test_speaker_moved_during_a_restart_stays_away(restarted, house, when):
    a, b, c, d = house
    b.unjoin()
    if when == 'later':     # It was away, and then plays something else
        b.online = False
    ctrl = restarted(a)
    wait_for(lambda: ctrl.state == 'PLAYING')
    time.sleep(SETTLE)
    b.state, b.online = 'PLAYING' if when == 'later' else 'STOPPED', True
    time.sleep(SETTLE)
    assert members(a) == {'a', 'c'} and not b.get_call_count('join')
    b.state, b.online = 'STOPPED', False     # That it is away now does not matter
    time.sleep(SETTLE)
    b.online = True
    time.sleep(SETTLE)
    assert members(a) == {'a', 'c'}


def test_stopped_music_does_not_forget_who_was_away(restarted, house):
    """The zone is not watched while nothing plays"""
    a, b, c, d = house
    away(b)
    ctrl = restarted(a, playing=False)
    ctrl._keeper.expected = ('a', 'b', 'c')
    time.sleep(SETTLE)
    send(ctrl, CommandType.PLAY)
    wait_for(lambda: 'b' in ctrl._keeper.missing)
    b.online = True
    wait_for(lambda: members(a) == {'a', 'b', 'c'})


def test_picked_room_does_not_get_the_speakers_of_the_last_one(restarted, house, monkeypatch):
    a, b, c, d = house
    away(b)
    ctrl = restarted(a)
    wait_for(lambda: ctrl.state == 'PLAYING')
    monkeypatch.setattr('soco.SoCo', lambda ip: d)
    with ctrl._keeper.lock:     # No check in between
        ctrl._keeper.expected = ('a', 'b', 'c', 'd')
        ctrl.command_queue.put(create_command(CommandType.SWITCH_ZONE, zone_ip='d'))
        time.sleep(POLL)
    wait_for(lambda: ctrl.sonos is d and ctrl.state == 'PLAYING')
    time.sleep(SETTLE)
    b.online = True
    time.sleep(SETTLE)
    assert members(d) == {'d'}


def test_play_in_another_room_does_not_get_the_speakers_of_the_last_one(restarted, house):
    a, b, c, d = house
    away(b)
    ctrl = restarted(d)
    wait_for(lambda: ctrl.playing and not ctrl._going_on)
    assert ctrl.state == 'PAUSED'
    send(ctrl, CommandType.PLAY)
    time.sleep(SETTLE)
    b.online = True
    time.sleep(SETTLE)
    assert ctrl.state == 'PLAYING' and members(d) == {'d'}
