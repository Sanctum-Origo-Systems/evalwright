"""The reset plan: which rows go, in which order, and that SQLite accepts that order."""

import ast
import copy
import inspect
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import fields, replace

import pytest

from evalwright.core.types import (
    Attempt,
    Decision,
    Gate,
    GateStatus,
    Identity,
    Label,
    LabelReason,
    Lease,
    Task,
    TaskLabel,
    TaskState,
)
from evalwright.reset import plan as plan_module
from evalwright.reset.plan import (
    FolderSnapshot,
    OwnedRow,
    ResetFlags,
    ResetPlan,
    RowDeletion,
    StoreSnapshot,
    plan,
)
from evalwright.store.db import connect, migrate

# Written out, not imported from the planner, so that a change of its order fails here.
TABLE_ORDER = [
    "identities",
    "leases",
    "attempt_results",
    "evidence_files",
    "quota_ledger",
    "trajectory_summaries",
    "grader_results",
    "scores",
    "gates",
    "labels",
    "artifacts",
    "attempts",
    "tasks",
    "approvals",
    "eval_runs",
]
CORE_TYPES = {
    "identities": Identity,
    "leases": Lease,
    "gates": Gate,
    "labels": Label,
    "attempts": Attempt,
    "tasks": Task,
    "approvals": Decision,
}
# The primary keys that aren't just ``id``.
KEY_COLUMNS = {
    "leases": ("attempt_id",),
    "attempt_results": ("attempt_id",),
    "evidence_files": ("attempt_id", "path"),
    "trajectory_summaries": ("attempt_id",),
    "audit": ("seq",),
}
FOLDERS = FolderSnapshot(paths=("evidence/u11", "tasks/1", "tasks/2"))
KEEP = ResetFlags(keep_fixtures=True)

type Rows = dict[str, list[dict]]


def ids(*values: int) -> list[tuple[int]]:
    return [(value,) for value in values]


def files_of(*attempts: int) -> list[tuple[int, str]]:
    return [(attempt, path) for attempt in attempts for path in ("a.md", "b.md")]


# The keys that a plan for ``store_rows()`` holds, by table.
EVERYTHING = {
    "identities": ids(3, 4, 5, 110, 111, 120, 121, 210, 211, 1010, 1011),
    "leases": ids(12, 21),
    "attempt_results": ids(11, 12, 21, 101),
    "evidence_files": files_of(11, 12, 21, 101),
    "quota_ledger": ids(11, 12, 21, 101),
    "trajectory_summaries": ids(11, 12, 21, 101),
    "grader_results": ids(11, 12, 21, 101),
    "scores": ids(1, 2, 10, 11, 12, 21, 101),
    "gates": ids(11, 12, 21, 101),
    "labels": ids(1, 2, 10),
    "artifacts": ids(1, 2, 10),
    "attempts": ids(11, 12, 21, 101),
    "tasks": ids(1, 2, 10),
    "approvals": ids(1, 2, 3, 4, 5, 6, 7, 8),
    "eval_runs": ids(1, 2),
}
NOT_FIXTURES = {
    "identities": ids(3, 5, 110, 111, 120, 121, 1010, 1011),
    "leases": ids(12),
    "attempt_results": ids(11, 12, 101),
    "evidence_files": files_of(11, 12, 101),
    "quota_ledger": ids(11, 12, 101),
    "trajectory_summaries": ids(11, 12, 101),
    "grader_results": ids(11, 12, 101),
    "scores": ids(1, 10, 11, 12, 101),
    "gates": ids(11, 12, 101),
    "labels": ids(1, 10),
    "artifacts": ids(1, 10),
    "attempts": ids(11, 12, 101),
    "tasks": ids(1, 10),
    "approvals": ids(1, 3, 5, 8),
}


def store_rows() -> Rows:
    """Rows in every table. Task 2 is a fixture task; tasks 1 and 10 aren't.

    Attempts 11 and 12 are of task 1, 21 of task 2 and 101 of task 10. A row of an attempt has
    the attempt's id, or for an identity ten times that, and a row of a task has the task's.
    Approvals 1 and 2 are tied to tasks 1 and 2 through the payload only, 3 and 4 through a gate
    only, and 5 and 6 through a label only. 7 is a baseline update and 8 is tied to nothing.
    """
    rows: Rows = {table: [] for table in [*TABLE_ORDER, "selftests", "audit"]}

    def add(table: str, **columns: object) -> None:
        rows[table].append(columns)

    for run in (1, 2):
        add(
            "eval_runs",
            id=run,
            mode="replay",
            suite="s",
            k=1,
            endpoint="e",
            harness_version="1",
            started_at=0,
        )

    approvals = [
        ("gate_decision", '{"task_id":1}'),
        ("gate_decision", '{"task_id":2}'),
        ("gate_decision", "{}"),
        ("gate_decision", "{}"),
        ("label_at_add", "{}"),
        ("label_at_add", "{}"),
        ("baseline_update", '{"eval_run_id":1}'),
        ("label_at_add", "{}"),
    ]
    for number, (kind, payload) in enumerate(approvals, start=1):
        add(
            "approvals",
            id=number,
            kind=kind,
            key_id="k",
            payload=payload,
            signature="s",
            nonce=f"n{number}",
            at=0,
        )

    add("identities", id=1, kind="user", owner="o", created_at=0)
    add("identities", id=2, kind="personal_agent", owner="o", created_at=0)

    for task, eval_run, approval, identity in ((1, None, 5, 3), (2, 1, 6, 4), (10, None, None, 5)):
        add(
            "tasks",
            id=task,
            owner="o",
            template="research",
            spec_path="p",
            spec_sha256="h",
            label="public",
            state="done",
            eval_run_id=eval_run,
            created_at=0,
            **{"class": "research"},
        )
        # Points at its task and at no attempt.
        add("identities", id=identity, kind="worker", owner="o", task_id=task, created_at=0)
        add(
            "labels",
            id=task,
            task_id=task,
            to_label="public",
            reason="derived",
            approval_id=approval,
            at=0,
        )
        add("artifacts", id=task, task_id=task, path="a.md", bytes=1, sha256="h")
        add("scores", id=task, task_id=task, name="n", source="user", at=0)

    for attempt, task, n, approval in (
        (11, 1, 1, 3),
        (12, 1, 2, None),
        (21, 2, 1, 4),
        (101, 10, 1, None),
    ):
        both = {"task_id": task, "attempt_id": attempt}
        add(
            "attempts",
            id=attempt,
            uid=f"u{attempt}",
            task_id=task,
            n=n,
            endpoint="e",
            harness="h",
            harness_version="1",
            state="ok",
            started_at=0,
            evidence_dir=f"evidence/u{attempt}",
        )
        add("identities", id=attempt * 10, kind="worker", owner="o", created_at=0, **both)
        # Points at its attempt and at no task.
        add(
            "identities",
            id=attempt * 10 + 1,
            kind="worker_bridge",
            owner="o",
            attempt_id=attempt,
            created_at=0,
        )
        add(
            "attempt_results",
            attempt_id=attempt,
            idempotency_key="i",
            request_sha256="h",
            result_json="{}",
            at=0,
        )
        for path in ("a.md", "b.md"):
            add("evidence_files", attempt_id=attempt, path=path, sha256="h", bytes=1)
        add("quota_ledger", id=attempt, attempt_id=attempt, pool="p", week="2027-W03", at=0)
        add(
            "trajectory_summaries",
            attempt_id=attempt,
            schema=1,
            source="claude_stream",
            complete=1,
        )
        add(
            "grader_results",
            id=attempt,
            eval_run_id=1 if task == 2 else None,
            grader="g",
            grader_version=1,
            passed=1,
            at=0,
            **both,
        )
        add("scores", id=attempt, name="n", source="check", at=0, **both)
        add("gates", id=attempt, status="decided", opened_at=0, approval_id=approval, **both)

    for attempt, task in ((12, 1), (21, 2)):
        add(
            "leases",
            attempt_id=attempt,
            task_id=task,
            holder_pid=1,
            holder_started_at=0,
            expires_at=0,
            heartbeat_at=0,
        )

    add(
        "selftests",
        id=1,
        endpoint="e",
        harness_version="1",
        policy_hash="h",
        auth_path="subscription_login",
        passed=1,
        report_sha256="h",
        at=0,
    )
    add(
        "audit",
        seq=1,
        at=0,
        task_id=1,
        actor="core",
        action="queued",
        meta="{}",
        prev_hash="0" * 64,
        hash="a" * 64,
    )
    return rows


def key_columns(table: str) -> tuple[str, ...]:
    return KEY_COLUMNS.get(table, ("id",))


def key_of(table: str, row: dict) -> tuple:
    return tuple(row[column] for column in key_columns(table))


def snapshot(rows: Rows) -> StoreSnapshot:
    """The snapshot of these rows. A column that a row leaves out is None."""

    def build(table: str, row: dict) -> object:
        if table == "eval_runs":
            return row["id"]
        if table in CORE_TYPES:
            type_ = CORE_TYPES[table]
            return type_(**{f.name: row.get(f.name.removesuffix("_")) for f in fields(type_)})
        return OwnedRow(key_of(table, row), row.get("task_id"), row.get("attempt_id"))

    tables = {table: tuple(build(table, row) for row in rows[table]) for table in TABLE_ORDER}
    return StoreSnapshot(**tables, endpoint_labels=frozenset({TaskLabel.PUBLIC}))


def without(rows: Rows, planned: ResetPlan) -> Rows:
    """The rows that are left once the planned ones are deleted."""
    gone = {(deletion.table, deletion.key) for deletion in planned.rows}
    return {
        table: [row for row in rows[table] if (table, key_of(table, row)) not in gone]
        for table in rows
    }


def by_table(planned: ResetPlan) -> dict[str, list[tuple]]:
    """The planned keys by table, both in plan order."""
    keys: dict[str, list[tuple]] = {}
    for deletion in planned.rows:
        keys.setdefault(deletion.table, []).append(deletion.key)
    return keys


def planned_keys(rows: Rows, flags: ResetFlags) -> dict[str, list[tuple]]:
    return by_table(plan(snapshot(rows), FOLDERS, flags))


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    """An in-memory store that holds ``store_rows()``, with foreign keys enforced."""
    with closing(connect(":memory:")) as conn:
        migrate(conn)
        assert conn.execute("PRAGMA foreign_keys").fetchone() == (1,)
        rows = store_rows()
        for table in ["selftests", "audit", *reversed(TABLE_ORDER)]:
            for row in rows[table]:
                names, marks = ", ".join(row), ", ".join("?" for _ in row)
                conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", [*row.values()])
        yield conn


def test_no_flags_plans_every_row_but_the_user_and_personal_agent():
    assert set(EVERYTHING) == set(TABLE_ORDER)
    assert planned_keys(store_rows(), ResetFlags()) == EVERYTHING


def test_keep_fixtures_keeps_fixture_tasks_eval_runs_and_baseline_updates():
    assert planned_keys(store_rows(), KEEP) == NOT_FIXTURES


@pytest.mark.parametrize(
    ("of_removed_task", "of_kept_task"),
    [(1, 2), (3, 4), (5, 6)],
    ids=["payload", "gate", "label"],
)
def test_an_approval_follows_its_task_whatever_links_them(of_removed_task, of_kept_task):
    approvals = planned_keys(store_rows(), KEEP)["approvals"]
    assert (of_removed_task,) in approvals
    assert (of_kept_task,) not in approvals


def test_an_approval_tied_to_a_kept_and_a_removed_task_is_kept():
    rows = store_rows()
    [label] = [row for row in rows["labels"] if row["task_id"] == 1]
    label["approval_id"] = 6
    assert (6,) not in planned_keys(rows, KEEP)["approvals"]


@pytest.mark.parametrize(
    "payload",
    ["not json", "[2]", "[" * 200_000, '{"task_id":"2"}', '{"task_id":2.0}', '{"task_id":[2]}'],
    ids=["not-json", "not-an-object", "too-deep", "string", "float", "list"],
)
def test_a_payload_without_an_integer_task_id_ties_to_no_task(payload):
    rows = store_rows()
    [untied] = [row for row in rows["approvals"] if row["id"] == 8]
    untied["payload"] = payload
    assert (8,) in planned_keys(rows, KEEP)["approvals"]


@pytest.mark.parametrize(
    ("keep_fixtures", "base"),
    [(False, EVERYTHING), (True, NOT_FIXTURES)],
    ids=["no-flags", "keep-fixtures"],
)
def test_all_adds_the_user_and_personal_agent_and_nothing_else(keep_fixtures, base):
    flags = ResetFlags(all=True, keep_fixtures=keep_fixtures)
    expected = base | {"identities": [*ids(1, 2), *base["identities"]]}
    assert planned_keys(store_rows(), flags) == expected


@pytest.mark.parametrize("keep_fixtures", [False, True])
@pytest.mark.parametrize("everyone", [False, True])
def test_sqlite_accepts_the_deletes_in_plan_order(db, keep_fixtures, everyone):
    flags = ResetFlags(keep_fixtures=keep_fixtures, all=everyone)
    planned = plan(snapshot(store_rows()), FOLDERS, flags)
    for deletion in planned.rows:
        where = " AND ".join(f"{column} = ?" for column in key_columns(deletion.table))
        deleted = db.execute(f"DELETE FROM {deletion.table} WHERE {where}", deletion.key)
        assert deleted.rowcount == 1, deletion

    left = without(store_rows(), planned)
    counts = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in left}
    assert counts == {table: len(rows) for table, rows in left.items()}
    assert counts["selftests"] == counts["audit"] == 1


@pytest.mark.parametrize("flags", [ResetFlags(), KEEP, ResetFlags(all=True)])
def test_rows_come_in_table_and_key_order_whatever_the_input_order(flags):
    rows = store_rows()
    planned = plan(snapshot(rows), FOLDERS, flags)
    in_order = sorted(planned.rows, key=lambda row: (TABLE_ORDER.index(row.table), row.key))
    assert list(planned.rows) == in_order

    backwards = {table: rows[table][::-1] for table in rows}
    assert plan(snapshot(backwards), FolderSnapshot(FOLDERS.paths[::-1]), flags) == planned


@pytest.mark.parametrize("flags", [ResetFlags(), KEEP])
def test_dry_run_plans_the_same(flags):
    rows = snapshot(store_rows())
    assert plan(rows, FOLDERS, replace(flags, dry_run=True)) == plan(rows, FOLDERS, flags)


@pytest.mark.parametrize("flags", [ResetFlags(), KEEP, ResetFlags(all=True)])
def test_a_second_plan_is_empty(flags):
    rows = store_rows()
    first = plan(snapshot(rows), FOLDERS, flags)
    assert not first.empty

    second = plan(snapshot(without(rows, first)), FOLDERS, flags)
    assert second.rows == ()
    assert second.empty


def test_a_plan_with_rows_or_paths_is_not_empty():
    assert not ResetPlan(rows=(RowDeletion("tasks", (1,)),), paths=()).empty
    assert not ResetPlan(rows=(), paths=("tasks/1",)).empty


@pytest.mark.parametrize("flags", [ResetFlags(), KEEP, ResetFlags(all=True)])
def test_plan_leaves_its_inputs_alone(flags):
    rows, folders = snapshot(store_rows()), copy.deepcopy(FOLDERS)
    before = copy.deepcopy((rows, folders))
    plan(rows, folders, flags)
    assert (rows, folders) == before


def test_the_planner_imports_nothing_of_the_package_but_core():
    imported = set()
    for node in ast.walk(ast.parse(inspect.getsource(plan_module))):
        if isinstance(node, ast.ImportFrom):
            imported.add("." * node.level + (node.module or ""))
        elif isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
    assert imported == {"json", "collections.abc", "dataclasses", "evalwright.core.types"}


def test_every_table_of_the_store_is_deleted_from_or_kept_on_purpose(db):
    found = db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    kept_on_purpose = {"schema_version", "selftests", "audit"}
    assert {name for (name,) in found} == {*TABLE_ORDER, *kept_on_purpose}


def test_every_table_comes_before_the_ones_it_refers_to(db):
    for place, table in enumerate(TABLE_ORDER):
        for foreign_key in db.execute(f"PRAGMA foreign_key_list({table})").fetchall():
            target = foreign_key[2]
            assert target == "selftests" or place < TABLE_ORDER.index(target), (table, target)


@pytest.mark.parametrize(
    ("table", "changes"),
    [
        *[("tasks", {"state": state}) for state in TaskState],
        ("tasks", {"pinned": 1}),
        ("tasks", {"finished_at": 1, "purged_at": 2}),
        *[("gates", {"status": status}) for status in GateStatus],
        *[("labels", {"reason": reason}) for reason in LabelReason],
        ("identities", {"revoked_at": 1}),
    ],
    ids=str,
)
def test_only_the_eval_run_of_a_task_decides_whether_it_stays(table, changes):
    rows = store_rows()
    for row in rows[table]:
        row.update(changes)
    # force, because a pinned task is refused without it (#148).
    assert planned_keys(rows, ResetFlags(force=True)) == EVERYTHING
    assert planned_keys(rows, ResetFlags(force=True, keep_fixtures=True)) == NOT_FIXTURES


def test_force_and_yes_really_select_nothing_else():
    assert planned_keys(store_rows(), ResetFlags(force=True, yes_really=True)) == EVERYTHING
    flags = ResetFlags(force=True, yes_really=True, keep_fixtures=True)
    assert planned_keys(store_rows(), flags) == NOT_FIXTURES


@pytest.mark.parametrize("kind", ["gate_decision", "label_change", "label_at_add"])
def test_the_kind_of_an_approval_of_a_task_does_not_matter(kind):
    rows = store_rows()
    for row in rows["approvals"]:
        if row["kind"] != "baseline_update":
            row["kind"] = kind
    assert planned_keys(rows, KEEP) == NOT_FIXTURES
