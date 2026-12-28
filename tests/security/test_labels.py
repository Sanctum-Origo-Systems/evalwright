"""The label of a new task from the host rules and the source's visibility."""

import pytest

from evalwright.core.types import TaskLabel
from evalwright.security.labels import Derived, derive, host_label, rank

PUBLIC, WORK, PRIVATE = TaskLabel.PUBLIC, TaskLabel.WORK_CONFIDENTIAL, TaskLabel.PRIVATE
PROVEN, UNKNOWN = Derived(PUBLIC, "proof:public"), Derived(PRIVATE, "unknown")
HOST = "gitlab.work.example"


def _rule(id_, label, **match):
    return {"id": id_, "match": match, "label": label}  # the label is plain text, as in a config


def test_rank_orders_the_labels_and_their_text_does_not():
    ordered = [PUBLIC, WORK, PRIVATE]
    assert [rank(label) for label in ordered] == [0, 1, 2]
    assert sorted(TaskLabel, key=rank) == ordered
    assert sorted(TaskLabel) != ordered


@pytest.mark.parametrize(
    ("rule_label", "public", "private", "unknown"),
    [
        (None, PROVEN, UNKNOWN, UNKNOWN),
        ("public", PROVEN, UNKNOWN, UNKNOWN),
        ("work_confidential", *[Derived(WORK, "ours")] * 3),
        ("private", *[Derived(PRIVATE, "ours")] * 3),
    ],
)
def test_the_label_for_each_rule_and_visibility(rule_label, public, private, unknown):
    rules = [] if rule_label is None else [_rule("ours", rule_label, host=HOST)]
    matched = host_label(HOST, rules)
    assert derive(matched, "public") == public
    assert derive(matched, "private") == private
    assert derive(matched, "unknown") == unknown


def test_the_label_is_a_task_label():
    assert host_label(HOST, [_rule("ours", "private", host=HOST)]).label is PRIVATE


@pytest.mark.parametrize("step", [1, -1], ids=["rising", "falling"])
def test_the_highest_label_wins_in_either_order(step):
    rules = [
        _rule("open", "public", host="*"),
        _rule("work", "work_confidential", host="*.example"),
        _rule("secret", "private", host="gitlab.*"),
    ]
    assert host_label(HOST, rules[::step]) == Derived(PRIVATE, "secret")


@pytest.mark.parametrize("label", ["work_confidential", "private"])
def test_the_first_of_several_rules_with_the_same_label_wins(label):
    rules = [_rule("m-first", label, host="*"), _rule("a", label, host=HOST)]
    rules.append(_rule("z", label, host=HOST))
    assert host_label(HOST, rules) == Derived(TaskLabel(label), "m-first")


@pytest.mark.parametrize("pattern", ["*.work.example", "*.Work.EXAMPLE"])
@pytest.mark.parametrize(
    ("host", "matches"),
    [
        (HOST, True),
        ("GitLab.Work.Example", True),
        ("a.b.work.example", True),
        ("work.example", False),
        ("gitlab.work.example.example.test", False),
    ],
)
def test_the_glob_covers_the_whole_host_and_ignores_case(pattern, host, matches):
    found = host_label(host, [_rule("work", "work_confidential", host=pattern)])
    assert found == (Derived(WORK, "work") if matches else None)


@pytest.mark.parametrize("match", [{"path": "*"}, {"path": "*", "host": HOST}], ids=str)
def test_a_rule_with_a_path_changes_nothing(match):
    files = _rule("files", "private", **match)
    assert host_label(HOST, [files]) is None
    work = _rule("work", "work_confidential", host=HOST)
    assert host_label(HOST, [files, work]) == Derived(WORK, "work")


def test_a_source_without_a_host_matches_no_rule():
    assert host_label(None, [_rule("every-host", "private", host="*")]) is None
