"""Shared test setup: no test may contact the network to look for a speaker."""

import src.zone

# At import, because test_controller_quick.py runs while pytest collects the tests
src.zone.reachable = lambda speaker, timeout=2.0: speaker.online
