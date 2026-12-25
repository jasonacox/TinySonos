"""
Optional PIN for everything that changes what TinySonos keeps, such as playlists.
"""

import hmac
import re
import threading
import time


class Pin:
    """Checks the PIN. Without one, everything is allowed."""

    TRIES = 5       # Wrong PINs in a row before a device has to wait
    WAIT = 60       # Seconds

    def __init__(self, pin: str = ''):
        self._pin = (pin or '').strip()
        # A PIN that nobody can enter must not leave everything open
        self.valid = not self._pin or bool(re.fullmatch('[0-9]{4,12}', self._pin))
        self._lock = threading.Lock()
        self._wrong = {}    # Device -> (wrong PINs in a row, time of the last one)

    @property
    def needed(self) -> bool:
        return bool(self._pin)

    def refuse(self, given: str, device: str):
        """Return why this PIN is not accepted, or None if it is"""
        if not self._pin:
            return None
        if not given:
            return 'Enter the PIN'
        with self._lock:
            now = time.monotonic()
            self._wrong = {who: tries for who, tries in self._wrong.items() if now - tries[1] < self.WAIT}
            count = self._wrong.get(device, (0, 0))[0]
            if count >= self.TRIES:
                return 'Too many wrong PINs. Wait a minute.'
            if self.valid and hmac.compare_digest(given.encode(), self._pin.encode()):
                self._wrong.pop(device, None)
                return None
            self._wrong[device] = (count + 1, now)
            return 'Wrong PIN'
