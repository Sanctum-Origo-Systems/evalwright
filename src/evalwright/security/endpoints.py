"""Which endpoint of the config may run a task (SPEC.md#labels-and-endpoints)."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

from evalwright.config.load import Config
from evalwright.core.errors import ErrorCode, EvalwrightError
from evalwright.core.types import TaskLabel

# It names no endpoint: which one may take public tasks is the user's choice.
_NO_PUBLIC = (
    "no endpoint takes the label public: add it to the labels of one in config.local.yaml, "
    "restart the daemon, then add the task again"
)


@dataclass(frozen=True)
class Endpoint:
    """An entry of the config's ``endpoints``."""

    id: str
    harness: str
    auth: str
    labels: tuple[TaskLabel, ...]
    classes: tuple[str, ...] | None  # None: every class
    env: Mapping[str, str] = field(repr=False)  # may be private


def endpoints(config: Config) -> tuple[Endpoint, ...]:
    """The endpoints of ``config``, in its order."""
    return tuple(
        Endpoint(
            id=entry["id"],
            harness=entry["harness"],
            auth=entry["auth"],
            labels=tuple(TaskLabel(label) for label in entry["labels"]),
            classes=entry.get("classes"),
            env=entry.get("env", MappingProxyType({})),
        )
        for entry in config.data["endpoints"]
    )


def allows(endpoint: Endpoint, label: TaskLabel, class_: str) -> bool:
    """Whether the endpoint lists this very label, not a higher or lower one, and the class."""
    return label in endpoint.labels and (endpoint.classes is None or class_ in endpoint.classes)


def choose(
    endpoints: Sequence[Endpoint],
    label: TaskLabel,
    class_: str,
    passed: Callable[[Endpoint], bool],
) -> Endpoint:
    """The first endpoint that allows the label and the class and whose self-test passed.

    ``passed`` is asked in order, only about endpoints that allow the task, until one has passed.
    An exception from it is not caught, so a check that can't run never counts as a pass.

    Raises ``LABEL_BLOCKED`` if no endpoint allows the task, and ``SELFTEST_REQUIRED`` if some do
    but none has passed.
    """
    allowed = [endpoint for endpoint in endpoints if allows(endpoint, label, class_)]
    if not allowed:
        hint = f"no endpoint in the config allows {label} for {class_}"
        listed = any(label in endpoint.labels for endpoint in endpoints)
        if label == TaskLabel.PUBLIC and not listed:
            hint = _NO_PUBLIC
        raise EvalwrightError(
            ErrorCode.LABEL_BLOCKED,
            "no endpoint allows the task",
            {"check": "endpoint_label", "hint": hint},
        )
    for endpoint in allowed:
        if passed(endpoint):
            return endpoint
    raise EvalwrightError(
        ErrorCode.SELFTEST_REQUIRED,
        "no endpoint that allows the task has passed its self-test",
        {
            "check": "selftest_present",
            "hint": f"run: evalwright doctor --live --endpoint {allowed[0].id}",
        },
    )
