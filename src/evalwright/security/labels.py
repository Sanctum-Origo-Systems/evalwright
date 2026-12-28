"""The label of a new task, from its source's host and visibility (SPEC.md#labels-and-endpoints)."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase

from evalwright.core.types import TaskLabel
from evalwright.drivers.base import Visibility

_ORDER = (TaskLabel.PUBLIC, TaskLabel.WORK_CONFIDENTIAL, TaskLabel.PRIVATE)  # the lowest first


@dataclass(frozen=True)
class Derived:
    """A label, and what gave it."""

    label: TaskLabel
    rule: str  # the rule's id, "proof:public" or "unknown", for labels.rule


def rank(label: TaskLabel) -> int:
    """The label's place in the order, from 0 for ``public``.

    Compare labels only by this: they are text, so ``<`` on two of them goes by their letters.
    """
    return _ORDER.index(label)


def host_label(host: str | None, rules: Sequence[Mapping[str, object]]) -> Derived | None:
    """The highest label above ``public`` whose rule matches ``host``, or None.

    ``rules`` are the config's ``labels.rules``. Of several with the same label, the first counts.
    A ``public`` rule adds nothing: that label needs the driver's proof, which is enough by itself.
    """
    if host is None:
        return None
    matched = [
        Derived(TaskLabel(rule["label"]), rule["id"])
        for rule in rules
        if _matches(rule["match"], host)
    ]
    above_public = [derived for derived in matched if derived.label is not TaskLabel.PUBLIC]
    return max(above_public, key=lambda derived: rank(derived.label), default=None)


def derive(matched: Derived | None, visibility: Visibility) -> Derived:
    """What ``host_label`` found, or else ``public`` with proof and ``private`` without."""
    if matched is not None:
        return matched
    if visibility == "public":
        return Derived(TaskLabel.PUBLIC, "proof:public")
    return Derived(TaskLabel.PRIVATE, "unknown")


def _matches(match: Mapping[str, str], host: str) -> bool:
    """Whether a rule's ``match`` is for this host. With a ``path``, it is for files on disk."""
    if "host" not in match or "path" in match:
        return False
    return fnmatchcase(host.lower(), match["host"].lower())
