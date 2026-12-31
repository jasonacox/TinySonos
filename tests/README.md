# TinySonos Tests

No test needs a speaker, and none contacts the network to look for one.

```bash
pip install -r requirements-dev.txt
python -m pytest
```

`test_web.py` needs [Node.js](https://nodejs.org) for some of its tests and skips them without it.

- Each `test_*.py` tests the file in `src/` with that name. `test_monitor.py` and `test_queue.py` are about the [controller](../src/controller.py), `test_server.py` is about the [web server](../server.py), and `test_web.py` with `page.js` about the page.
- `mock_sonos.py` is a simulated speaker, and `test_zone.py` has a whole house of them.
- `conftest.py` keeps the tests away from the network and from your home folder.
