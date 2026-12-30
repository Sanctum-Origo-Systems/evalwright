"""evalwright: a local agent runtime that drafts code reviews and leaves every decision to you."""

from importlib.metadata import version as _version

# From the installed metadata, so pyproject.toml is the one place the version is set. The
# package is always installed (uv installs it editable for development); importing it from a
# bare source tree fails on purpose rather than reporting a made-up version.
__version__ = _version("evalwright")

API_VERSION = 1
"""Major version of the control-plane API. Every response carries it as ``api``."""

SCHEMA_VERSION = 3
"""Database schema version the package expects. Raised by each new migration."""
