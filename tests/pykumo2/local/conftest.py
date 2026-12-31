"""Let the local I/O tests open 127.0.0.1 sockets.

The Home Assistant test plugin disables socket.socket in pytest_runtest_setup.
This fixture runs after that hook and turns sockets back on for this package
only. Host checks in the plugin still refuse anything other than loopback.
"""

import pytest
import pytest_socket


@pytest.fixture(autouse=True)
def _enable_loopback_sockets() -> None:
    pytest_socket.enable_socket()
