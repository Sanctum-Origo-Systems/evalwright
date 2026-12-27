"""The worker processes of the socket race test in ``daemon/test_listener.py``.

A module of its own, so that a spawned process can import it: ``tests`` is on ``sys.path``, while
pytest imports the test files themselves by path.
"""

from multiprocessing.connection import Connection
from multiprocessing.synchronize import Barrier, Event
from pathlib import Path

from evalwright.daemon.listener import DaemonRunningError, bind_listener

WAIT_SECONDS = 30
WON = "won"
RUNNING = "already running"


def contend(paths: list[Path], barrier: Barrier, sender: Connection, checked: Event) -> None:
    """Bind each path at the same moment as the other workers, then send one outcome per path.

    The listeners stay open until ``checked`` is set, as they would in a running daemon.
    """
    listeners = []
    outcomes = []
    for path in paths:
        barrier.wait(WAIT_SECONDS)
        try:
            listeners.append(bind_listener(path))
            outcomes.append(WON)
        except DaemonRunningError:
            outcomes.append(RUNNING)
        except Exception as error:
            outcomes.append(repr(error))
    sender.send(outcomes)
    checked.wait(WAIT_SECONDS)
    for listener in listeners:
        listener.close()
