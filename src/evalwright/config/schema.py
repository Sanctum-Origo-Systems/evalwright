"""The shape of a complete config document (SPEC.md#config), and ``validate``, which checks it.

A message names the path that is wrong but not its value: an endpoint's ``env`` may be private.
The exceptions are a rule's or an endpoint's ``id`` and the numbers of two fields that contradict
each other.
"""

import re
from collections.abc import Callable, Iterable

from evalwright.core.types import TaskLabel


class ConfigError(Exception):
    """A config document that breaks the schema. The message is one line."""


# The variables that each turn on a cloud model provider (SPEC.md#provider-switches), in
# alphabetical order. A new provider is one more line here.
PROVIDER_SWITCHES = (
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_VERTEX",
)

# Raises ConfigError if the value, found at the dotted path, is wrong.
type Check = Callable[[object, str], None]


def _refuse(path: str, problem: str) -> ConfigError:
    return ConfigError(f"config: {path or 'the document'} {problem}")


def _one_line(text: str) -> str:
    """Free text with line breaks and the like escaped, so the message stays on one line."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def _join(path: str, key: object) -> str:
    name = _one_line(str(key))
    return f"{path}.{name}" if path else name


def _string(value: object, path: str) -> None:
    if not isinstance(value, str):
        raise _refuse(path, "must be a string")


def _boolean(value: object, path: str) -> None:
    if not isinstance(value, bool):
        raise _refuse(path, "must be true or false")


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _positive(value: object, path: str) -> None:
    if not _is_int(value) or value < 1:
        raise _refuse(path, "must be a whole number, 1 or more")


def _not_negative(value: object, path: str) -> None:
    if not _is_int(value) or value < 0:
        raise _refuse(path, "must be a whole number, 0 or more")


def _version(value: object, path: str) -> None:
    if not _is_int(value) or value != 1:
        raise _refuse(path, "must be 1")


def _time_of_day(value: object, path: str) -> None:
    # Unquoted, YAML reads 10:00 as the number 600.
    if not isinstance(value, str) or not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", value):
        raise _refuse(path, 'must be a quoted "HH:MM" time')


def _one_of(names: Iterable[str]) -> Check:
    allowed = tuple(names)

    def check(value: object, path: str) -> None:
        if value not in allowed:
            raise _refuse(path, f"must be one of: {', '.join(allowed)}")

    return check


def _list_of(item: Check) -> Check:
    def check(value: object, path: str) -> None:
        if not isinstance(value, list):
            raise _refuse(path, "must be a list")
        for index, element in enumerate(value):
            item(element, f"{path}[{index}]")

    return check


def _mapping(required: dict[str, Check], optional: dict[str, Check] | None = None) -> Check:
    """A mapping with every ``required`` key, any ``optional`` one and no other."""
    checks = required | (optional or {})

    def check(value: object, path: str) -> None:
        if not isinstance(value, dict):
            raise _refuse(path, "must be a mapping")
        for key in value:
            if key not in checks:
                raise ConfigError(f"config: unknown key '{_join(path, key)}'")
        for key in required:
            if key not in value:
                raise ConfigError(f"config: missing key '{_join(path, key)}'")
        for key, element in value.items():
            checks[key](element, _join(path, key))

    return check


def _string_map(value: object, path: str) -> None:
    """A mapping of string to string, with any keys."""
    if not isinstance(value, dict):
        raise _refuse(path, "must be a mapping")
    for key, element in value.items():
        _string(key, _join(path, key))
        _string(element, _join(path, key))


# What a bare host can't have, each with what the message says. The first one found is reported.
_NOT_IN_A_HOST = (
    (r"\s", "must have no white space"),
    (r"[^\x00-\x7f]", "must be ASCII, so use the xn-- form of the name"),
    (r"://", "must have no scheme"),
    (r"@", "must have no user part"),
    (r"/", "must have no slash"),
    # In an IPv6 address, a glob would read the brackets as a set of characters.
    (r":", "must have no colon, so no port and no IPv6 address"),
    (r"\.\Z", "must not end with a dot"),
)


def _bare_host(value: object, path: str, *, glob: bool = False) -> None:
    """A host as a source has it, or with ``glob`` a pattern for one. Another form never matches."""
    right = "write a bare host such as code.example.test" + (" or *.example.test" if glob else "")
    if not isinstance(value, str):
        raise _refuse(path, f"must be a string: {right}")
    if not value:
        raise _refuse(path, f"must not be empty: {right}")
    for wrong, problem in _NOT_IN_A_HOST:
        if re.search(wrong, value):
            raise _refuse(path, f"{problem}: {right}")
    if not glob and re.search(r"[*?\[\]!]", value):
        raise _refuse(path, f"must have no glob character: {right}")
    if not re.fullmatch(r"[A-Za-z0-9._*?\[\]!-]+", value):
        also = " and the glob characters * ? [ ] !" if glob else ""
        raise _refuse(path, f"must have only letters, digits, '.', '-', '_'{also}: {right}")


def _github_host(value: object, path: str) -> None:
    if not isinstance(value, str) or value.lower() != "github.com":
        problem = "must be github.com: a pull request on another host can't be proven public"
        raise _refuse(path, problem)


def _any(value: object, path: str) -> None:
    """Any value, for a key that is checked elsewhere."""


_label = _one_of(TaskLabel)

_rule_shape = _mapping(
    {
        "id": _string,
        "match": _mapping({}, {"path": _string, "host": _any}),  # _rule checks the host
        "label": _label,
    }
)


def _rule(value: object, path: str) -> None:
    """A label rule. A message about its host also names the rule's ``id``."""
    _rule_shape(value, path)
    match, path = value["match"], f"{path}.match"
    if not match:
        raise _refuse(path, "must have a path or a host")
    if "host" not in match:
        return
    named = f"(id '{_one_line(value['id'])}')"
    # A source on a host has no path on this disk, so the two together never match.
    if "path" in match:
        raise _refuse(f"{path} {named}", "must have a path or a host, not both: write two rules")
    _bare_host(match["host"], f"{path}.host {named}", glob=True)


_document = _mapping(
    {
        "version": _version,
        "scheduler": _mapping(
            {
                "workers": _positive,
                "tick_seconds": _positive,
                "lease_heartbeat_minutes": _positive,
                "lease_ttl_minutes": _positive,
                "retries": _not_negative,  # 0 means one attempt only
                "backoff_minutes": _list_of(_positive),
            }
        ),
        # That a class may lower these but not raise them is the class loader's check (FR-11).
        "bounds": _mapping({"wall_clock_minutes": _positive, "turn_cap": _positive}),
        "retention": _mapping(
            {
                "work_on_failure_days": _positive,
                "artifacts_days": _mapping({label.value: _positive for label in TaskLabel}),
                "cache_cap_gb": _positive,
                "total_cap_gb": _positive,
                "sweep_time": _time_of_day,
            }
        ),
        "labels": _mapping(
            {
                "unknown": _string,  # its one allowed value is _refuse_unsafe's check
                "public_requires_proof": _boolean,
                "rules": _list_of(_rule),
            }
        ),
        "endpoints": _list_of(
            _mapping(
                {
                    "id": _string,
                    "harness": _string,
                    "auth": _one_of(("subscription_login", "cloud_profile")),
                    "labels": _list_of(_label),
                },
                {
                    "env": _string_map,
                    "classes": _list_of(_one_of(("research", "mr_review"))),
                },
            )
        ),
        # The one allowed value of sandbox is _refuse_unsafe's check too.
        "harness": _mapping(
            {"claude_code": _mapping({"tested_version": _string, "sandbox": _string})}
        ),
        "drivers": _mapping(
            {
                "github": _mapping({"cli": _string, "hosts": _list_of(_github_host)}),
                "gitlab": _mapping({"cli": _string, "hosts": _list_of(_bare_host)}),
            }
        ),
        "signing": _mapping({"key_store": _string, "key_id": _string, "public_key": _string}),
        "notes": _mapping({"enabled": _boolean}),
    },
    {"socket": _string, "db": _string},
)


def _refuse_unsafe(doc: dict) -> None:
    """Refuse a value that would weaken a rule of SPEC.md."""
    # Lowering a label needs a signature, so config can't do it for every unmatched source.
    if doc["labels"]["unknown"] != TaskLabel.PRIVATE:
        raise _refuse("labels.unknown", f"must be {TaskLabel.PRIVATE}")
    # A typo, or "off", must not turn into a run without its sandbox.
    if doc["harness"]["claude_code"]["sandbox"] != "auto":
        raise _refuse("harness.claude_code.sandbox", "must be auto")


def _refuse_no_provider(endpoints: list[dict]) -> None:
    """Refuse a ``cloud_profile`` endpoint whose ``env`` turns no cloud provider on.

    The harness would silently use whatever login it finds, maybe that of another account.
    """
    for index, endpoint in enumerate(endpoints):
        if endpoint["auth"] != "cloud_profile":
            continue
        env = endpoint.get("env", {})
        values = [env.get(name, "").lower() for name in PROVIDER_SWITCHES]
        if not any(value in ("1", "true", "yes", "on") for value in values):
            raise _refuse(
                f"endpoints[{index}].env (id '{_one_line(endpoint['id'])}')",
                f'must turn on a cloud provider: set one of {", ".join(PROVIDER_SWITCHES)} to "1"',
            )


def _refuse_repeated_ids(items: list[dict], path: str) -> None:
    first: dict[str, int] = {}
    for index, item in enumerate(items):
        earlier = first.setdefault(item["id"], index)
        if earlier != index:
            raise _refuse(
                f"{path}[{index}].id",
                f"must be unique: {path}[{earlier}] is also '{_one_line(item['id'])}'",
            )


def _refuse_contradictions(doc: dict) -> None:
    """Refuse values that are each fine alone but not together."""
    scheduler, retention = doc["scheduler"], doc["retention"]
    # Otherwise a healthy worker loses its lease between two heartbeats.
    heartbeat, ttl = scheduler["lease_heartbeat_minutes"], scheduler["lease_ttl_minutes"]
    if heartbeat >= ttl:
        raise _refuse(
            "scheduler.lease_heartbeat_minutes",
            f"must be less than scheduler.lease_ttl_minutes: {heartbeat} is not less than {ttl}",
        )
    # Otherwise a retry has no delay to use. Spare delays do no harm.
    delays, retries = len(scheduler["backoff_minutes"]), scheduler["retries"]
    if delays < retries:
        raise _refuse(
            "scheduler.backoff_minutes",
            f"must have a delay for each of scheduler.retries: {delays} is fewer than {retries}",
        )
    cache, total = retention["cache_cap_gb"], retention["total_cap_gb"]
    if cache > total:
        raise _refuse(
            "retention.cache_cap_gb",
            f"must not be more than retention.total_cap_gb: {cache} is more than {total}",
        )
    _refuse_repeated_ids(doc["labels"]["rules"], "labels.rules")
    _refuse_repeated_ids(doc["endpoints"], "endpoints")


def validate(doc: dict) -> None:
    """Check a complete, merged config document, without changing it.

    Raises ``ConfigError``, naming the dotted path, for the first unknown key, missing key, or
    wrong type or value. Only a document of the right shape is then checked for values that are
    unsafe or contradict each other.
    """
    _document(doc, "")
    _refuse_unsafe(doc)
    _refuse_no_provider(doc["endpoints"])
    _refuse_contradictions(doc)
