"""evalwright: a local agent runtime with built-in evals."""

from importlib.metadata import version as _version

__version__ = _version("evalwright")

API_VERSION = 1
"""Major version of the control-plane API. Every response carries it as ``api``."""

SCHEMA_VERSION = 1
"""Database schema version the package expects. Raised by each new migration."""
