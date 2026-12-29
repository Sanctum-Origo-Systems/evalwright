"""The retention plan: which folders of which task are due, by its state, label and age."""

import ast
import copy
import inspect
from dataclasses import replace
from importlib.resources import files
from itertools import permutations

import pytest
import yaml

from evalwright.core.types import TERMINAL_STATES, TaskLabel, TaskState
from evalwright.retention import plan as plan_module
from evalwright.retention.plan import Deletion, Snapshot, TaskFolders, plan

DAY = 86_400
FINISHED = 1_000 * DAY + 17
PURGED = FINISHED + 50 * DAY
LONG_AFTER = FINISHED + 10_000 * DAY
GB = 2**30
QUARTER = GB // 4

DEFAULTS = yaml.safe_load(
    (files("evalwright.config") / "defaults.yaml").read_text(encoding="utf-8")
)["retention"]
OTHERS = DEFAULTS | {
    "work_on_failure_days": 2,
    "artifacts_days": {"private": 5, "work_confidential": 11, "public": 13},
}
# Written out, so that a change of the defaults fails here.
DEFAULT_DAYS = {TaskLabel.PRIVATE: 7, TaskLabel.WORK_CONFIDENTIAL: 30, TaskLabel.PUBLIC: 30}
OTHER_DAYS = {TaskLabel.PRIVATE: 5, TaskLabel.WORK_CONFIDENTIAL: 11, TaskLabel.PUBLIC: 13}
# The config, its days until a purge by label, and its days until a failed task's workspace goes.
CONFIGS = [
    pytest.param(DEFAULTS, DEFAULT_DAYS, 3, id="default"),
    pytest.param(OTHERS, OTHER_DAYS, 2, id="other"),
]

KEPT = frozenset({"spec.md", "artifacts", "notes.txt"})
WORKSPACE = frozenset({"work", "run", "source.git", "source-1.git"})
WORKSPACE_PATHS = (
    "tasks/7/run",
    "tasks/7/source-1.git",
    "tasks/7/source.git",
    "tasks/7/work",
)
PURGE_PATHS = ("evidence/u1", "evidence/u2", "tasks/7")

TERMINAL = sorted(TERMINAL_STATES)
NOT_DONE = [state for state in TERMINAL if state != TaskState.DONE]
ACTIVE = [state for state in TaskState if state not in TERMINAL_STATES]

TASK = TaskFolders(
    id=7,
    label=TaskLabel.PRIVATE,
    state=TaskState.DONE,
    pinned=False,
    has_lease=False,
    finished_at=FINISHED,
    purged_at=None,
    entries=KEPT | WORKSPACE,
    folder=True,
    evidence=("u1", "u2"),
)


def plan_for(
    task: TaskFolders, now: int, retention: dict[str, object] = DEFAULTS
) -> tuple[Deletion, ...]:
    return plan(Snapshot(tasks=(task,)), retention, now)


def carry_out(snapshot: Snapshot, deletions: tuple[Deletion, ...], now: int) -> Snapshot:
    """The snapshot after a sweep at ``now`` has deleted every path of the plan."""
    by_task = {deletion.task_id: deletion for deletion in deletions}
    paths = {path for deletion in deletions for path in deletion.paths}
    return replace(
        snapshot,
        tasks=tuple(
            _without(task, by_task[task.id], now) if task.id in by_task else task
            for task in snapshot.tasks
        ),
        cache=tuple(entry for entry in snapshot.cache if f"cache/{entry[0]}" not in paths),
    )


def _without(task: TaskFolders, deletion: Deletion, now: int) -> TaskFolders:
    home = f"tasks/{task.id}"
    folder = task.folder and home not in deletion.paths
    left = {name for name in task.entries if f"{home}/{name}" not in deletion.paths}
    begins = deletion.kind == "purge" and task.purged_at is None
    return replace(
        task,
        folder=folder,
        entries=frozenset(left if folder else ()),
        evidence=tuple(uid for uid in task.evidence if f"evidence/{uid}" not in deletion.paths),
        purged_at=now if begins else task.purged_at,
    )


@pytest.mark.parametrize(("retention", "days", "failure_days"), CONFIGS)
@pytest.mark.parametrize("state", TERMINAL)
@pytest.mark.parametrize("label", TaskLabel)
def test_a_purge_is_due_when_the_days_of_the_label_have_passed(
    retention, days, failure_days, state, label
):
    task = replace(TASK, label=label, state=state)
    due = FINISHED + days[label] * DAY
    workspace_at = FINISHED if state == TaskState.DONE else FINISHED + failure_days * DAY

    # Until then only the workspace goes, and then the purge covers it.
    workspace = Deletion("workspace", 7, WORKSPACE_PATHS, workspace_at)
    purge = Deletion("purge", 7, PURGE_PATHS, due)
    assert plan_for(task, due - 1, retention) == (workspace,)
    assert plan_for(task, due, retention) == (purge,)

    without_workspace = replace(task, entries=KEPT)
    assert plan_for(without_workspace, due - 1, retention) == ()
    assert plan_for(without_workspace, due, retention) == (purge,)


@pytest.mark.parametrize(("retention", "days", "failure_days"), CONFIGS)
@pytest.mark.parametrize("state", TERMINAL)
def test_a_workspace_is_due_at_once_if_done_and_else_after_some_days(
    retention, days, failure_days, state
):
    task = replace(TASK, state=state)
    due = FINISHED if state == TaskState.DONE else FINISHED + failure_days * DAY

    assert plan_for(task, due - 1, retention) == ()
    assert plan_for(task, due, retention) == (Deletion("workspace", 7, WORKSPACE_PATHS, due),)


@pytest.mark.parametrize("state", NOT_DONE)
def test_a_purge_that_is_due_before_the_workspace_covers_it(state):
    retention = DEFAULTS | {"work_on_failure_days": 20}
    task = replace(TASK, state=state)
    due = FINISHED + 7 * DAY

    assert plan_for(task, due - 1, retention) == ()
    assert plan_for(task, due, retention) == (Deletion("purge", 7, PURGE_PATHS, due),)


@pytest.mark.parametrize(("retention", "days", "failure_days"), CONFIGS)
@pytest.mark.parametrize("state", TERMINAL)
@pytest.mark.parametrize("finished_at", [FINISHED, None])
@pytest.mark.parametrize("review_kept", [False, True])
@pytest.mark.parametrize("now", [PURGED - 365 * DAY, PURGED - 1, PURGED, LONG_AFTER])
def test_a_purge_that_has_begun_is_due_at_once(
    retention, days, failure_days, state, finished_at, review_kept, now
):
    """Also if ``purged_at`` lies in the future, because the clock was set back since."""
    task = replace(
        TASK, state=state, finished_at=finished_at, purged_at=PURGED, review_kept=review_kept
    )

    assert plan_for(task, now, retention) == (Deletion("purge", 7, PURGE_PATHS, PURGED),)


@pytest.mark.parametrize(
    ("folder", "entries", "evidence", "paths"),
    [
        (False, frozenset(), ("u2",), ("evidence/u2",)),
        (True, frozenset(), (), ("tasks/7",)),  # an empty folder, a link or a file
        (True, frozenset({"work"}), (), ("tasks/7",)),
    ],
)
@pytest.mark.parametrize(
    ("purged_at", "due"),
    [(PURGED, PURGED), (None, FINISHED + 7 * DAY)],
    ids=["begun", "not begun"],
)
def test_a_purge_has_only_the_paths_that_exist(folder, entries, evidence, paths, purged_at, due):
    task = replace(TASK, folder=folder, entries=entries, evidence=evidence, purged_at=purged_at)

    assert plan_for(task, LONG_AFTER) == (Deletion("purge", 7, paths, due),)


@pytest.mark.parametrize("purged_at", [PURGED, None])
def test_a_task_with_nothing_left_gives_nothing(purged_at):
    task = replace(TASK, folder=False, entries=frozenset(), evidence=(), purged_at=purged_at)

    assert plan_for(task, LONG_AFTER) == ()


@pytest.mark.parametrize("state", TERMINAL)
def test_a_task_of_unknown_age_gives_nothing(state):
    assert plan_for(replace(TASK, state=state, finished_at=None), LONG_AFTER) == ()


@pytest.mark.parametrize("purged_at", [PURGED, None])
@pytest.mark.parametrize("label", TaskLabel)
def test_a_pinned_or_active_task_gives_nothing(label, purged_at):
    task = replace(TASK, label=label, purged_at=purged_at)
    (deletion,) = plan_for(task, LONG_AFTER)
    assert (deletion.kind, deletion.paths) == ("purge", PURGE_PATHS)

    for state in ACTIVE:
        assert plan_for(replace(task, state=state), LONG_AFTER) == ()
    for state in TERMINAL:
        assert plan_for(replace(task, state=state, has_lease=True), LONG_AFTER) == ()
        pinned = replace(task, state=state, pinned=True)
        assert plan_for(pinned, LONG_AFTER) == ()
        assert plan_for(replace(pinned, pinned=False), LONG_AFTER) == (deletion,)


@pytest.mark.parametrize(
    ("entries", "paths"),
    [
        (WORKSPACE, WORKSPACE_PATHS),
        ({"work"}, ("tasks/7/work",)),
        ({"run"}, ("tasks/7/run",)),
        ({"source.git"}, ("tasks/7/source.git",)),
        ({"source-1.git"}, ("tasks/7/source-1.git",)),
    ],
)
@pytest.mark.parametrize("label", TaskLabel)
def test_a_task_whose_decision_is_not_intact_loses_only_its_workspace(label, entries, paths):
    task = replace(TASK, label=label, entries=KEPT | entries, review_kept=True)

    assert plan_for(task, LONG_AFTER) == (Deletion("workspace", 7, paths, FINISHED),)
    assert plan_for(replace(task, entries=KEPT), LONG_AFTER) == ()


@pytest.mark.parametrize(
    "name",
    [
        *sorted(KEPT),
        "Source.git",
        "source",
        "source.git.txt",
        "my-source.git",
        "Work",
        "work2",
        "running",
    ],
)
@pytest.mark.parametrize("state", TERMINAL)
def test_any_other_entry_stays_until_the_purge(state, name):
    now = FINISHED + 7 * DAY - 1
    task = replace(TASK, state=state, entries=frozenset({name}))
    assert plan_for(task, now) == ()

    (deletion,) = plan_for(replace(task, entries=WORKSPACE | {name}), now)
    assert deletion.paths == WORKSPACE_PATHS


def test_the_current_label_decides():
    now = FINISHED + 10 * DAY
    task = replace(TASK, label=TaskLabel.PUBLIC, entries=KEPT)
    assert plan_for(task, now) == ()

    raised = replace(task, label=TaskLabel.PRIVATE)
    assert plan_for(raised, now) == (Deletion("purge", 7, PURGE_PATHS, FINISHED + 7 * DAY),)


@pytest.mark.parametrize("state", TERMINAL)
@pytest.mark.parametrize("label", TaskLabel)
@pytest.mark.parametrize("ahead", [1, 100 * DAY])
def test_a_task_that_finished_in_the_future_gives_nothing(state, label, ahead):
    assert plan_for(replace(TASK, state=state, label=label), FINISHED - ahead) == ()


# Task 10 comes after 9 by number, but before it as text.
MIXED = (
    replace(TASK, id=10, finished_at=FINISHED - 40 * DAY),
    replace(TASK, id=2),
    replace(TASK, id=9, state=TaskState.FAILED, label=TaskLabel.PUBLIC),
    replace(TASK, id=3, pinned=True),
    replace(TASK, id=4, purged_at=PURGED, entries=frozenset(), folder=False, evidence=("u2",)),
)


def test_the_order_of_the_input_changes_nothing():
    expected = plan(Snapshot(tasks=MIXED), DEFAULTS, PURGED)
    assert [deletion.task_id for deletion in expected] == [2, 4, 9, 10]

    for tasks in permutations(MIXED):
        turned = tuple(replace(task, evidence=task.evidence[::-1]) for task in tasks)
        assert plan(Snapshot(tasks=tasks), DEFAULTS, PURGED) == expected
        assert plan(Snapshot(tasks=turned), DEFAULTS, PURGED) == expected


def test_the_input_is_unchanged():
    snapshot, retention = Snapshot(tasks=MIXED), copy.deepcopy(DEFAULTS)
    before = copy.deepcopy(snapshot)

    plan(snapshot, retention, PURGED)

    assert snapshot == before
    assert retention == DEFAULTS


@pytest.mark.parametrize("now", [FINISHED, FINISHED + 5 * DAY, PURGED, LONG_AFTER])
def test_after_a_sweep_nothing_is_left_to_plan(now):
    tasks = (*MIXED, replace(TASK, id=11, review_kept=True))
    snapshot = Snapshot(tasks, cache=(("a", 1, 8 * GB), ("b", 2, 8 * GB)))
    deletions = plan(snapshot, DEFAULTS, now)
    assert {deletion.kind for deletion in deletions} >= {"workspace", "cache"}

    after = carry_out(snapshot, deletions, now)

    assert after != snapshot
    assert plan(after, DEFAULTS, now) == ()


# The cache


@pytest.mark.parametrize(
    ("over", "gone"),
    [
        (-1, []),
        (0, []),
        (1, [("c", 10)]),
        (QUARTER, [("c", 10)]),  # then the rest is exactly at the limit
        (QUARTER + 1, [("c", 10), ("a", 20)]),
        (2 * QUARTER + 1, [("c", 10), ("a", 20), ("b", 20)]),
        (3 * QUARTER + 1, [("c", 10), ("a", 20), ("b", 20), ("d", 30)]),
    ],
)
def test_a_cache_over_its_limit_loses_its_oldest_entries_and_no_more(over, gone):
    cache = (("b", 20, QUARTER), ("d", 30, QUARTER + over), ("c", 10, QUARTER), ("a", 20, QUARTER))
    retention = DEFAULTS | {"cache_cap_gb": 1}
    expected = tuple(Deletion("cache", None, (f"cache/{name}",), mtime) for name, mtime in gone)

    for entries in permutations(cache):
        snapshot = Snapshot(tasks=(), cache=entries)
        assert plan(snapshot, retention, PURGED) == expected
        assert plan(replace(snapshot, leases=True), retention, PURGED) == ()
        assert plan(carry_out(snapshot, expected, PURGED), retention, PURGED) == ()


def test_the_cache_comes_after_the_tasks():
    of_tasks = plan(Snapshot(tasks=MIXED), DEFAULTS, PURGED)
    snapshot = Snapshot(tasks=MIXED, cache=(("a", 5, 11 * GB),))

    planned = plan(snapshot, DEFAULTS, PURGED)

    assert planned == (*of_tasks, Deletion("cache", None, ("cache/a",), 5))
    # A lease keeps the cache, and no other task.
    assert plan(replace(snapshot, leases=True), DEFAULTS, PURGED) == of_tasks


def test_by_default_a_small_cache_changes_nothing():
    small = Snapshot(tasks=MIXED, cache=(("a", 5, 1_000), ("b", 6, 10 * GB - 1_000)))
    assert plan(small, DEFAULTS, PURGED) == plan(Snapshot(tasks=MIXED), DEFAULTS, PURGED)


def test_the_planner_imports_nothing_of_the_package_but_core():
    imported = set()
    for node in ast.walk(ast.parse(inspect.getsource(plan_module))):
        if isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
        elif isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
    assert imported == {
        "collections.abc",
        "dataclasses",
        "fnmatch",
        "typing",
        "evalwright.core.types",
    }
