"""Shared test setup: no test may contact the network to look for a speaker."""

import os
import tempfile

import src.zone

# No test may write to the home folder
os.environ.setdefault('DATAPATH', tempfile.mkdtemp(prefix='tinysonos-test-'))

# Tests also run in the container, where playlists must be in a volume
os.environ.pop('TINYSONOS_CONTAINER', None)

# At import, because test_controller_quick.py runs while pytest collects the tests
src.zone.reachable = lambda speaker, timeout=2.0: speaker.ip_address is not None and speaker.online
