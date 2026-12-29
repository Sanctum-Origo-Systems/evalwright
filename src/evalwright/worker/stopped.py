"""The exception by which a signal ends the worker.

It isn't in ``__main__.py``: ``python -m`` runs that file under another name, so a class that
another module imports from it wouldn't be the one that is raised.
"""


class Stopped(SystemExit):
    """SIGTERM or SIGHUP ended the worker. Code that fails a ``sys.exit()`` must let this pass."""
