"""The built-in defaults match SPEC.md#config, and ``validate`` refuses what the schema doesn't."""

import copy
import re
from importlib.resources import files
from pathlib import Path

import pytest
import yaml

from evalwright.config.schema import ConfigError, validate

ROOT = Path(__file__).resolve().parents[2]
SRC_FILES = sorted((ROOT / "src").rglob("*.py"))
DEFAULTS = (files("evalwright.config") / "defaults.yaml").read_text(encoding="utf-8")

ABSENT = object()  # as a value for _set: delete the key


@pytest.fixture
def doc() -> dict:
    """A fresh copy of the defaults, to break."""
    return yaml.safe_load(DEFAULTS)


def _spec_block() -> str:
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    section = re.search(r"^## Config\n(.*?)^## ", spec, re.M | re.S)
    assert section, "section Config not found in SPEC.md"
    [block] = re.findall(r"```yaml\n(.*?)```", section.group(1), re.S)
    return block


def _set(doc: dict, path: str, value: object) -> None:
    """Set, or delete, the value at a dotted path such as ``labels.rules[0].label``."""
    *parents, last = [int(i) if i else name for name, i in re.findall(r"(\w+)|\[(\d+)\]", path)]
    target = doc
    for part in parents:
        target = target[part]
    if value is ABSENT:
        del target[last]
    else:
        target[last] = value


def _error(doc: object) -> str:
    """The message ``validate`` refuses ``doc`` with, which is always one ``config:`` line."""
    with pytest.raises(ConfigError) as caught:
        validate(doc)
    message = str(caught.value)
    assert message.startswith("config: ")
    assert len(message.splitlines()) == 1
    return message


def test_the_defaults_are_the_spec_block_and_valid(doc):
    assert DEFAULTS == _spec_block()
    assert doc == yaml.safe_load(_spec_block())
    assert doc["harness"]["claude_code"]["tested_version"] == "0.0.0"
    before = copy.deepcopy(doc)
    assert validate(doc) is None
    assert doc == before


@pytest.mark.parametrize(
    "path",
    [
        "colour",
        "scheduler.wokers",
        "retention.artifacts_days.secret",
        "harness.claude_code.version",
        "endpoints[0].colour",
        "labels.rules[0].match.pth",
        "labels.rules[1].match.pth",
    ],
)
def test_an_unknown_key_is_refused_with_its_path(doc, path):
    _set(doc, path, 1)
    assert _error(doc) == f"config: unknown key '{path}'"


def test_an_unknown_key_that_is_not_plain_text_still_gives_one_line(doc):
    doc["a\nb"] = 1
    assert _error(doc) == r"config: unknown key 'a\nb'"
    del doc["a\nb"]
    doc["notes"][True] = 1  # what YAML makes of an unquoted `on:`
    assert _error(doc) == "config: unknown key 'notes.True'"


@pytest.mark.parametrize(
    "path",
    [
        "version",
        "retention",
        "scheduler.workers",
        "endpoints[0].id",
        "endpoints[0].harness",
        "endpoints[0].auth",
        "endpoints[0].labels",
        "labels.rules[1].id",
        "labels.rules[1].match",
        "labels.rules[1].label",
    ],
)
def test_a_missing_required_key_is_refused_with_its_path(doc, path):
    _set(doc, path, ABSENT)
    assert _error(doc) == f"config: missing key '{path}'"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("version", 2),
        ("version", True),
        ("version", "1"),
        ("scheduler.workers", "1"),
        ("scheduler.workers", True),
        ("scheduler.workers", 1.5),
        ("scheduler.workers", 0),
        ("scheduler.tick_seconds", -30),
        ("scheduler.retries", -1),
        ("scheduler.backoff_minutes", 5),
        ("bounds.turn_cap", 0),
        ("retention", "forever"),
        ("retention", None),
        ("retention.cache_cap_gb", 0),
        ("retention.artifacts_days.private", 0),
        ("retention.sweep_time", "25:00"),
        ("retention.sweep_time", "9:00"),
        ("retention.sweep_time", "09:60"),
        ("retention.sweep_time", "09:00\n"),
        ("retention.sweep_time", 600),
        ("labels.unknown", "secret"),
        ("labels.unknown", ["private"]),
        ("labels.public_requires_proof", "true"),
        ("labels.public_requires_proof", 1),
        ("labels.rules", "none"),
        ("labels.rules[0]", "downloads"),
        ("labels.rules[0].label", "secret"),
        ("labels.rules[0].match", {}),
        ("labels.rules[0].match.path", 1),
        ("endpoints", {}),
        ("endpoints[0].auth", "api_key"),
        ("endpoints[0].labels", "public"),
        ("endpoints[0].env", ["REGION"]),
        ("harness.claude_code.tested_version", 2.1),
        ("socket", 1),
        ("db", False),
    ],
)
def test_a_wrong_type_or_value_is_refused_with_its_path(doc, path, value):
    _set(doc, path, value)
    assert _error(doc).startswith(f"config: {path} must ")


@pytest.mark.parametrize(
    ("path", "value", "named"),
    [
        ("scheduler.backoff_minutes", [1, "5", 25], "scheduler.backoff_minutes[1]"),
        ("scheduler.backoff_minutes", [1, 5, 0], "scheduler.backoff_minutes[2]"),
        ("endpoints[0].labels", ["public", "secret"], "endpoints[0].labels[1]"),
        ("endpoints[0].classes", ["research", "chat"], "endpoints[0].classes[1]"),
        ("endpoints[0].env", {"REGION": 1}, "endpoints[0].env.REGION"),
        ("endpoints[0].env", {1: "region-1"}, "endpoints[0].env.1"),
        ("drivers.gitlab.hosts", [1], "drivers.gitlab.hosts[0]"),
    ],
)
def test_a_wrong_item_is_refused_with_its_own_path(doc, path, value, named):
    _set(doc, path, value)
    assert _error(doc).startswith(f"config: {named} must ")


@pytest.mark.parametrize("value", [None, [], "version: 1"])
def test_a_document_that_is_not_a_mapping_is_refused(value):
    assert _error(value) == "config: the document must be a mapping"


def test_a_message_never_repeats_the_value(doc):
    doc["endpoints"][0]["env"] = {"PROFILE": ["example-value"]}
    assert "example-value" not in _error(doc)


def test_optional_keys_are_accepted(doc):
    doc["socket"] = "/tmp/evalwright.sock"
    doc["db"] = "/tmp/evalwright.db"
    doc["endpoints"][0]["env"] = {"REGION": "region-1"}
    doc["endpoints"][0]["classes"] = ["research", "mr_review"]
    doc["endpoints"].append(
        {
            "id": "cloud",
            "harness": "claude_code",
            "auth": "cloud_profile",
            "labels": ["public", "work_confidential"],
        }
    )
    doc["labels"]["rules"] += [
        {"id": "host", "match": {"host": "git.example.com"}, "label": "work_confidential"},
        {"id": "both", "match": {"host": "*.example.com", "path": "team/**"}, "label": "private"},
    ]
    before = copy.deepcopy(doc)
    assert validate(doc) is None
    assert doc == before


def test_any_positive_bounds_are_accepted(doc):
    doc["bounds"] = {"wall_clock_minutes": 1, "turn_cap": 100_000}
    assert validate(doc) is None


def test_zero_retries_are_accepted(doc):
    doc["scheduler"] |= {"retries": 0, "backoff_minutes": []}
    assert validate(doc) is None


RULE = {"id": "downloads", "match": {"host": "git.example.com"}, "label": "private"}
ENDPOINT = {"id": "claude-max", "harness": "other", "auth": "cloud_profile", "labels": []}

# Each value has the right shape, and is wrong only next to SPEC.md or the rest of the defaults:
# the path to set, the value, and the message after "config: ".
UNSAFE_OR_CONTRADICTORY = [
    ("labels.unknown", "public", "labels.unknown must be private"),
    ("labels.unknown", "work_confidential", "labels.unknown must be private"),
    ("harness.claude_code.sandbox", "off", "harness.claude_code.sandbox must be auto"),
    ("harness.claude_code.sandbox", "atuo", "harness.claude_code.sandbox must be auto"),
    (
        "scheduler.lease_heartbeat_minutes",
        25,
        "scheduler.lease_heartbeat_minutes must be less than scheduler.lease_ttl_minutes: "
        "25 is not less than 25",
    ),
    (
        "scheduler.lease_heartbeat_minutes",
        26,
        "scheduler.lease_heartbeat_minutes must be less than scheduler.lease_ttl_minutes: "
        "26 is not less than 25",
    ),
    (
        "scheduler.backoff_minutes",
        [1, 5],
        "scheduler.backoff_minutes must have a delay for each of scheduler.retries: "
        "2 is fewer than 3",
    ),
    (
        "retention.cache_cap_gb",
        21,
        "retention.cache_cap_gb must not be more than retention.total_cap_gb: 21 is more than 20",
    ),
    (
        "labels.rules",
        [RULE, RULE | {"id": "other"}, RULE],
        "labels.rules[2].id must be unique: labels.rules[0] is also 'downloads'",
    ),
    (
        "endpoints",
        [ENDPOINT, ENDPOINT | {"id": "other"}, ENDPOINT],
        "endpoints[2].id must be unique: endpoints[0] is also 'claude-max'",
    ),
]


@pytest.mark.parametrize(("path", "value", "message"), UNSAFE_OR_CONTRADICTORY)
def test_an_unsafe_or_contradictory_value_is_refused_with_its_path(doc, path, value, message):
    _set(doc, path, value)
    assert _error(doc) == f"config: {message}"


@pytest.mark.parametrize(("path", "value", "message"), UNSAFE_OR_CONTRADICTORY)
def test_a_shape_error_is_reported_first(doc, path, value, message):
    _set(doc, path, value)
    doc["notes"]["enabled"] = "no"  # the last key, so every other shape check runs before it
    assert _error(doc) == "config: notes.enabled must be true or false"


def test_a_repeated_id_that_is_not_plain_text_still_gives_one_line(doc):
    doc["endpoints"] = [ENDPOINT | {"id": "a\nb", "env": {"PROFILE": "example-value"}}] * 2
    message = _error(doc)
    assert message.endswith(r"endpoints[0] is also 'a\nb'")
    assert "example-value" not in message


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("scheduler.lease_heartbeat_minutes", 24),
        ("scheduler.backoff_minutes", [1, 5, 25, 60]),
        ("retention.cache_cap_gb", 20),
        ("endpoints", []),
        ("endpoints[0].id", "downloads"),  # also a rule's id: only ids in one list must differ
        ("labels.public_requires_proof", False),
    ],
)
def test_a_value_at_the_edge_is_accepted(doc, path, value):
    _set(doc, path, value)
    assert validate(doc) is None


def test_yaml_is_only_read_with_safe_load():
    assert SRC_FILES
    unsafe = [
        path.relative_to(ROOT).as_posix()
        for path in SRC_FILES
        if re.search(r"yaml\.load\(|yaml\.Loader", path.read_text(encoding="utf-8"))
    ]
    assert unsafe == []
