"""The built-in defaults match SPEC.md#config, and ``validate`` refuses what the schema doesn't."""

import copy
import re
from importlib.resources import files
from pathlib import Path

import pytest
import yaml

from evalwright.config.schema import PROVIDER_SWITCHES, ConfigError, validate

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
            "env": {"CLAUDE_CODE_USE_BEDROCK": "1"},
        }
    )
    doc["labels"]["rules"] += [
        {"id": "host", "match": {"host": "git.example.com"}, "label": "work_confidential"},
        {"id": "path", "match": {"path": "~/team/**"}, "label": "private"},
    ]
    before = copy.deepcopy(doc)
    assert validate(doc) is None
    assert doc == before


BARE = "write a bare host such as code.example.test"
NOT_A_HOST = [
    ("code.example.test:8443", "must have no colon, so no port and no IPv6 address"),
    ("[2001:db8::1]", "must have no colon, so no port and no IPv6 address"),
    ("https://code.example.test", "must have no scheme"),
    ("git@code.example.test", "must have no user part"),
    ("code.example.test/", "must have no slash"),
    ("code.example.test.", "must not end with a dot"),
    (" code.example.test", "must have no white space"),
    ("code.example.test ", "must have no white space"),
    ("code.example.test\n", "must have no white space"),
    ("code.example.test\u00a0", "must have no white space"),
    ("", "must not be empty"),
    (8443, "must be a string"),
    (None, "must be a string"),
    (["code.example.test"], "must be a string"),
    ("cödé.example.test", "must be ASCII, so use the xn-- form of the name"),
    ("\u212aode.example.test", "must be ASCII, so use the xn-- form of the name"),  # Kelvin sign
]


@pytest.mark.parametrize(("host", "problem"), NOT_A_HOST, ids=ascii)
def test_a_value_that_is_not_a_bare_host_is_refused_in_a_rule(doc, host, problem):
    doc["labels"]["rules"].append({"id": "code", "match": {"host": host}, "label": "private"})
    assert _error(doc) == (
        f"config: labels.rules[2].match.host (id 'code') {problem}: {BARE} or *.example.test"
    )


@pytest.mark.parametrize(("host", "problem"), NOT_A_HOST, ids=ascii)
def test_a_value_that_is_not_a_bare_host_is_refused_in_the_gitlab_hosts(doc, host, problem):
    doc["drivers"]["gitlab"]["hosts"] = ["git.example.test", host]
    assert _error(doc) == f"config: drivers.gitlab.hosts[1] {problem}: {BARE}"


@pytest.mark.parametrize("character", ["\0", "\\", "%", "^", ",", "{", "#"], ids=ascii)
def test_a_host_with_any_other_character_is_refused(doc, character):
    host = f"code{character}.example.test"
    only = "must have only letters, digits, '.', '-', '_'"
    doc["drivers"]["gitlab"]["hosts"] = [host]
    assert _error(doc) == f"config: drivers.gitlab.hosts[0] {only}: {BARE}"
    doc["labels"]["rules"][0]["match"] = {"host": host}  # checked before the drivers
    assert _error(doc) == (
        f"config: labels.rules[0].match.host (id 'downloads') {only} "
        f"and the glob characters * ? [ ] !: {BARE} or *.example.test"
    )


@pytest.mark.parametrize(
    "host",
    ["*", "*.example.test", "code-?.example.test", "code[0-9].example.test", "[!a]_b.example.test"],
)
def test_a_glob_is_accepted_in_a_rule_and_refused_in_the_gitlab_hosts(doc, host):
    doc["labels"]["rules"][0]["match"] = {"host": host}
    assert validate(doc) is None
    doc["drivers"]["gitlab"]["hosts"] = [host]
    assert _error(doc) == f"config: drivers.gitlab.hosts[0] must have no glob character: {BARE}"


@pytest.mark.parametrize("host", ["Code.Example.Test", "code_1.example.test", "xn--cd-fka", "a"])
def test_a_bare_host_is_accepted_in_both_settings(doc, host):
    doc["labels"]["rules"][0]["match"] = {"host": host}
    doc["drivers"]["gitlab"]["hosts"] = [host]
    assert validate(doc) is None


@pytest.mark.parametrize(
    "host",
    [
        *("github.example.test", "*", "*.github.com", "www.github.com", "github.com:443"),
        *("github.com.", "github.com\n", "g\u0131thub.com", "", 1, None),
    ],
    ids=ascii,
)
def test_only_github_com_is_accepted_in_the_github_hosts(doc, host):
    doc["drivers"]["github"]["hosts"] = ["github.com", host]
    assert _error(doc) == (
        "config: drivers.github.hosts[1] must be github.com: "
        "a pull request on another host can't be proven public"
    )


@pytest.mark.parametrize("hosts", [[], ["github.com"], ["GitHub.com"]], ids=str)
def test_github_com_in_any_letter_case_or_no_host_is_accepted(doc, hosts):
    doc["drivers"]["github"]["hosts"] = hosts
    assert validate(doc) is None


def test_a_rule_with_a_host_and_a_path_is_refused(doc):
    doc["labels"]["rules"][1]["match"]["host"] = "*.example.test"
    assert _error(doc) == (
        "config: labels.rules[1].match (id 'documents') "
        "must have a path or a host, not both: write two rules"
    )


def test_a_rule_id_that_is_not_plain_text_still_gives_one_line(doc):
    doc["labels"]["rules"][0] = {"id": "a\nb", "match": {"host": "a:1"}, "label": "private"}
    assert r"(id 'a\nb')" in _error(doc)


def test_any_positive_bounds_are_accepted(doc):
    doc["bounds"] = {"wall_clock_minutes": 1, "turn_cap": 100_000}
    assert validate(doc) is None


def test_zero_retries_are_accepted(doc):
    doc["scheduler"] |= {"retries": 0, "backoff_minutes": []}
    assert validate(doc) is None


RULE = {"id": "downloads", "match": {"host": "git.example.com"}, "label": "private"}
ENDPOINT = {
    "id": "claude-max",
    "harness": "other",
    "auth": "cloud_profile",
    "labels": [],
    "env": {"CLAUDE_CODE_USE_BEDROCK": "1"},
}
NO_PROVIDER = (
    "must turn on a cloud provider: set one of CLAUDE_CODE_USE_ANTHROPIC_AWS, "
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD, CLAUDE_CODE_USE_BEDROCK, CLAUDE_CODE_USE_FOUNDRY, "
    'CLAUDE_CODE_USE_MANTLE, CLAUDE_CODE_USE_VERTEX to "1"'
)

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
    (
        "endpoints",
        [ENDPOINT | {"env": {}}],
        f"endpoints[0].env (id 'claude-max') {NO_PROVIDER}",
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
    env = ENDPOINT["env"] | {"PROFILE": "example-value"}
    doc["endpoints"] = [ENDPOINT | {"id": "a\nb", "env": env}] * 2
    message = _error(doc)
    assert message.endswith(r"endpoints[0] is also 'a\nb'")
    assert "example-value" not in message


def test_the_provider_switches_are_those_of_the_spec_in_alphabetical_order():
    assert PROVIDER_SWITCHES == (
        "CLAUDE_CODE_USE_ANTHROPIC_AWS",
        "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_USE_MANTLE",
        "CLAUDE_CODE_USE_VERTEX",
    )


@pytest.mark.parametrize("value", ["1", "true", "YES", "On"])
@pytest.mark.parametrize("name", PROVIDER_SWITCHES)
def test_a_cloud_endpoint_with_one_switch_on_is_accepted(doc, name, value):
    doc["endpoints"] = [ENDPOINT | {"env": {name: value}}]
    assert validate(doc) is None


def test_one_switch_that_is_on_is_enough(doc):
    env = {"CLAUDE_CODE_USE_BEDROCK": "0", "CLAUDE_CODE_USE_VERTEX": "1"}
    doc["endpoints"] = [ENDPOINT | {"env": env}]
    assert validate(doc) is None


@pytest.mark.parametrize(
    "env",
    [
        ABSENT,
        {},
        {"CLAUDE_CODE_USE_BEDROK": "1"},
        {"claude_code_use_bedrock": "1"},
        *({"CLAUDE_CODE_USE_BEDROCK": v} for v in ("", "0", "false", "no", "off", "2", " 1 ")),
        {"CLAUDE_CODE_USE_POWERSHELL_TOOL": "1"},
        {"ANTHROPIC_BASE_URL": "http://endpoint.invalid"},
    ],
    ids=lambda env: "no env" if env is ABSENT else str(env),
)
def test_a_cloud_endpoint_with_no_switch_on_is_refused(doc, env):
    doc["endpoints"] = [dict(ENDPOINT)]
    _set(doc, "endpoints[0].env", env)
    assert _error(doc) == f"config: endpoints[0].env (id 'claude-max') {NO_PROVIDER}"


def test_the_first_cloud_endpoint_with_no_switch_on_is_named_and_nothing_of_its_env(doc):
    env = {"CLAUDE_CODE_USE_BEDROK": "example-value", "EXAMPLE_PROFILE": "example-value"}
    bad = ENDPOINT | {"id": "a\nb", "env": env}
    doc["endpoints"] = [ENDPOINT, bad, bad | {"id": "third"}]
    # The whole line, so neither a value nor the name of a variable is in it.
    assert _error(doc) == rf"config: endpoints[1].env (id 'a\nb') {NO_PROVIDER}"


def test_a_switch_that_is_not_text_is_refused_as_such(doc):
    doc["endpoints"] = [ENDPOINT | {"env": {"CLAUDE_CODE_USE_BEDROCK": 1}}]
    assert _error(doc) == "config: endpoints[0].env.CLAUDE_CODE_USE_BEDROCK must be a string"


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
