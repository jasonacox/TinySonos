"""
Zone keeper with the real SoCo library and a faked network, for what the mock
speakers cannot show: which speakers SoCo asks, and how it reports stereo pairs.
"""

import pytest
import requests
import soco
from soco.services import Service

from src.zone import ZoneKeeper


def member(number, extra=''):
    return (f'<ZoneGroupMember UUID="R{number}" Location="http://192.0.2.{number}:1400/x" '
            f'ZoneName="z{number}" BootSeq="1" {extra}/>')


def group(leader, *members):
    return f'<ZoneGroup Coordinator="R{leader}" ID="g{leader}">{"".join(members)}</ZoneGroup>'


@pytest.fixture
def network(monkeypatch):
    """Set network.groups to the topology; speakers in network.dead do not answer"""
    class Network:
        groups, dead = '', set()

    def send_command(self, action, args=None, **_):
        if self.soco.ip_address in Network.dead:
            raise requests.exceptions.ConnectTimeout(self.soco.ip_address)
        return {
            'GetHouseholdID': {'CurrentHouseholdID': 'TinySonos-test'},
            'GetZoneGroupState': {'ZoneGroupState': '<ZoneGroupState><ZoneGroups>'
                                  f'{Network.groups}</ZoneGroups></ZoneGroupState>'},
            'GetTransportInfo': {'CurrentTransportState': 'STOPPED',
                                 'CurrentTransportStatus': 'OK', 'CurrentSpeed': '1'},
        }[action]
    monkeypatch.setattr(Service, 'send_command', send_command)
    monkeypatch.setattr('src.zone.reachable',
                        lambda speaker, timeout=2.0: speaker.ip_address not in Network.dead)
    return Network


def check(keeper, speaker):
    return keeper.check(lambda: speaker, lambda _: False)


def test_unrelated_dead_speaker_is_not_asked(network):
    network.groups = group(1, member(1), member(2)) + group(9, member(9))
    network.dead = {'192.0.2.9'}
    keeper = ZoneKeeper()
    assert check(keeper, soco.SoCo('192.0.2.1')) is None
    assert set(keeper.members) == {'R1', 'R2'}


def test_stereo_pair_counts_as_one_speaker(network):
    """The second speaker of a pair is invisible and must never be joined by itself"""
    pair = member(3), member(4, 'Invisible="1"')
    network.groups = group(1, member(1), *pair)
    keeper, leader = ZoneKeeper(), soco.SoCo('192.0.2.1')
    check(keeper, leader)
    assert set(keeper.members) == {'R1', 'R3'}

    network.dead = {'192.0.2.3', '192.0.2.4'}
    network.groups = group(1, member(1))
    assert check(keeper, leader) is None
    network.dead = set()
    network.groups = group(1, member(1)) + group(3, *pair)
    assert [speaker.uid for speaker in check(keeper, leader).join] == ['R3']


def test_group_without_its_coordinator_is_ignored(network):
    network.groups = group(1, member(1), member(2))
    keeper, leader = ZoneKeeper(), soco.SoCo('192.0.2.1')
    check(keeper, leader)
    network.groups = group(1, member(1)) + group(8, member(2))
    assert check(keeper, leader) is None
    assert 'R2' in keeper.missing
