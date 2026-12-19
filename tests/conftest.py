"""Shared test setup: no test may contact the network to look for a speaker."""

import pytest


@pytest.fixture(autouse=True)
def reachable(monkeypatch):
    monkeypatch.setattr('src.zone.reachable', lambda speaker, timeout=2.0: speaker.online)
