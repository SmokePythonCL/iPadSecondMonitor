"""Short-lived D-Bus connections for threads other than the GLib one."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


@contextmanager
def private_session_bus() -> Iterator[Any]:
    """Open a session bus connection of our own, for blocking calls only.

    libdbus ends the whole process when a bus connection closes while a main loop is watching it, so
    this one is kept away from the loop and told not to.
    """
    import dbus
    import dbus.mainloop

    bus = dbus.SessionBus(private=True, mainloop=dbus.mainloop.NULL_MAIN_LOOP)
    bus.set_exit_on_disconnect(False)
    try:
        yield bus
    finally:
        bus.close()
