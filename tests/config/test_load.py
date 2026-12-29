"""``load`` layers the config files over the defaults, and ``socket_path_ok`` counts bytes."""

import os
from dataclasses import FrozenInstanceError
from importlib.resources import files
from pathlib import Path

import pytest
import yaml

from evalwright.config.load import load, socket_path_ok
from evalwright.config.schema import ConfigError
from evalwright.core.types import Check

DEFAULTS = (files("evalwright.config") / "defaults.yaml").read_text(encoding="utf-8")
FILES = ["config.yaml", "config.local.yaml"]
LIMITS = [("darwin", 103), ("linux", 107)]


def _write(home: Path, base: str = "", local: str = "") -> None:
    (home / "config.yaml").write_text(base, encoding="utf-8")
    (home / "config.local.yaml").write_text(local, encoding="utf-8")


def _plain(value: object) -> object:
    """A read-only config value as the dicts and lists YAML gives."""
    if hasattr(value, "items"):
        return {key: _plain(element) for key, element in value.items()}
    if isinstance(value, tuple):
        return [_plain(element) for element in value]
    return value


def _error(home: Path) -> str:
    """The message ``load`` refuses ``home`` with, which is always one ``config:`` line."""
    with pytest.raises(ConfigError) as caught:
        load(home)
    message = str(caught.value)
    assert message.startswith("config: ")
    assert len(message.splitlines()) == 1
    return message


def test_a_home_with_no_config_files_gives_the_defaults(tmp_path):
    config = load(tmp_path)
    assert config.home == tmp_path
    assert _plain(config.data) == yaml.safe_load(DEFAULTS)


@pytest.mark.parametrize("text", ["", "# nothing set yet\n"])
def test_a_file_with_no_content_adds_no_overrides(tmp_path, text):
    _write(tmp_path, text, text)
    assert _plain(load(tmp_path).data) == yaml.safe_load(DEFAULTS)


def test_later_layers_win(tmp_path):
    _write(
        tmp_path,
        "scheduler: {workers: 2, retries: 2}\nnotes: {enabled: true}",
        "scheduler: {workers: 4}",
    )
    data = load(tmp_path).data
    assert data["scheduler"]["workers"] == 4  # both files
    assert data["scheduler"]["retries"] == 2  # config.yaml only
    assert data["notes"]["enabled"] is True


@pytest.mark.parametrize("name", FILES)
def test_a_partial_mapping_keeps_its_siblings(tmp_path, name):
    (tmp_path / name).write_text(
        "scheduler: {retries: 2}\nretention: {artifacts_days: {public: 9}}", encoding="utf-8"
    )
    expected = yaml.safe_load(DEFAULTS)
    expected["scheduler"]["retries"] = 2
    expected["retention"]["artifacts_days"]["public"] = 9
    assert _plain(load(tmp_path).data) == expected


def test_a_list_replaces_the_lower_one_whole(tmp_path):
    _write(
        tmp_path,
        "scheduler: {backoff_minutes: [2, 4, 6, 8]}",
        "scheduler: {backoff_minutes: [9], retries: 1}\n"
        "labels: {rules: [{id: team, match: {host: git.example.com}, label: public}]}",
    )
    data = _plain(load(tmp_path).data)
    assert data["scheduler"]["backoff_minutes"] == [9]
    assert data["labels"]["rules"] == [
        {"id": "team", "match": {"host": "git.example.com"}, "label": "public"}
    ]


def test_an_empty_list_replaces_the_lower_one(tmp_path):
    _write(tmp_path, local="labels: {rules: []}")
    assert load(tmp_path).data["labels"]["rules"] == ()


@pytest.mark.parametrize("name", FILES)
def test_an_unknown_key_is_refused_with_its_path(tmp_path, name):
    (tmp_path / name).write_text("scheduler: {wokers: 2}", encoding="utf-8")
    assert _error(tmp_path) == "config: unknown key 'scheduler.wokers'"


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize(
    ("text", "path"),
    [('scheduler: {workers: "2"}', "scheduler.workers"), ("scheduler: 2", "scheduler")],
)
def test_a_wrong_type_is_refused_with_its_path(tmp_path, name, text, path):
    (tmp_path / name).write_text(text, encoding="utf-8")
    assert _error(tmp_path).startswith(f"config: {path} must ")


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize(
    ("text", "named"),
    [
        (
            "labels: {rules: [{id: code, match: {host: 'code.example.test:1'}, label: private}]}",
            "labels.rules[0].match.host (id 'code')",
        ),
        (
            "labels: {rules: [{id: code, match: {host: a, path: b}, label: private}]}",
            "labels.rules[0].match (id 'code')",
        ),
        ("drivers: {gitlab: {hosts: ['*.example.test']}}", "drivers.gitlab.hosts[0]"),
    ],
)
def test_a_host_that_can_never_match_is_refused(tmp_path, name, text, named):
    (tmp_path / name).write_text(text, encoding="utf-8")
    assert _error(tmp_path).startswith(f"config: {named} must ")


@pytest.mark.parametrize("name", FILES)
def test_a_cloud_endpoint_without_a_provider_is_refused(tmp_path, name):
    (tmp_path / name).write_text(
        "endpoints: [{id: cloud, harness: claude_code, auth: cloud_profile, labels: [public]}]",
        encoding="utf-8",
    )
    named = "endpoints[0].env (id 'cloud') must turn on a cloud provider: "
    assert _error(tmp_path).startswith(f"config: {named}")


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("text", ["- 1", "[]", "false", "version"])
def test_a_file_that_is_not_a_mapping_is_refused(tmp_path, name, text):
    (tmp_path / name).write_text(text, encoding="utf-8")
    assert _error(tmp_path) == f"config: {name} must be a mapping"


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize(
    ("content", "where"),
    [
        (b"version: 1\nnotes: [example-value", " (line 2)"),
        (b"notes: !!python/object/apply:os.getcwd []", " (line 1)"),  # safe_load only
        (b"notes: \xff", ""),
        (b"notes: 2026-13-01", ""),
        (b"version: 1\nnotes: {[a]: 1}", " (line 2)"),  # a list can't be a key
    ],
)
def test_a_file_that_does_not_parse_is_refused_without_quoting_it(tmp_path, name, content, where):
    (tmp_path / name).write_bytes(content)
    assert _error(tmp_path) == f"config: {name} is not valid YAML{where}"


@pytest.mark.parametrize("text", ["notes: CALL", "? CALL\n: 1"])  # as a value and as a key
def test_a_python_object_tag_is_refused_and_runs_nothing(tmp_path, text):
    ran = tmp_path / "ran"
    _write(tmp_path, text.replace("CALL", f"!!python/object/apply:os.system ['touch {ran}']"))
    assert _error(tmp_path) == "config: config.yaml is not valid YAML (line 1)"
    assert not ran.exists()


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("labels: {unknown: private}\nversion: 1\nlabels: {rules: []}", 3),
        ("notes:\n  enabled: true\n  enabled: false", 3),
        ("endpoints:\n  - id: one\n    auth: cloud_profile\n    id: two", 4),
        ("notes:\n  enabled: true\n  'enabled': true", 3),  # equal once YAML has read them
        ("notes:\n  enabled: true\n  <<: {}\n  enabled: false", 4),
        ("notes:\n  <<:\n    enabled: true\n    enabled: false", 4),  # merged, never built itself
    ],
)
def test_a_duplicate_key_is_refused_with_its_line(tmp_path, name, text, line):
    (tmp_path / name).write_text(text, encoding="utf-8")
    assert _error(tmp_path) == f"config: {name} has a duplicate key (line {line})"


def test_a_duplicate_key_error_shows_neither_the_key_nor_its_value(tmp_path):
    _write(tmp_path, local="endpoints: [{env: {EXAMPLE_KEY: a, EXAMPLE_KEY: example-value}}]")
    assert _error(tmp_path) == "config: config.local.yaml has a duplicate key (line 1)"


def test_the_same_key_in_two_mappings_or_in_both_files_is_fine(tmp_path):
    _write(
        tmp_path,
        "notes: {enabled: true}\n"
        "labels:\n"
        "  rules:\n"
        "    - {id: one, match: {host: git.example.com}, label: public}\n"
        "    - {id: two, match: {host: git.example.org}, label: public}",
        "notes: {enabled: false}",
    )
    data = load(tmp_path).data
    assert data["notes"]["enabled"] is False
    assert [rule["id"] for rule in data["labels"]["rules"]] == ["one", "two"]


@pytest.mark.parametrize("second", ["{<<: *one, id: two}", "{id: two, <<: *one}"])
def test_a_key_next_to_a_merge_overrides_the_merged_one(tmp_path, second):
    _write(
        tmp_path,
        "endpoints:\n"
        "  - &one {id: one, harness: claude_code, auth: cloud_profile, labels: [public],\n"
        "          env: {CLAUDE_CODE_USE_BEDROCK: '1'}}\n"
        f"  - {second}",
    )
    one, two = _plain(load(tmp_path).data["endpoints"])
    assert one["id"] == "one"
    assert two == one | {"id": "two"}


def test_a_mapping_with_a_merge_can_be_merged_before_it_is_built(tmp_path):
    # PyYAML builds the outer mappings first, so `notes` flattens the second env before its turn.
    # `notes` allows no key but `enabled`, so the env can't have a cloud provider's switch.
    _write(
        tmp_path,
        "endpoints:\n"
        "  - &one {id: one, harness: claude_code, auth: subscription_login, labels: [public],\n"
        "          env: &env {enabled: a}}\n"
        "  - {<<: *one, id: two, env: &both {<<: *env, enabled: b}}\n"
        "notes: {<<: *both}",
        "notes: {enabled: true}",
    )
    assert load(tmp_path).data["endpoints"][1]["env"] == {"enabled": "b"}


@pytest.mark.parametrize("name", FILES)
def test_a_folder_in_place_of_a_file_is_refused(tmp_path, name):
    (tmp_path / name).mkdir()
    assert _error(tmp_path) == f"config: {name} can't be read: Is a directory"


@pytest.mark.parametrize("name", FILES)
def test_a_file_without_read_permission_is_refused(tmp_path, name):
    if os.geteuid() == 0:
        return  # root can read it anyway
    (tmp_path / name).touch(mode=0)
    assert _error(tmp_path) == f"config: {name} can't be read: Permission denied"


def test_the_config_is_read_only(tmp_path):
    config = load(tmp_path)
    with pytest.raises(FrozenInstanceError):
        config.home = tmp_path / "other"
    with pytest.raises(FrozenInstanceError):
        config.data = {}
    data = config.data
    for target, key in [
        (data, "version"),
        (data["scheduler"], "retries"),
        (data["scheduler"]["backoff_minutes"], 0),
        (data["labels"]["rules"][0]["match"], "path"),
    ]:
        with pytest.raises(TypeError):
            target[key] = 1


def test_the_repr_never_shows_the_values(tmp_path):
    _write(tmp_path, local="signing: {key_id: example-value}")
    assert "example-value" not in repr(load(tmp_path))


def test_the_socket_and_db_follow_the_home(tmp_path):
    for home in (tmp_path / "one", tmp_path / "two"):
        config = load(home)
        assert config.socket_path() == home / "evalwright.sock"
        assert config.db_path() == home / "evalwright.db"


def test_the_config_can_name_the_socket_and_db(tmp_path):
    _write(tmp_path, "socket: /tmp/base.sock\ndb: /tmp/base.db")
    config = load(tmp_path)
    assert config.socket_path() == Path("/tmp/base.sock")
    assert config.db_path() == Path("/tmp/base.db")

    _write(
        tmp_path,
        "socket: /tmp/base.sock\ndb: /tmp/base.db",
        "socket: /tmp/local.sock\ndb: /tmp/local.db",
    )
    config = load(tmp_path)
    assert config.socket_path() == Path("/tmp/local.sock")
    assert config.db_path() == Path("/tmp/local.db")


@pytest.mark.parametrize(("platform", "limit"), LIMITS)
def test_a_socket_path_may_be_as_long_as_the_limit(platform, limit):
    path = Path("/" + "a" * (limit - 1))
    assert socket_path_ok(path, platform) == Check(True, "socket_path", "")


@pytest.mark.parametrize(("platform", "limit"), LIMITS)
def test_a_socket_path_one_byte_over_the_limit_fails_with_a_hint(platform, limit):
    path = Path("/" + "a" * limit)
    assert socket_path_ok(path, platform) == Check(
        False,
        "socket_path",
        f"{path} is {limit + 1} bytes, over the limit of {limit}: "
        "set socket: in config.yaml to a shorter path",
    )


@pytest.mark.parametrize(("platform", "limit"), LIMITS)
def test_a_socket_path_is_measured_in_bytes_not_characters(platform, limit):
    path = Path("/" + "a" * (limit - 2) + "é")
    assert len(str(path)) == limit
    check = socket_path_ok(path, platform)
    assert not check.ok
    assert f"{limit + 1} bytes" in check.hint


def test_a_socket_path_that_is_not_utf_8_is_measured_not_raised():
    path = Path("/" + "a" * 101 + "\udcff")  # how Python holds the byte 0xff in a file name
    assert socket_path_ok(path, "darwin").ok
    assert not socket_path_ok(Path(f"{path}a"), "darwin").ok
